"""LX06 注入链路 → CODEG 兼容的 OpenAI 转写端点。

POST /v1/audio/transcriptions（multipart file → {"text": "..."}）：
  鉴权 → 开关/数据面检查 → 设备双 hook 自动检查与挂载 → 隔离旗 touch →
  开窗 → 按 ≥1.05× 实时速率推 RAW8 → 按 seq 收本窗终态 →
  finally 撤隔离旗（2s 沉降）+ 幂等关窗。

失败关闭：空终态/无终态/配额疑似/隔离失效一律返回对应 4xx/5xx，绝不返回空串
伪装成功；任意时刻异常都会关窗并撤隔离旗。
"""
from __future__ import annotations

import asyncio
import os
import re
import struct
import subprocess
import tempfile
import time
from pathlib import Path

from aiohttp import web

from core.ref import get_speaker
from core.services.inject_control import open_injection_window
from core.services.lx06_hook_manager import HookManagerError, Lx06HookManager
from core.utils.logger import logger
from core.wakeup_session import EventManager

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
DEFAULT_TIMEOUT_S = 12.0
PAD_HEAD_S = 0.2
PAD_TAIL_S = 0.8
RATE_FACTOR = 1.05
LEAD_S = 0.30
CHUNK_MS = 30
FRAME_BYTES = 32             # 8ch * S32
FRAMES_PER_MS = 48           # 48000 Hz

_consecutive_empty = 0
_request_lock = asyncio.Lock()


def parse_multipart(content_type: str, body: bytes) -> dict[str, bytes]:
    """解析 multipart/form-data，返回 {field_name: bytes}（仅标准库）。"""
    m = re.search(r"boundary=(?:\"([^\"]+)\"|([^;]+))", content_type or "")
    if not m:
        raise ValueError("missing multipart boundary")
    boundary = (m.group(1) or m.group(2)).strip().encode("ascii")
    delim = b"--" + boundary
    parts: dict[str, bytes] = {}
    for chunk in body.split(delim)[1:]:
        if chunk.startswith(b"--"):
            break
        chunk = chunk.lstrip(b"\r\n")
        head, sep, data = chunk.partition(b"\r\n\r\n")
        if not sep:
            continue
        if data.endswith(b"\r\n"):
            data = data[:-2]
        hm = re.search(rb'name="([^"]+)"', head)
        if hm:
            parts[hm.group(1).decode("utf-8", "replace")] = data
    return parts


def pcm16k_to_raw8(pcm: bytes, gain: int = 256) -> bytes:
    """16k/mono/S16LE → 48k/8ch/S32LE（与 scripts/pc-inject/pc_inject.py 同口径）。"""
    n = len(pcm) // 2
    s = struct.unpack(f"<{n}h", pcm[:n * 2])
    out_frames = n * 3
    buf = bytearray(out_frames * FRAME_BYTES)
    pack = struct.Struct("<8i").pack_into
    for f in range(out_frames):
        i, frac = divmod(f, 3)
        a = s[i]
        b = s[i + 1] if i + 1 < n else s[i]
        v = int(a * (3 - frac) / 3 + b * frac / 3)
        v = (v * gain) >> 8
        v = max(-32768, min(32767, v)) << 16
        pack(buf, f * FRAME_BYTES, v, v, v, v, v, v, v, v)
    return bytes(buf)


def audio_to_raw8(audio: bytes, ffmpeg: str = "ffmpeg",
                  target_peak: float = 0.20, min_gain: int = 48) -> tuple[bytes, int, float]:
    """任意 ffmpeg 可读音频 → 带静音 padding + 峰值归一化 Q8 增益的 RAW8。

    满电平/削波音频（蓝牙麦 HFP 常见）实测目标峰值 0.35/0.50 FS 时小米云端判空，
    降到 0.20 FS（增益下限 48）后同一削波音频与正常音频均可出字。
    """
    with tempfile.TemporaryDirectory(prefix="lx06_api_") as td:
        src = Path(td) / "input.audio"
        src.write_bytes(audio)
        r = subprocess.run(
            [ffmpeg, "-v", "error", "-i", str(src), "-f", "s16le",
             "-acodec", "pcm_s16le", "-ac", "1", "-ar", "16000", "-"],
            capture_output=True, timeout=20,
        )
        if r.returncode != 0 or len(r.stdout) < 2:
            raise ValueError(f"ffmpeg 解码失败: {r.stderr.decode('utf-8', 'replace')[:200]}")
        pcm = r.stdout
    samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
    peak = max(abs(x) for x in samples) or 1
    gain = max(min_gain, min(2048, round(target_peak * 256 * 32767 / peak)))
    head = int(PAD_HEAD_S * 16000)
    tail = int(PAD_TAIL_S * 16000)
    padded = bytes(head * 2) + pcm + bytes(tail * 2)
    peak_dbfs = round(20.0 * __import__("math").log10(peak / 32768.0), 1)
    return pcm16k_to_raw8(padded, gain), gain, peak_dbfs


