"""LX06 双 hook 自动检查与挂载（bridge 侧，供 /v1/audio/transcriptions 调用）。

复用 `scripts/lx06_speaker_switch.py` 的预检指纹、双 bind、LD_PRELOAD 保留与失败回滚，
仅把 SSH 执行器换成 bridge 容器内已有的 LX06 只读密钥（compose 挂 /app/keys/lx06-ir:ro）。
所有设备写入默认关闭：必须 INJECT_API_ENABLE 与 INJECT_HOOK_AUTO_ON 同时开启才自动挂载；
未开启时只做只读检查，未挂载即失败关闭（503）。
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import lx06_speaker_switch as sw  # noqa: E402

DEFAULT_SPEAKER = "root@10.10.10.20"
DEFAULT_KEY = "/app/keys/lx06-ir/id_rsa"
DEFAULT_ASSETS = "/app/assets"
# 设备侧 hook 必须连 NAS 的 :9093（127.0.0.1 会让设备连自己）
DEFAULT_BRIDGE = os.environ.get("LX06_BRIDGE", "10.10.10.2:9092")


class HookManagerError(RuntimeError):
    """设备 hook 不可用或预检/挂载失败；error_code 供 HTTP 层映射到 503。"""

    def __init__(self, error_code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.error_code = error_code
        self.details = details or {}


def _env_flag(name: str, default: bool = False) -> bool:
    v = os.environ.get(name, "")
    if not v:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


class Lx06HookManager:
    """线程安全的 hook 就绪检查/挂载/卸载；runner 可注入便于离线单测。"""

    def __init__(self, *, key_path: str = DEFAULT_KEY,
                 speaker: str = DEFAULT_SPEAKER,
                 bridge: str = DEFAULT_BRIDGE,
                 assets_dir: str = DEFAULT_ASSETS,
                 auto_on: bool | None = None,
                 auto_off: bool | None = None,
                 inject_mask: int = 7, inject_gain: int = 255,
                 stability_s: float = 1.0,
                 runner=None):
        self.key_path = Path(key_path)
        self.speaker = speaker
        self.bridge = bridge
        self.assets_dir = Path(assets_dir)
        self.auto_on = _env_flag("INJECT_HOOK_AUTO_ON", False) if auto_on is None else bool(auto_on)
        self.auto_off = _env_flag("INJECT_HOOK_AUTO_OFF", False) if auto_off is None else bool(auto_off)
        self.inject_mask = int(inject_mask)
        self.inject_gain = int(inject_gain)
        self.stability_s = float(stability_s)
        self._runner = runner
        self._lock = threading.Lock()

    def _ssh_runner(self, cmd: str, timeout: float, input_bytes: bytes | None = None):
        if not self.key_path.is_file():
            raise HookManagerError("hook_key_missing", f"LX06 SSH 私钥不存在：{self.key_path}")
        known_hosts = self.key_path.parent / "known_hosts"
        opts = [
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=6",
            "-o", "StrictHostKeyChecking=yes",
            "-o", "UserKnownHostsFile=" + str(known_hosts),
            "-o", "HostKeyAlgorithms=+ssh-rsa",
            "-o", "PubkeyAcceptedAlgorithms=+ssh-rsa",
        ]
        argv = ["ssh", *opts, "-i", str(self.key_path), self.speaker, cmd]
        try:
            r = subprocess.run(argv, input=input_bytes, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired as e:
            raise HookManagerError("hook_ssh_timeout", f"SSH 超时 ({timeout}s)") from e
        return (r.returncode,
                r.stdout.decode("utf-8", "replace"),
                r.stderr.decode("utf-8", "replace"))

    def controller(self) -> sw.SpeakerController:
        return sw.SpeakerController(
            self.speaker,
            key=str(self.key_path),
            runner=self._runner or self._ssh_runner,
            bridge=self.bridge,
            so_local=self.assets_dir / "inject-mixer.so",
            isolate_so=self.assets_dir / "aivs-isolate.so",
            inject_raw=1,
            inject_mask=self.inject_mask,
            inject_gain=self.inject_gain,
        )

    def status(self) -> dict:
        try:
            return self.controller().status()
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    def ensure_ready(self) -> dict:
        """确保双 hook 已挂且稳定；失败即抛 HookManagerError（503）。"""
        with self._lock:
            ctl = self.controller()
            try:
                pre = ctl.preflight()
                if not pre.get("ok"):
                    raise HookManagerError("hook_preflight_failed",
                                           "; ".join(pre.get("issues") or ["preflight failed"]),
                                           {"preflight": pre})
                # 第一次只读检查：已挂且稳定直接复用，避免每次请求重启设备进程
                st = ctl.status()
                if not st.get("ok") or not st.get("hooked") or not st.get("isolated"):
                    if not self.auto_on:
                        raise HookManagerError("hook_not_ready",
                                               "; ".join(st.get("issues") or ["hook not ready"]),
                                               {"status": st})
                    res = ctl.on()
                    if not res.get("ok"):
                        raise HookManagerError("hook_apply_failed",
                                               str(res.get("error") or "hook on failed"), res)
                    st = res.get("status") or ctl.status()

                # 稳定性回读：防止 hook 启动崩溃进入 procd 重启循环（曾发生 stat64 缺失）
                p1, a1 = st.get("engine_pid"), st.get("aivs_pid")
                if self.stability_s > 0:
                    time.sleep(self.stability_s)
                st2 = ctl.status()
                if (not st2.get("ok") or not st2.get("isolated")
                        or st2.get("engine_pid") != p1 or st2.get("aivs_pid") != a1):
                    rb = ctl.off() if self.auto_on else None
                    raise HookManagerError("hook_unstable",
                                           "hook PID 不稳定或隔离丢失，已回滚" if rb else "hook PID 不稳定或隔离丢失",
                                           {"status_before": st, "status_after": st2,
                                            "rollback": rb})
                st = st2
                return {"ok": True, "hooked": bool(st.get("hooked")),
                        "isolated": bool(st.get("isolated")),
                        "engine_pid": st.get("engine_pid"), "aivs_pid": st.get("aivs_pid"),
                        "relay_tcp_established": st.get("relay_tcp_established")}
            except HookManagerError:
                raise
            except Exception as e:  # noqa: BLE001
                raise HookManagerError("hook_check_error", f"{type(e).__name__}: {e}") from e

    def release(self) -> dict | None:
        """按配置在请求结束后卸载 hook；默认保持挂载避免每句重启设备进程。"""
        if not self.auto_off:
            return None
        with self._lock:
            try:
                return self.controller().off()
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "error": f"{type(e).__name__}: {e}"}
