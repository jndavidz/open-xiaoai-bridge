#!/usr/bin/env python3
"""speaker_switch.py —— LX06 注入模式切换 / 预检 / 健康 / 看门狗（生产化）。

用法：
    SPEAKER_KEY=<id_rsa.lx06-ir(600)> python3 speaker_switch.py preflight [--json]
    SPEAKER_KEY=... python3 speaker_switch.py on  [--raw 1 --mask 3 ...]
    SPEAKER_KEY=... python3 speaker_switch.py status [--json]
    SPEAKER_KEY=... python3 speaker_switch.py off
    SPEAKER_KEY=... python3 speaker_switch.py watchdog --max-on-s 1800

环境变量：
    SPEAKER        SSH 目标（默认 root@10.10.10.20）
    SPEAKER_KEY    私钥路径（必需；设备 key-only，WSL 侧需 chmod 600 的 ext4 副本）
    BRIDGE         bridge `host:port`（默认 10.10.10.2:9092；hook 连 host:9093）
    SO_LOCAL       PCM hook 本地路径（默认 assets/inject-mixer.so）
    ISOLATE_SO     AIVS 副作用隔离 hook 本地路径（默认 assets/aivs-isolate.so）
    INJECT_RAW / INJECT_MASK / INJECT_GAIN   hook 语义（默认 1 / 3 / 255）

安全边界：
  - 只操作设备 /tmp（tmpfs）与 /etc/init.d/{pns,mico_aivs_lab} 的 bind mount；
    不刷固件/不写持久分区；设备重启自动回原生。
  - 双 hook：inject-mixer.so 挂 mipns-xiaomi（PCM 采集注入），aivs-isolate.so 挂
    mico_aivs_lab（覆盖 aivs::Instruction::build，在注入窗口内阻断原生 NLU/TTS/日程/点播副作用，
    窗口外 fail-open）。
  - `on` 前强制 preflight（固件/型号/双 init 锚点/引擎、libasound、AIVS SDK 指纹/libc/符号）；
    不匹配即拒绝挂 hook；`on` 失败自动 `off` 回滚。
  - `off` 幂等：解除两处 bind、重启两进程、清理 /tmp 现场并回读确认无 LD_PRELOAD/INJECT_*。
  - hook 期间原生小爱唤醒不可用（输出显式标注 native_wake_available=false）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_SO = HERE / "assets" / "inject-mixer.so"
DEFAULT_ISOLATE_SO = HERE / "assets" / "aivs-isolate.so"
DEFAULT_SPEAKER = "root@10.10.10.20"
DEFAULT_BRIDGE = "10.10.10.2:9092"
SSH_OPTS = [
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=6",
    "-o", "StrictHostKeyChecking=no",
    "-o", "HostKeyAlgorithms=+ssh-rsa",
    "-o", "PubkeyAcceptedAlgorithms=+ssh-rsa",
]
# 真机只读指纹（2026-12-26 回读，固件 1.94.13）
DEFAULT_EXPECT = {
    "fw": "1.94.13",
    "model": "LX06",
    "engine_md5": "d58e9020326678d69fb8b6fb1a559228",
    "asound_md5": "4724c9aa2393f792e91218931c272ea1",
    "aivs_md5": "6eadf7cc6f2b0ee1969b554cd076ae22",
    "aivs_sdk_md5": "7e3ece5e554e9abf81dade4ee4f902d3",
    "libc": "2.25",
    "anchor": "1",
    "aivs_anchor": "1",
    "snd_sym": "1",
}
REMOTE_SO = "/tmp/inject_mixer.so"
REMOTE_LOG = "/tmp/inject_mixer.log"
REMOTE_ISOLATE_SO = "/tmp/aivs_isolate.so"
REMOTE_ISOLATE_LOG = "/tmp/aivs_isolate.log"
REMOTE_ISOLATE_STATE = "/tmp/aivs_isolate.state"
REMOTE_ISOLATE_ON = "/tmp/aivs_isolate.on"
INIT_REMOTE = "/etc/init.d/pns"
INIT_PATCHED = "/tmp/custom/pns.new"
INIT_AIVS_REMOTE = "/etc/init.d/mico_aivs_lab"
INIT_AIVS_PATCHED = "/tmp/custom/mico_aivs_lab.new"
ANCHOR_LINE = "xaudio_engine.conf -r opus32 -l$"
AIVS_ANCHOR_LINE = "procd_set_param command /usr/bin/mico_aivs_lab"
TMP_FILES = [
    "/tmp/inject_mixer.so",
    "/tmp/inject_mixer.log",
    "/tmp/inject_dump.raw",
    "/tmp/aivs_isolate.so",
    "/tmp/aivs_isolate.log",
    "/tmp/aivs_isolate.log.1",
    "/tmp/aivs_isolate.state",
    "/tmp/aivs_isolate.on",
    "/tmp/aivs_isolate.off",
    "/tmp/custom/pns.new",
    "/tmp/custom/pns.new.tmp",
    "/tmp/custom/pns.b64",
    "/tmp/custom/mico_aivs_lab.new",
]

# ---- 远端只读探测脚本（busybox 兼容；输出 LX06KEY:key=value，避开登录 banner）----
PROBE_CMD = r'''
pid=$(pidof mipns-xiaomi | head -1)
apid=$(pidof mico_aivs_lab | head -1)
echo "LX06KEY:fw=$(grep -o 'Ver:[0-9.]*' /etc/banner 2>/dev/null | head -1 | cut -d: -f2)"
echo "LX06KEY:model=$(micocfg_model 2>/dev/null)"
echo "LX06KEY:anchor=$(grep -c 'xaudio_engine.conf -r opus32 -l$' /etc/init.d/pns 2>/dev/null)"
echo "LX06KEY:aivs_anchor=$(grep -c 'procd_set_param command /usr/bin/mico_aivs_lab' /etc/init.d/mico_aivs_lab 2>/dev/null)"
echo "LX06KEY:engine_md5=$(md5sum /usr/bin/mipns-xiaomi 2>/dev/null | cut -d' ' -f1)"
echo "LX06KEY:asound_md5=$(md5sum /usr/lib/libasound.so.2 2>/dev/null | cut -d' ' -f1)"
echo "LX06KEY:aivs_md5=$(md5sum /usr/bin/mico_aivs_lab 2>/dev/null | cut -d' ' -f1)"
echo "LX06KEY:aivs_sdk_md5=$(md5sum /usr/lib/libaivs_sdk.so 2>/dev/null | cut -d' ' -f1)"
echo "LX06KEY:libc=$(/lib/libc.so.6 2>/dev/null | head -1 | grep -o 'version [0-9.]*' | cut -d' ' -f2)"
echo "LX06KEY:snd_sym=$(strings /usr/lib/libasound.so.2 2>/dev/null | grep -cx snd_pcm_readi)"
echo "LX06KEY:engine_pid=${pid:-0}"
echo "LX06KEY:aivs_pid=${apid:-0}"
echo "LX06KEY:bind=$(mount 2>/dev/null | grep -c ' /etc/init.d/pns ')"
echo "LX06KEY:aivs_bind=$(mount 2>/dev/null | grep -c ' /etc/init.d/mico_aivs_lab ')"
if [ -n "$pid" ]; then
  envfile=/proc/$pid/environ
  echo "LX06KEY:env_ld_preload=$(tr '\0' '\n' < $envfile 2>/dev/null | grep '^LD_PRELOAD=' | head -1 | cut -d= -f2-)"
  echo "LX06KEY:env_inject_tcp=$(tr '\0' '\n' < $envfile 2>/dev/null | grep '^INJECT_TCP=' | head -1 | cut -d= -f2-)"
  echo "LX06KEY:env_inject_raw=$(tr '\0' '\n' < $envfile 2>/dev/null | grep '^INJECT_RAW=' | head -1 | cut -d= -f2-)"
  echo "LX06KEY:env_inject_mask=$(tr '\0' '\n' < $envfile 2>/dev/null | grep '^INJECT_MASK=' | head -1 | cut -d= -f2-)"
  echo "LX06KEY:env_inject_gain=$(tr '\0' '\n' < $envfile 2>/dev/null | grep '^INJECT_GAIN=' | head -1 | cut -d= -f2-)"
  echo "LX06KEY:env_inject_log=$(tr '\0' '\n' < $envfile 2>/dev/null | grep '^INJECT_LOG=' | head -1 | cut -d= -f2-)"
  echo "LX06KEY:engine_cmd=$(tr '\0' ' ' < /proc/$pid/cmdline 2>/dev/null)"
fi
if [ -n "$apid" ]; then
  echo "LX06KEY:aivs_env_ld_preload=$(tr '\0' '\n' < /proc/$apid/environ 2>/dev/null | grep '^LD_PRELOAD=' | head -1 | cut -d= -f2-)"
fi
echo "LX06KEY:relay_tcp=$(netstat -tn 2>/dev/null | grep 9093 | grep -c ESTABLISHED)"
echo "LX06KEY:inject_line=$(grep -c 'INJECT_TCP' /etc/init.d/pns 2>/dev/null)"
echo "LX06KEY:isolate_line=$(grep -c 'aivs_isolate.so' /etc/init.d/mico_aivs_lab 2>/dev/null)"
echo "LX06KEY:tmp_so_md5=$(md5sum /tmp/inject_mixer.so 2>/dev/null | cut -d' ' -f1)"
echo "LX06KEY:iso_so_md5=$(md5sum /tmp/aivs_isolate.so 2>/dev/null | cut -d' ' -f1)"
echo "LX06KEY:iso_on=$([ -f /tmp/aivs_isolate.on ] && echo 1 || echo 0)"
echo "LX06KEY:iso_state=$(cat /tmp/aivs_isolate.state 2>/dev/null | tr '\n' ' ')"
echo "LX06KEY:tmp_files=$(ls /tmp/inject_mixer.so /tmp/inject_mixer.log /tmp/inject_dump.raw /tmp/aivs_isolate.so /tmp/aivs_isolate.log /tmp/aivs_isolate.state /tmp/aivs_isolate.on /tmp/aivs_isolate.off 2>/dev/null | tr '\n' ',' )"
echo "LX06KEY:log_mtime=$([ -f /tmp/inject_mixer.log ] && date +%s || echo 0)"
echo "LX06KEY:log_tail_begin"
tail -8 /tmp/inject_mixer.log 2>/dev/null
echo "LX06KEY:log_tail_end"
echo "LX06KEY:iso_log_tail_begin"
tail -8 /tmp/aivs_isolate.log 2>/dev/null
echo "LX06KEY:iso_log_tail_end"
'''


class SpeakerError(RuntimeError):
    pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def md5_file(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


def parse_probe(stdout: str) -> dict:
    """解析 PROBE_CMD 输出（忽略 banner/stderr 杂质）。"""
    data: dict[str, str] = {}
    section = None
    sections = {"log_tail": [], "iso_log_tail": []}
    for raw in stdout.splitlines():
        line = raw.rstrip("\r")
        tag = line.strip()
        if tag == "LX06KEY:log_tail_begin":
            section = "log_tail"
            continue
        if tag == "LX06KEY:iso_log_tail_begin":
            section = "iso_log_tail"
            continue
        if tag in ("LX06KEY:log_tail_end", "LX06KEY:iso_log_tail_end"):
            section = None
            continue
        if section:
            sections[section].append(line)
            continue
        if line.startswith("LX06KEY:"):
            k, _, v = line[len("LX06KEY:"):].partition("=")
            data[k.strip()] = v.strip()
    data["log_tail"] = "\n".join(sections["log_tail"])
    data["iso_log_tail"] = "\n".join(sections["iso_log_tail"])
    return data


def parse_heartbeat(log_text: str) -> dict:
    """从 hook 日志末尾解析最新 heartbeat/connected 计数。"""
    out = {
        "calls": None, "call_frames": None, "mixed_frames": None,
        "sock": None, "connects": None, "coverage": None,
        "connected": False,
    }
    for line in (log_text or "").splitlines():
        if "tcp connected" in line and "failed" not in line:
            out["connected"] = True
        if "heartbeat" in line or "calls=" in line:
            kv = dict(re.findall(r"([A-Za-z_]+)=(-?\d+)", line))
            for k in ("calls", "call_frames", "mixed_frames", "sock", "connects"):
                if k in kv:
                    try:
                        out[k] = int(kv[k])
                    except ValueError:
                        pass
    if out["connects"] is not None and out["connects"] > 0:
        out["connected"] = True
    if out["call_frames"] and out["mixed_frames"] is not None:
        out["coverage"] = round(out["mixed_frames"] / out["call_frames"], 4)
    return out


def parse_isolation_state(text: str) -> dict:
    """解析 /tmp/aivs_isolate.state（dialog=<id> passed=N dropped=M windows=K）。"""
    kv = dict(re.findall(r"([A-Za-z_]+)=(\S+)", text or ""))
    out = {"dialog_id": kv.get("dialog", ""), "passed": None, "dropped": None, "windows": None}
    for k in ("passed", "dropped", "windows"):
        try:
            out[k] = int(kv[k])
        except (KeyError, ValueError):
            pass
    return out


def evaluate_preflight(probe: dict, expected: dict | None = None,
                       hooked: bool = False, local_so: Path | None = None,
                       isolate_so: Path | None = None) -> dict:
    """判定固件/引擎/init 锚点/符号/两个 hook 二进制是否允许挂载。"""
    exp = dict(DEFAULT_EXPECT)
    exp.update(expected or {})
    checks: dict[str, bool] = {}
    issues: list[str] = []
    checks["fw"] = probe.get("fw") == exp["fw"]
    checks["model"] = probe.get("model") == exp["model"]
    checks["engine_md5"] = probe.get("engine_md5") == exp["engine_md5"]
    checks["asound_md5"] = probe.get("asound_md5") == exp["asound_md5"]
    checks["aivs_md5"] = probe.get("aivs_md5") == exp["aivs_md5"]
    checks["aivs_sdk_md5"] = probe.get("aivs_sdk_md5") == exp["aivs_sdk_md5"]
    checks["libc"] = str(probe.get("libc", "")).startswith(str(exp["libc"]))
    checks["snd_sym"] = probe.get("snd_sym") == exp["snd_sym"]
    checks["anchor"] = probe.get("anchor") == exp["anchor"]
    checks["aivs_anchor"] = probe.get("aivs_anchor") == exp["aivs_anchor"]
    if hooked:
        # 已挂载时两个 init 均为 bind 覆盖后的副本，仍须保留唯一锚点
        checks["hooked_state"] = (
            probe.get("bind") == "1"
            and probe.get("aivs_bind") == "1"
            and REMOTE_SO in probe.get("env_ld_preload", "")
            and REMOTE_ISOLATE_SO in probe.get("aivs_env_ld_preload", "")
        )
    so_ok = True
    for label, path in (("hook", local_so), ("isolate", isolate_so)):
        if path is None:
            continue
        if not path.is_file():
            so_ok = False
            issues.append(f"{label} 二进制缺失：{path}")
        else:
            magic = path.read_bytes()[:20]
            is_arm_elf = magic[:4] == b"\x7fELF" and magic[4] == 1 and magic[18:20] == b"\x28\x00"
            checks[f"{label}_arm_elf"] = is_arm_elf
            if not is_arm_elf:
                so_ok = False
                issues.append(f"{label} 二进制不是 32-bit ARM ELF（需 build-hook.sh/build-isolate-hook.sh 交叉编译产物）")
    labels = {
        "fw": f"固件版本不符（应为 {exp['fw']}）",
        "model": f"设备型号不是 {exp['model']}",
        "engine_md5": "mipns-xiaomi 指纹不符（固件/引擎变更，拒绝挂 hook）",
        "asound_md5": "libasound 指纹不符（符号面可能变化，拒绝挂 hook）",
        "aivs_md5": "mico_aivs_lab 指纹不符（拒绝挂隔离 hook）",
        "aivs_sdk_md5": "libaivs_sdk.so 指纹不符（Instruction::build 符号面可能变化）",
        "libc": f"libc 版本不是 {exp['libc']}（hook 兼容性未验证）",
        "snd_sym": "libasound 未导出 snd_pcm_readi 符号",
        "anchor": "init.d/pns 中 xaudio_engine 锚点数量不为 1",
        "aivs_anchor": "init.d/mico_aivs_lab 中 command 锚点数量不为 1",
        "hooked_state": "已挂载状态不一致（双 bind/env 不匹配）",
    }
    for k, ok in checks.items():
        if not ok:
            issues.append(labels.get(k, f"预检失败：{k}"))
    if not so_ok and not issues:
        issues.append("hook 二进制校验失败")
    return {
        "ok": all(checks.values()) and so_ok,
        "checks": checks,
        "issues": issues,
        "expected": exp,
        "got": {k: probe.get(k) for k in exp},
        "hook_mode": "ld_preload_symbol_interposition",
        "got_offsets_patched": False,
    }


class SpeakerController:
    """SSH 控制器；runner 可注入便于 host 单测。"""

    def __init__(self, speaker: str, key: str | None = None, *,
                 runner=None, bridge: str = DEFAULT_BRIDGE,
                 so_local: Path = DEFAULT_SO,
                 isolate_so: Path = DEFAULT_ISOLATE_SO,
                 inject_raw: int = 1, inject_mask: int = 3,
                 inject_gain: int = 255):
        self.speaker = speaker
        self.key = key or os.environ.get("SPEAKER_KEY", "")
        self.bridge = bridge
        self.so_local = Path(so_local)
        self.isolate_so = Path(isolate_so)
        self.inject_raw = int(inject_raw)
        self.inject_mask = int(inject_mask)
        self.inject_gain = int(inject_gain)
        self._runner = runner

    def bridge_host(self) -> str:
        return self.bridge.split(":", 1)[0]

    def remote(self, cmd: str, timeout: float = 20.0, input_bytes: bytes | None = None):
        if self._runner is not None:
            return self._runner(cmd, timeout, input_bytes)
        if not self.key:
            raise SpeakerError("SPEAKER_KEY 未设置（设备 key-only 登录需要私钥）")
        key_path = Path(self.key)
        if not key_path.is_file():
            raise SpeakerError(f"SPEAKER_KEY 不存在：{key_path}")
        try:
            mode = key_path.stat().st_mode & 0o777
            if mode & 0o077:
                raise SpeakerError(
                    f"私钥权限过宽（{oct(mode)}）；复制到 ext4 并 chmod 600 后重试：{key_path}"
                )
        except OSError:
            pass
        cmdline = ["ssh", *SSH_OPTS, "-i", str(key_path), self.speaker, cmd]
        try:
            r = subprocess.run(
                cmdline, input=input_bytes, capture_output=True, timeout=timeout
            )
        except subprocess.TimeoutExpired as e:
            raise SpeakerError(f"SSH 超时 ({timeout}s): {cmd[:80]}") from e
        return (r.returncode,
                r.stdout.decode("utf-8", "replace"),
                r.stderr.decode("utf-8", "replace"))

    def probe(self) -> dict:
        rc, out, err = self.remote(PROBE_CMD, timeout=15)
        if rc != 0:
            raise SpeakerError(f"SSH 探测失败 rc={rc}: {err.strip()[:200]}")
        data = parse_probe(out)
        if "fw" not in data and "engine_pid" not in data:
            raise SpeakerError(f"无法解析设备探测输出：{out[:200]}")
        return data

    def preflight(self, expected: dict | None = None) -> dict:
        probe = self.probe()
        # 仅当引擎确实带 hook env 才按 hooked 状态校验；只剩 bind（半开状态）
        # 允许 preflight 通过，由 on() 检测后先 off 收敛。
        hooked = bool(probe.get("env_ld_preload"))
        return evaluate_preflight(probe, expected, hooked=hooked,
                                  local_so=self.so_local, isolate_so=self.isolate_so)

    def bridge_status(self, timeout: float = 2.0) -> dict:
        url = f"http://{self.bridge}/api/inject"
        try:
            with urllib.request.urlopen(url, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except Exception as e:  # noqa: BLE001
            return {"reachable": False, "error": f"{type(e).__name__}: {e}"}

    def status(self) -> dict:
        probe = self.probe()
        pid = int(probe.get("engine_pid") or 0)
        apid = int(probe.get("aivs_pid") or 0)
        hook_env = {
            "LD_PRELOAD": probe.get("env_ld_preload", ""),
            "INJECT_TCP": probe.get("env_inject_tcp", ""),
            "INJECT_RAW": probe.get("env_inject_raw", ""),
            "INJECT_MASK": probe.get("env_inject_mask", ""),
            "INJECT_GAIN": probe.get("env_inject_gain", ""),
            "INJECT_LOG": probe.get("env_inject_log", ""),
        }
        aivs_preload = probe.get("aivs_env_ld_preload", "")
        hooked = bool(hook_env["LD_PRELOAD"] or hook_env["INJECT_TCP"])
        isolated = REMOTE_ISOLATE_SO in aivs_preload
        hb = parse_heartbeat(probe.get("log_tail", ""))
        iso_state = parse_isolation_state(probe.get("iso_state", ""))
        expected_bridge = f"{self.bridge_host()}:9093"
        env_matches = (
            REMOTE_SO in hook_env["LD_PRELOAD"]
            and hook_env["INJECT_TCP"] == expected_bridge
            and hook_env["INJECT_RAW"] == str(self.inject_raw)
            and hook_env["INJECT_MASK"] == str(self.inject_mask)
        )
        bridge = self.bridge_status()
        bridge_enabled = bool(bridge.get("enabled"))
        relay_tcp = int(probe.get("relay_tcp") or 0) > 0
        tmp_so_md5 = probe.get("tmp_so_md5", "")
        local_so_md5 = md5_file(self.so_local) if self.so_local.is_file() else ""
        iso_so_md5 = probe.get("iso_so_md5", "")
        local_iso_md5 = md5_file(self.isolate_so) if self.isolate_so.is_file() else ""
        tmp_clean = (not probe.get("tmp_files")) and probe.get("bind") != "1" and probe.get("aivs_bind") != "1"
        preflight = evaluate_preflight(probe, hooked=False, local_so=self.so_local,
                                       isolate_so=self.isolate_so)
        issues = []
        if not pid:
            issues.append("engine_not_running")
        if not apid:
            issues.append("aivs_process_not_running")
        if hooked and not env_matches:
            issues.append("hook_env_mismatch")
        if hooked and probe.get("bind") != "1":
            issues.append("bind_missing")
        if hooked and tmp_so_md5 and local_so_md5 and tmp_so_md5 != local_so_md5:
            issues.append("hook_so_md5_mismatch")
        if not isolated and (hooked or probe.get("aivs_bind") == "1"):
            issues.append("isolation_hook_missing")
        if isolated and probe.get("aivs_bind") != "1":
            issues.append("aivs_bind_missing")
        if isolated and iso_so_md5 and local_iso_md5 and iso_so_md5 != local_iso_md5:
            issues.append("isolation_so_md5_mismatch")
        if bridge_enabled and hooked and not relay_tcp:
            issues.append("relay_tcp_disconnected")
        return {
            "ok": not issues,
            "mode": "hook" if hooked else "native",
            "native_wake_available": not hooked,
            "hooked": hooked,
            "isolated": isolated,
            "isolation_active": isolated and int(probe.get("iso_on") or 0) > 0,
            "isolation_state": iso_state,
            "isolation_log_tail": probe.get("iso_log_tail", ""),
            "engine_pid": pid or None,
            "aivs_pid": apid or None,
            "engine_cmd": probe.get("engine_cmd", ""),
            "hook_env": hook_env,
            "aivs_ld_preload": aivs_preload,
            "env_matches_expected": env_matches,
            "bind_mounted": probe.get("bind") == "1",
            "aivs_bind_mounted": probe.get("aivs_bind") == "1",
            "tmp_clean": tmp_clean,
            "tmp_so_md5": tmp_so_md5,
            "local_so_md5": local_so_md5,
            "iso_so_md5": iso_so_md5,
            "local_iso_md5": local_iso_md5,
            "relay_tcp_established": relay_tcp,
            "hook_heartbeat": hb,
            "inject_line_count": int(probe.get("inject_line") or 0),
            "isolate_line_count": int(probe.get("isolate_line") or 0),
            "log_mtime": int(probe.get("log_mtime") or 0),
            "bridge_inject": bridge,
            "preflight": preflight,
            "issues": issues,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }

    def _upload_so(self, src: Path, dst: str) -> None:
        if not src.is_file():
            raise SpeakerError(f"找不到 hook 二进制：{src}")
        data = src.read_bytes()
        cmd = (
            f"rm -f {dst} && cat > {dst} && chmod 755 {dst} "
            f"&& md5sum {dst}"
        )
        rc, out, err = self.remote(cmd, timeout=30, input_bytes=data)
        if rc != 0:
            raise SpeakerError(f"上传 hook 失败 rc={rc}: {err.strip()[:200]}")
        local_md5 = md5_file(src)
        if local_md5 not in out:
            raise SpeakerError(f"hook 传输校验失败（本地 {local_md5}，远端 {out.strip()[:120]}）")

    def _patch_and_mount(self) -> None:
        env_line = (
            f"procd_set_param env LD_PRELOAD={REMOTE_SO} "
            f"INJECT_TCP={self.bridge_host()}:9093 INJECT_LOG={REMOTE_LOG} "
            f"INJECT_GAIN={self.inject_gain} INJECT_RAW={self.inject_raw} "
            f"INJECT_MASK={self.inject_mask}"
        )
        # aivs hook：保留既有 LD_PRELOAD（如 procd 自带 /lib/libsetlbf.so），追加隔离 .so
        remote = f'''
mkdir -p /tmp/custom
cp {INIT_REMOTE} {INIT_PATCHED}
VL=$(grep -n '{ANCHOR_LINE}' {INIT_PATCHED} | cut -d: -f1 | head -1)
if [ -z "$VL" ]; then echo LX06KEY:err=no_anchor; exit 11; fi
sed -i "${{VL}}i\\        {env_line}" {INIT_PATCHED}
n=$(grep -c 'INJECT_TCP' {INIT_PATCHED})
if [ "$n" != "1" ]; then echo LX06KEY:err=patch_count_$n; exit 12; fi
umount {INIT_REMOTE} 2>/dev/null
mount --bind {INIT_PATCHED} {INIT_REMOTE} || {{ echo LX06KEY:err=bind_failed; exit 13; }}
grep -q 'INJECT_TCP' {INIT_REMOTE} || {{ echo LX06KEY:err=bind_verify; exit 14; }}

cp {INIT_AIVS_REMOTE} {INIT_AIVS_PATCHED}
AL=$(grep -n '{AIVS_ANCHOR_LINE}' {INIT_AIVS_PATCHED} | cut -d: -f1 | head -1)
if [ -z "$AL" ]; then echo LX06KEY:err=aivs_no_anchor; exit 15; fi
EXIST=$(grep 'procd_set_param env' {INIT_AIVS_PATCHED} | grep -o 'LD_PRELOAD=[^ ]*' | head -1 | cut -d= -f2-)
NEW_LOAD="${{EXIST:+$EXIST:}}{REMOTE_ISOLATE_SO}"
sed -i "${{AL}}i\\        procd_set_param env LD_PRELOAD=$NEW_LOAD" {INIT_AIVS_PATCHED}
na=$(grep -c 'aivs_isolate.so' {INIT_AIVS_PATCHED})
if [ "$na" != "1" ]; then echo LX06KEY:err=aivs_patch_count_$na; exit 16; fi
umount {INIT_AIVS_REMOTE} 2>/dev/null
mount --bind {INIT_AIVS_PATCHED} {INIT_AIVS_REMOTE} || {{ echo LX06KEY:err=aivs_bind_failed; exit 17; }}
grep -q 'aivs_isolate.so' {INIT_AIVS_REMOTE} || {{ echo LX06KEY:err=aivs_bind_verify; exit 18; }}
echo LX06KEY:bind_mounted=1
'''
        rc, out, err = self.remote(remote, timeout=25)
        if rc != 0 or "LX06KEY:bind_mounted=1" not in out:
            raise SpeakerError(f"init 补丁/bind 失败 rc={rc}: {out.strip()[-200:]} {err.strip()[:120]}")

    def _restart_and_wait(self, want_hook: bool, timeout: float = 16.0) -> None:
        mode = "hook" if want_hook else "native"
        poll = rf'''
/etc/init.d/pns restart
/etc/init.d/mico_aivs_lab restart
i=0
while [ $i -lt 30 ]; do
  pid=$(pidof mipns-xiaomi | head -1)
  apid=$(pidof mico_aivs_lab | head -1)
  if [ -n "$pid" ] && [ -n "$apid" ]; then
    pld=$(tr '\0' '\n' < /proc/$pid/environ 2>/dev/null | grep '^LD_PRELOAD=' | head -1 | cut -d= -f2-)
    ald=$(tr '\0' '\n' < /proc/$apid/environ 2>/dev/null | grep '^LD_PRELOAD=' | head -1 | cut -d= -f2-)
    if [ "{mode}" = "hook" ]; then
      case "$pld" in *{REMOTE_SO}*) p_ok=1 ;; *) p_ok=0 ;; esac
      case "$ald" in *{REMOTE_ISOLATE_SO}*) a_ok=1 ;; *) a_ok=0 ;; esac
      if [ "$p_ok" = "1" ] && [ "$a_ok" = "1" ]; then
        echo "LX06KEY:wait=hook pid=$pid apid=$apid"; exit 0
      fi
    else
      if [ -z "$pld" ] && [ -z "$ald" ]; then
        echo "LX06KEY:wait=native pid=$pid apid=$apid"; exit 0
      fi
    fi
  fi
  sleep 0.5 2>/dev/null || sleep 1
  i=$((i+1))
done
echo "LX06KEY:wait=timeout pid=${{pid:-}} apid=${{apid:-}}"; exit 21
'''
        rc, out, err = self.remote(poll, timeout=timeout + 10)
        marker = "LX06KEY:wait=hook" if want_hook else "LX06KEY:wait=native"
        if rc != 0 or marker not in out:
            raise SpeakerError(
                f"引擎重启等待失败（期望 {marker}）rc={rc} out={out.strip()[-160:]} err={err.strip()[:120]}"
            )

    def on(self) -> dict:
        pre = self.preflight()
        if not pre["ok"]:
            return {"ok": False, "stage": "preflight", "preflight": pre,
                    "error": "; ".join(pre["issues"])}
        cur = self.status()
        so_synced = bool(
            cur.get("local_so_md5")
            and cur.get("tmp_so_md5") == cur.get("local_so_md5")
            and cur.get("local_iso_md5")
            and cur.get("iso_so_md5") == cur.get("local_iso_md5")
        )
        if (cur["hooked"] and cur["isolated"] and cur["env_matches_expected"]
                and cur["bind_mounted"] and cur["aivs_bind_mounted"]
                and so_synced and cur["ok"]):
            return {"ok": True, "already_on": True, "status": cur,
                    "native_wake_available": False,
                    "note": "双 hook 已启用（幂等）；hook 期原生小爱唤醒不可用"}
        try:
            if cur["hooked"] or cur["isolated"] or cur["bind_mounted"] or cur["aivs_bind_mounted"]:
                # 收敛到期望配置：先回原生再挂
                self.off()
            self._upload_so(self.so_local, REMOTE_SO)
            self._upload_so(self.isolate_so, REMOTE_ISOLATE_SO)
            self._patch_and_mount()
            self._restart_and_wait(want_hook=True)
            # 等 hook 连上 bridge（若 bridge inject 已启用）
            deadline = time.monotonic() + 5.0
            st = self.status()
            while (st["bridge_inject"].get("enabled") and not st["relay_tcp_established"]
                   and time.monotonic() < deadline):
                time.sleep(0.2)
                st = self.status()
            issues = []
            if not st["hooked"] or not st["env_matches_expected"]:
                issues.append("hook_env_verify_failed")
            if not st["isolated"]:
                issues.append("isolation_hook_verify_failed")
            if not st["bind_mounted"] or not st["aivs_bind_mounted"]:
                issues.append("bind_verify_failed")
            if st["bridge_inject"].get("enabled") and not st["relay_tcp_established"]:
                issues.append("relay_tcp_not_connected")
            if issues:
                rb = self.off()
                return {"ok": False, "stage": "verify", "issues": issues,
                        "rollback": rb, "error": "; ".join(issues)}
            return {"ok": True, "already_on": False, "status": st,
                    "native_wake_available": False,
                    "note": "双 hook 已启用；注入窗口内原生 NLU/TTS 隔离，窗口外 fail-open；off 或设备重启即恢复"}
        except Exception as e:  # noqa: BLE001
            rb = None
            try:
                rb = self.off()
            except Exception as re:  # noqa: BLE001
                rb = {"ok": False, "error": f"{type(re).__name__}: {re}"}
            return {"ok": False, "stage": "apply", "error": f"{type(e).__name__}: {e}",
                    "rollback": rb}

    def off(self) -> dict:
        st0 = self.status()
        if (not st0["hooked"] and not st0["isolated"]
                and not st0["bind_mounted"] and not st0["aivs_bind_mounted"]
                and st0["tmp_clean"]):
            return {"ok": True, "already_off": True, "status": st0,
                    "native_wake_available": True}
        remote = f'''
umount {INIT_REMOTE} 2>/dev/null || true
umount {INIT_AIVS_REMOTE} 2>/dev/null || true
if [ "$(mount 2>/dev/null | grep -c ' /etc/init.d/pns ')" = "1" ]; then
  echo LX06KEY:err=umount_failed; exit 31
fi
if [ "$(mount 2>/dev/null | grep -c ' /etc/init.d/mico_aivs_lab ')" = "1" ]; then
  echo LX06KEY:err=aivs_umount_failed; exit 32
fi
'''
        try:
            rc, out, err = self.remote(remote, timeout=20)
            if rc != 0 or "LX06KEY:err=" in out:
                raise SpeakerError(f"解绑失败 rc={rc}: {out.strip()[-160:]} {err.strip()[:120]}")
            self._restart_and_wait(want_hook=False)
        finally:
            # 无论如何清理现场（tmpfs 文件）
            files = " ".join(TMP_FILES)
            self.remote(f"rm -f {files} 2>/dev/null; rmdir /tmp/custom 2>/dev/null || true", timeout=15)
        st = self.status()
        issues = []
        if st["hooked"] or st["isolated"]:
            issues.append("hook_env_still_present")
        if st["bind_mounted"] or st["aivs_bind_mounted"]:
            issues.append("bind_still_mounted")
        if not st["engine_pid"] or not st["aivs_pid"]:
            issues.append("engine_not_running")
        if not st["tmp_clean"]:
            issues.append("tmp_not_clean")
        if issues:
            return {"ok": False, "stage": "verify", "issues": issues, "status": st,
                    "error": "; ".join(issues)}
        return {"ok": True, "already_off": False, "status": st,
                "native_wake_available": True, "note": "已回滚双进程为原生，现场清理完毕"}

    def watchdog(self, max_on_s: float = 600.0, interval_s: float = 1.0,
                 grace_s: float = 5.0) -> dict:
        """看门狗：异常/超时自动回滚原生，避免 hook 故障阻塞原生语音恢复。"""
        t0 = time.monotonic()
        bad_since: float | None = None
        last_mixed = None
        stall_since: float | None = None
        reason = None
        polls = 0
        while True:
            polls += 1
            st = self.status()
            now = time.monotonic()
            if (not st["hooked"] or not st["isolated"] or not st["engine_pid"]
                    or not st["aivs_pid"] or not st["bind_mounted"]
                    or not st["aivs_bind_mounted"]):
                if bad_since is None:
                    bad_since = now
                elif now - bad_since >= grace_s:
                    reason = "hook_lost_or_engine_down"
                    break
            else:
                bad_since = None
            if st["bridge_inject"].get("enabled") and not st["relay_tcp_established"]:
                if bad_since is None:
                    bad_since = now
                elif now - bad_since >= grace_s:
                    reason = "relay_disconnected"
                    break
            else:
                bad_since = None
            active_window = bool(
                ((st["bridge_inject"].get("relay") or {}).get("active"))
                or (st["bridge_inject"].get("gate") == "open")
            )
            hb = st["hook_heartbeat"]
            mixed = hb.get("mixed_frames")
            if active_window and mixed is not None:
                if last_mixed is None or mixed != last_mixed:
                    last_mixed = mixed
                    stall_since = None
                else:
                    if stall_since is None:
                        stall_since = now
                    elif now - stall_since >= grace_s:
                        reason = "injection_stalled"
                        break
            if now - t0 >= max_on_s:
                reason = "max_on_timeout"
                break
            time.sleep(interval_s)
        rb = self.off()
        return {
            "ok": rb.get("ok", False),
            "reason": reason,
            "rolled_back": bool(rb.get("ok")),
            "watchdog_polls": polls,
            "rollback": rb,
            "native_wake_available": True if rb.get("ok") else None,
        }


def _expected_from_env() -> dict:
    exp = {}
    for key, env in (
        ("fw", "EXPECTED_FW"), ("engine_md5", "EXPECTED_ENGINE_MD5"),
        ("asound_md5", "EXPECTED_ASOUND_MD5"), ("aivs_md5", "EXPECTED_AIVS_MD5"),
        ("aivs_sdk_md5", "EXPECTED_AIVS_SDK_MD5"), ("libc", "EXPECTED_LIBC"),
    ):
        val = os.environ.get(env)
        if val:
            exp[key] = val
    return exp


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="LX06 双 hook 生命周期（on/off/status/preflight/watchdog）")
    ap.add_argument("cmd", choices=["on", "off", "status", "preflight", "watchdog"])
    ap.add_argument("--speaker", default=os.environ.get("SPEAKER", DEFAULT_SPEAKER))
    ap.add_argument("--key", default=os.environ.get("SPEAKER_KEY", ""))
    ap.add_argument("--bridge", default=os.environ.get("BRIDGE", DEFAULT_BRIDGE))
    ap.add_argument("--so", default=os.environ.get("SO_LOCAL", str(DEFAULT_SO)))
    ap.add_argument("--isolate-so", default=os.environ.get("ISOLATE_SO", str(DEFAULT_ISOLATE_SO)))
    ap.add_argument("--raw", type=int, default=int(os.environ.get("INJECT_RAW", "1")))
    ap.add_argument("--mask", type=int, default=int(os.environ.get("INJECT_MASK", "3")))
    ap.add_argument("--gain", type=int, default=int(os.environ.get("INJECT_GAIN", "255")))
    ap.add_argument("--max-on-s", type=float, default=float(os.environ.get("WATCHDOG_MAX_ON_S", "600")))
    ap.add_argument("--interval-s", type=float, default=1.0)
    ap.add_argument("--grace-s", type=float, default=5.0)
    ap.add_argument("--json", action="store_true", help="JSON 输出")
    args = ap.parse_args(argv)

    ctl = SpeakerController(
        args.speaker, args.key, bridge=args.bridge, so_local=Path(args.so),
        isolate_so=Path(args.isolate_so),
        inject_raw=args.raw, inject_mask=args.mask, inject_gain=args.gain,
    )
    try:
        if args.cmd == "preflight":
            out = ctl.preflight(_expected_from_env())
        elif args.cmd == "status":
            out = ctl.status()
        elif args.cmd == "on":
            out = ctl.on()
        elif args.cmd == "off":
            out = ctl.off()
        else:
            out = ctl.watchdog(args.max_on_s, args.interval_s, args.grace_s)
    except SpeakerError as e:
        out = {"ok": False, "error": str(e)}
        if args.json:
            print(json.dumps(out, ensure_ascii=False))
        else:
            print(f"✗ {e}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        if args.cmd in ("on", "off", "watchdog") and out.get("ok"):
            note = out.get("note")
            if note:
                print(f"✔ {note}")
            elif args.cmd == "watchdog":
                print(f"✔ 看门狗回滚完成 reason={out.get('reason')}")
    ok = bool(out.get("ok"))
    if args.cmd == "status" and not out.get("issues"):
        ok = True
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