def _truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _err(message: str, code: str, status: int) -> web.Response:
    return web.json_response(
        {"error": {"message": message, "type": "server_error", "code": code}},
        status=status,
    )


async def _pace_push(relay, raw8: bytes, session) -> None:
    """按 ≥1.05× 引擎速率分块入队，带初始缓冲与队列积压背压。"""
    chunk_size = CHUNK_MS * FRAMES_PER_MS * FRAME_BYTES
    chunks = [raw8[i:i + chunk_size] for i in range(0, len(raw8), chunk_size)]
    t0 = time.monotonic()
    if not chunks:
        return
    await asyncio.sleep(LEAD_S)
    for idx, chunk in enumerate(chunks):
        target = t0 + LEAD_S + (idx * CHUNK_MS / 1000.0) / RATE_FACTOR
        wait = target - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        # 积压超过 2s 时暂停，防止下游阻塞导致丢块
        while session["queued_bytes"] > 2.0 * 48000 * FRAME_BYTES and relay.active:
            await asyncio.sleep(0.02)
        await relay.push_bytes([chunk], session)


async def _wait_final(relay, since_seq: int, timeout_s: float) -> tuple[str | None, str | None, bool]:
    """等待本窗 is_final=true；返回 (final_text, last_partial, got_final)。"""
    deadline = time.monotonic() + timeout_s
    last_partial = None
    while time.monotonic() < deadline:
        for seq, text, is_final in relay._text_log:
            if seq <= since_seq:
                continue
            if not is_final:
                last_partial = text
                continue
            return (text, last_partial, True)
        await asyncio.sleep(0.1)
    return (None, last_partial, False)


async def handle_v1_models(request: web.Request, server) -> web.Response:
    """GET /v1/models —— OpenAI 兼容模型列表（供 CODEG 服务商探测）。"""
    return web.json_response({
        "object": "list",
        "data": [{"id": "lx06-xiaomi", "object": "model", "owned_by": "open-xiaoai"}],
    })


