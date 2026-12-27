"""腾讯云 ASR 转写分支离线单测（不触发真实网络/密钥）。"""
import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.services import tencent_asr_transcribe as tasr


class FakeRequest:
    def __init__(self, body=b"", headers=None):
        self._body = body
        self.headers = headers or {}

    async def read(self):
        return self._body


def make_body(model="tencent-16k-zh", audio=b"RIFF"):
    boundary = "BOUND"
    return (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n"
        f"{model}\r\n--{boundary}\r\n"
        "Content-Disposition: form-data; name=\"file\"; filename=\"speech.wav\"\r\n\r\n"
    ).encode() + audio + f"\r\n--{boundary}--\r\n".encode()


class TC3SignTests(unittest.TestCase):
    def test_signature_shape_and_determinism(self):
        a = tasr.tc3_authorization('{"a":1}', "AKIDEXAMPLE", "FAKEKEY", 1700000000)
        b = tasr.tc3_authorization('{"a":1}', "AKIDEXAMPLE", "FAKEKEY", 1700000000)
        self.assertEqual(a, b)
        self.assertTrue(a.startswith("TC3-HMAC-SHA256 Credential=AKIDEXAMPLE/"))
        self.assertIn("/asr/tc3_request, SignedHeaders=content-type;host, Signature=", a)
        self.assertEqual(len(a.rsplit("Signature=", 1)[1]), 64)
        self.assertNotEqual(a, tasr.tc3_authorization('{"a":2}', "AKIDEXAMPLE", "FAKEKEY", 1700000000))

    def test_parse_multipart_and_model(self):
        parts = tasr.parse_multipart(
            "multipart/form-data; boundary=BOUND", make_body("tencent-16k-zh", b"ABCD")
        )
        self.assertEqual(parts["model"], b"tencent-16k-zh")
        self.assertEqual(parts["file"], b"ABCD")
        self.assertTrue(tasr.is_tencent_model("tencent-16k-zh"))
        self.assertFalse(tasr.is_tencent_model("lx06-xiaomi"))


class ChunkTests(unittest.TestCase):
    def test_short_audio_single_chunk(self):
        pcm = b"\x00\x00" * (10 * tasr.SAMPLE_RATE)
        self.assertEqual(tasr.split_pcm_chunks(pcm), [pcm])

    def test_long_audio_split_and_cover(self):
        pcm = b"\x00\x00" * (120 * tasr.SAMPLE_RATE)
        chunks = tasr.split_pcm_chunks(pcm)
        self.assertGreater(len(chunks), 2)
        self.assertEqual(b"".join(chunks), pcm)
        for c in chunks:
            self.assertLessEqual(len(c) // 2, int(tasr.CHUNK_MAX_S * tasr.SAMPLE_RATE))

    def test_engine_resolve(self):
        self.assertEqual(tasr.resolve_engine("tencent-16k-zh"), "16k_zh")
        self.assertEqual(tasr.resolve_engine("tencent-16k-en"), "16k_en")
        with mock.patch.dict(os.environ, {"TENCENT_ASR_ENGINE": "16k_zh-PY"}):
            self.assertEqual(tasr.resolve_engine("custom-name"), "16k_zh-PY")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(tasr.resolve_engine("custom-name"), "16k_zh")


class GateTests(unittest.IsolatedAsyncioTestCase):
    async def test_disabled(self):
        with mock.patch.dict(os.environ, {"TENCENT_ASR_ENABLE": ""}, clear=True):
            r = await tasr.handle_v1_transcriptions(FakeRequest(), None)
            self.assertEqual(r.status, 503)
            self.assertEqual(json.loads(r.text)["error"]["code"], "tencent_asr_disabled")

    async def test_missing_keys(self):
        with mock.patch.dict(os.environ, {"TENCENT_ASR_ENABLE": "1"}, clear=True):
            r = await tasr.handle_v1_transcriptions(FakeRequest(), None)
            self.assertEqual(r.status, 503)
            self.assertEqual(json.loads(r.text)["error"]["code"], "tencent_asr_config_unset")

    async def test_success_and_empty_fail_closed(self):
        body = make_body()
        env = {"TENCENT_ASR_ENABLE": "1", "TENCENT_ASR_SECRET_ID": "id", "TENCENT_ASR_SECRET_KEY": "key"}
        req = FakeRequest(body, {
            "Content-Type": "multipart/form-data; boundary=BOUND",
            "Content-Length": str(len(body)),
        })
        pcm = b"\x00\x00" * (3 * tasr.SAMPLE_RATE)
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(tasr, "decode_pcm16k", return_value=pcm), \
             mock.patch.object(tasr, "sentence_recognition", return_value="今天下午三点开会"):
            r = await tasr.handle_v1_transcriptions(req, None)
            self.assertEqual(r.status, 200)
            self.assertEqual(json.loads(r.text), {"text": "今天下午三点开会"})
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(tasr, "decode_pcm16k", return_value=pcm), \
             mock.patch.object(tasr, "sentence_recognition", return_value=""):
            r = await tasr.handle_v1_transcriptions(req, None)
            self.assertEqual(r.status, 502)
            self.assertEqual(json.loads(r.text)["error"]["code"], "empty_result")

    async def test_upstream_error_mapping(self):
        class FakeResp:
            status = 200
            async def json(self, content_type=None):
                return {"Response": {"Error": {"Code": "LimitExceeded.RequestLimitExceeded"}}}
            async def __aenter__(self):
                return self
            async def __aexit__(self, *a):
                return False

        class FakeSession:
            def post(self, *a, **kw):
                return FakeResp()

        with self.assertRaises(tasr.AsrUpstreamError) as cm:
            await tasr.sentence_recognition(FakeSession(), b"wav", "16k_zh", "id", "key")
        self.assertEqual(cm.exception.status, 429)
        self.assertEqual(cm.exception.code, "LimitExceeded.RequestLimitExceeded")

    async def test_hotword_list_in_payload(self):
        seen = {}

        class FakeResp:
            status = 200
            async def json(self, content_type=None):
                return {"Response": {"Result": "用PNPM装一下typescript依赖"}}
            async def __aenter__(self):
                return self
            async def __aexit__(self, *a):
                return False

        class FakeSession:
            def post(self, url, data=None, headers=None, timeout=None):
                seen["payload"] = json.loads(data)
                return FakeResp()

        result = await tasr.sentence_recognition(
            FakeSession(), b"wav", "16k_zh-PY", "id", "key",
            hotwords="pnpm|11,TypeScript|8",
        )
        self.assertEqual(result, "用PNPM装一下typescript依赖")
        self.assertEqual(seen["payload"].get("HotwordList"), "pnpm|11,TypeScript|8")
        self.assertEqual(seen["payload"]["EngSerViceType"], "16k_zh-PY")


if __name__ == "__main__":
    unittest.main()
