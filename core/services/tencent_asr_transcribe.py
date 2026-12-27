"""腾讯云 ASR → CODEG 兼容 OpenAI 转写端点（与 LX06 端点并列）。

POST /v1/audio/transcriptions（multipart file + model=tencent-* → {"text": "..."}）：
  鉴权复用 bridge /v1/ 的 BRIDGE_API_TOKENS Bearer（api_auth_middleware），
  独立受 TENCENT_ASR_ENABLE 控制，不依赖 LX06 注入链路/设备 hook/CIDR。
  SecretId/SecretKey 仅从环境变量读取，不落日志、不入库、不进镜像。
  失败关闭：缺配置/上游报错/空结果如实返回 4xx/5xx，绝不返回空串伪造成功。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import io
import json
import os
import re
import subprocess
import tempfile
import time
import wave
from datetime import datetime, timezone
from pathlib import Path

import aiohttp
from aiohttp import web

from core.utils.logger import logger

ENDPOINT = "https://asr.tencentcloudapi.com"
HOST = "asr.tencentcloudapi.com"
SERVICE = "asr"
VERSION = "2019-06-14"
CONTENT_TYPE = "application/json; charset=utf-8"

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_DURATION_S = 600.0
CHUNK_MAX_S = 50.0
CHUNK_MAX_BASE64_BYTES = 2_000_000  # 编码后 < 3MB（SentenceRecognition 上限）
REQUEST_TIMEOUT_S = 20.0
SAMPLE_RATE = 16000

MODELS: dict[str, str] = {
    "tencent-16k-zh": "16k_zh",
    "tencent-16k-zh-PY": "16k_zh-PY",
    "tencent-16k-en": "16k_en",
}
DEFAULT_MODEL = "tencent-16k-zh-PY"  # Vibe coding 场景默认：中英混说


class AsrUpstreamError(Exception):
    def __init__(self, code: str, status: int = 502):
        super().__init__(code)
        self.code = code
        self.status = status


def parse_multipart(content_type: str, body: bytes) -> dict[str, bytes]:
    """解析 multipart/form-data，返回 {field_name: bytes}（仅标准库，与 LX06 端点同口径）。"""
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


def is_tencent_model(model: str) -> bool:
    return model.strip().startswith("tencent-")


def _truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _err(message: str, code: str, status: int) -> web.Response:
    return web.json_response(
        {"error": {"message": message, "type": "server_error", "code": code}},
        status=status,
    )


def tc3_authorization(payload: str, secret_id: str, secret_key: str, timestamp: int) -> str:
    """腾讯云 API 3.0 TC3-HMAC-SHA256 签名（服务 asr，region 留空）。"""
    date = datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d")
    canonical = "\n".join([
        "POST",
        "/",
        "",
        f"content-type:{CONTENT_TYPE}",
        f"host:{HOST}",
        "",
        "content-type;host",
        hashlib.sha256(payload.encode("utf-8")).hexdigest(),
    ])
    scope = f"{date}/{SERVICE}/tc3_request"
    string_to_sign = "\n".join([
        "TC3-HMAC-SHA256",
        str(timestamp),
        scope,
        hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
    ])

    def _hmac(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    secret_date = _hmac(("TC3" + secret_key).encode("utf-8"), date)
    secret_service = _hmac(secret_date, SERVICE)
    secret_signing = _hmac(secret_service, "tc3_request")
    signature = hmac.new(
        secret_signing, string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return (
        f"TC3-HMAC-SHA256 Credential={secret_id}/{scope}, "
        f"SignedHeaders=content-type;host, Signature={signature}"
    )


def decode_pcm16k(audio: bytes) -> bytes:
    """任意 ffmpeg 可读音频 → 16k/mono/S16LE，尾部补 150ms 静音便于末字收尾。"""
    with tempfile.TemporaryDirectory(prefix="tencent_asr_") as td:
        src = Path(td) / "input.audio"
        src.write_bytes(audio)
        r = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(src), "-f", "s16le",
             "-acodec", "pcm_s16le", "-ac", "1", "-ar", str(SAMPLE_RATE), "-"],
            capture_output=True, timeout=30,
        )
        if r.returncode != 0 or len(r.stdout) < 2:
            raise ValueError("ffmpeg 解码失败")
    return r.stdout + bytes(int(0.15 * SAMPLE_RATE) * 2)


def pcm_to_wav(pcm: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm)
    return buf.getvalue()


def split_pcm_chunks(pcm: bytes, max_s: float = CHUNK_MAX_S) -> list[bytes]:
    """按低能量静音点切 ≤50s 分片（无合适静音点则定长切），避开 60s 上限。"""
    frame_bytes = 2
    max_frames = int(max_s * SAMPLE_RATE)
    total_frames = len(pcm) // frame_bytes
    if total_frames <= max_frames:
        return [pcm]

    chunks: list[bytes] = []
    start = 0
    while start < total_frames:
        end = min(start + max_frames, total_frames)
        if end < total_frames:
            probe_from = max(start + max_frames - int(2.0 * SAMPLE_RATE), start + 1)
            best_frame = end
            best_energy = None
            win = int(0.02 * SAMPLE_RATE)
            for pos in range(probe_from, end - win, win):
                seg = pcm[pos * 2:(pos + win) * 2]
                energy = sum(abs(x) for x in memoryview(seg).cast("h"))
                if best_energy is None or energy < best_energy:
                    best_energy, best_frame = energy, pos
            end = max(start + 1, best_frame)
        chunks.append(pcm[start * frame_bytes:end * frame_bytes])
        start = end
    return chunks


async def sentence_recognition(
    session: aiohttp.ClientSession, wav: bytes, engine: str, secret_id: str, secret_key: str,
    hotwords: str = "",
) -> str:
    """调用 SentenceRecognition，返回识别文本；上游错误统一抛 AsrUpstreamError。"""
    ts = int(time.time())
    body = {
        "EngSerViceType": engine,
        "SourceType": 1,
        "VoiceFormat": "wav",
        "Data": base64.b64encode(wav).decode("ascii"),
        "DataLen": len(wav),
    }
    if hotwords:
        body["HotwordList"] = hotwords  # 临时热词表，形如 "pnpm|11,TypeScript|8"
    payload = json.dumps(body, separators=(",", ":"))
    headers = {
        "Authorization": tc3_authorization(payload, secret_id, secret_key, ts),
        "Content-Type": CONTENT_TYPE,
        "Host": HOST,
        "X-TC-Action": "SentenceRecognition",
        "X-TC-Timestamp": str(ts),
        "X-TC-Version": VERSION,
    }
    try:
        async with session.post(
            ENDPOINT, data=payload.encode("utf-8"), headers=headers,
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S),
        ) as resp:
            body = await resp.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError):
        raise AsrUpstreamError("network_or_timeout", 504) from None

    response = body.get("Response") if isinstance(body, dict) else None
    if not isinstance(response, dict):
        raise AsrUpstreamError("invalid_upstream_response", 502)
    err = response.get("Error")
    if err:
        code = str(err.get("Code", "unknown"))
        if any(k in code for k in ("LimitExceeded", "ResourceInsufficient", "UserHasNo", "Quota")):
            raise AsrUpstreamError(code, 429)
        raise AsrUpstreamError(code, 502)
    return str(response.get("Result") or "").strip()


def resolve_engine(model: str) -> str:
    if model in MODELS:
        return MODELS[model]
    return os.environ.get("TENCENT_ASR_ENGINE", "16k_zh").strip() or "16k_zh"


async def handle_v1_models(request: web.Request, server) -> web.Response:
    """GET /v1/models 的腾讯云 ASR 部分。"""
    return web.json_response({
        "object": "list",
        "data": [{"id": mid, "object": "model", "owned_by": "tencent-cloud-asr"} for mid in MODELS],
    })


async def handle_v1_transcriptions(request: web.Request, server) -> web.Response:
    """CODEG 兼容转写入口（腾讯云 ASR）。"""
    if not _truthy("TENCENT_ASR_ENABLE"):
        return _err("腾讯云 ASR 未启用（TENCENT_ASR_ENABLE）", "tencent_asr_disabled", 503)
    secret_id = os.environ.get("TENCENT_ASR_SECRET_ID", "").strip()
    secret_key = os.environ.get("TENCENT_ASR_SECRET_KEY", "").strip()
    if not secret_id or not secret_key:
        return _err("腾讯云 ASR 密钥未配置", "tencent_asr_config_unset", 503)

    length = int(request.headers.get("Content-Length", "0") or "0")
    if length <= 0 or length > MAX_UPLOAD_BYTES:
        return _err("empty or too large audio", "invalid_request", 413)
    try:
        parts = parse_multipart(request.headers.get("Content-Type", ""), await request.read())
    except ValueError:
        return _err("invalid multipart body", "invalid_request", 400)
    audio = parts.get("file")
    if not audio:
        return _err("missing multipart field 'file'", "invalid_request", 400)

    model = (parts.get("model") or DEFAULT_MODEL.encode()).decode("utf-8", "replace").strip()
    engine = resolve_engine(model)
    try:
        pcm = decode_pcm16k(audio)
    except (ValueError, subprocess.SubprocessError):
        return _err("audio decode failed", "invalid_audio", 400)
    if len(pcm) // 2 > int(MAX_DURATION_S * SAMPLE_RATE):
        return _err("audio too long (max 600s)", "audio_too_long", 413)

    chunks = []
    for chunk in split_pcm_chunks(pcm):
        wav = pcm_to_wav(chunk)
        if len(base64.b64encode(wav)) > CHUNK_MAX_BASE64_BYTES:
            return _err("audio chunk too large", "audio_too_large", 413)
        chunks.append(wav)

    hotwords = os.environ.get("TENCENT_ASR_HOTWORDS", "").strip()
    t0 = time.monotonic()
    texts: list[str] = []
    try:
        async with aiohttp.ClientSession() as session:
            for wav in chunks:
                text = await sentence_recognition(
                    session, wav, engine, secret_id, secret_key, hotwords=hotwords)
                if text:
                    texts.append(text)
    except AsrUpstreamError as e:
        logger.warning(f"[TencentASR] upstream code={e.code} model={model} chunks={len(chunks)}")
        return _err(f"tencent asr upstream error: {e.code}", "tencent_asr_upstream", e.status)

    result = "".join(texts).strip()
    if not result:
        logger.warning(f"[TencentASR] empty result model={model} chunks={len(chunks)}")
        return _err("empty recognition result", "empty_result", 502)
    logger.info(
        f"[TencentASR] ok model={model} engine={engine} chunks={len(chunks)} "
        f"chars={len(result)} ms={round((time.monotonic() - t0) * 1000)}"
    )
    return web.json_response({"text": result})