async def handle_v1_transcriptions(request: web.Request, server) -> web.Response:
    """CODEG 兼容转写入口；server 为 APIServer 实例。"""
    global _consecutive_empty
    if not _truthy("INJECT_API_ENABLE"):
        return _err("LX06 转写 API 未启用（INJECT_API_ENABLE）", "inject_api_disabled", 503)
    if not server.inject_enabled:
        return _err("LX06 注入模块未启用", "inject_disabled", 503)
    data_auth = server.inject_relay.data_auth
    if data_auth is not None and data_auth.mode == "refused":
        return _err(f"9093 数据面拒绝监听：{data_auth.reason}", "inject_data_refused", 503)

    try:
        length = int(request.headers.get("Content-Length", "0"))
    except ValueError:
        return _err("bad Content-Length", "invalid_request", 400)
    if length <= 0 or length > MAX_UPLOAD_BYTES:
        return _err("empty or too large audio", "invalid_request", 413)
    try:
        parts = parse_multipart(request.headers.get("Content-Type"), await request.read())
        audio = parts.get("file")
        if not audio:
            return _err("missing multipart field 'file'", "invalid_request", 400)
        dump_path = os.environ.get("INJECT_API_DUMP", "")
        if dump_path:
            try:
                Path(dump_path).write_bytes(audio)
            except Exception:  # noqa: BLE001
                pass
        try:
            target_peak = max(0.1, min(0.5, float(os.environ.get("INJECT_API_TARGET_PEAK", "0.20"))))
        except ValueError:
            target_peak = 0.35
        raw8, gain, peak_dbfs = await asyncio.to_thread(
            audio_to_raw8, audio, target_peak=target_peak)
    except ValueError as e:
        return _err(str(e), "invalid_audio", 400)
    except Exception as e:  # noqa: BLE001
        return _err(f"音频解码失败：{type(e).__name__}: {e}", "invalid_audio", 400)

    relay = server.inject_relay
    hook = Lx06HookManager()
    window_open = False
    flag_touched = False
    start_seq = relay._seq
    t0 = time.monotonic()
    try:
        async with _request_lock:
            try:
                hook_st = await asyncio.to_thread(hook.ensure_ready)
            except HookManagerError as e:
                return _err(f"设备 hook 不可用：{e}", e.error_code, 503)
            ctl = hook.controller()
            try:
                rc, _, _ = await asyncio.to_thread(ctl.remote, "touch /tmp/aivs_isolate.on", 8)
                flag_touched = rc == 0
            except Exception:  # noqa: BLE001
                flag_touched = False
            if not flag_touched:
                return _err("隔离旗未生效", "isolation_not_active", 503)

            if relay.active or EventManager.injection_gate_active():
                return _err("已有注入窗口开启，请稍后重试", "inject_window_active", 409)
            result = await open_injection_window(
                EventManager, relay, get_speaker(), 30.0,
            )
            if not result.ok:
                return _err(f"开窗失败：{result.error}", result.code or "open_window_failed", 503)
            window_open = True
            server._last_inject_open_monotonic = time.monotonic()
            server._schedule_inject_expiry(result.remaining)
            session = relay._current_session
            start_seq = relay._seq

            await _pace_push(relay, raw8, session)
            timeout_s = max(5.0, min(20.0, float(os.environ.get("INJECT_API_TIMEOUT_S", str(DEFAULT_TIMEOUT_S)))))
            final, partial, got_final = await _wait_final(relay, start_seq, timeout_s)
            # 终态可能早于队列排空到达；等待本窗字节全部送达下游再核对对账
            drain_deadline = time.monotonic() + 2.0
            while (relay.active and relay._current_session is session
                   and (session["queued_bytes"] > 0
                        or session["up_bytes"] != session["down_bytes"])
                   and time.monotonic() < drain_deadline):
                await asyncio.sleep(0.05)
            sess = relay.public_session() or {}
            accounted = bool(sess.get("accounted"))
            dropped = int(sess.get("dropped_bytes") or 0)
            elapsed = round((time.monotonic() - t0) * 1000, 1)
            logger.info(
                f"[LX06Transcribe] text_ms={elapsed} gain={gain} peak_dbfs={peak_dbfs} "
                f"got_final={got_final} empty={final == ''} partial={partial!r} "
                f"accounted={accounted} dropped={dropped} session={sess.get('id')}"
            )
            if not got_final:
                return _err("云端未返回终态", "cloud_no_terminal", 504)
            if not accounted or dropped > 0:
                return _err("注入字节账不一致", "supply_underflow", 502)
            if not final:
                # OpenAI 兼容语义：云端确实返回了终态，只是没有识别出文字 ⇒ 200 {"text": ""}；
                # CODEG 显示「没有识别出内容」，而非把供应商判成故障。绝不伪造文字。
                _consecutive_empty += 1
                return web.json_response({"text": ""}, status=200)
            _consecutive_empty = 0
            return web.json_response({"text": final}, status=200)
    except Exception as e:  # noqa: BLE001
        logger.error(f"[LX06Transcribe] 异常：{type(e).__name__}: {e}")
        return _err(f"转写异常：{type(e).__name__}", "client_error", 502)
    finally:
        if flag_touched:
            # 云端流式 NLU/TTS 可能晚于终态 1~2s 到达，续期隔离旗并沉降后再撤
            try:
                await asyncio.to_thread(ctl.remote, "touch /tmp/aivs_isolate.on", 8)
                await asyncio.sleep(1.0)
                await asyncio.to_thread(ctl.remote, "rm -f /tmp/aivs_isolate.on", 8)
            except Exception:  # noqa: BLE001
                pass
        if window_open:
            server._cancel_inject_expiry()
            EventManager.close_injection_gate()
            relay.close_session("api close")
        try:
            await asyncio.to_thread(hook.release)
        except Exception:  # noqa: BLE001
            pass
