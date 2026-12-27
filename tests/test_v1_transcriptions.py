"""CODEG 兼容 /v1/audio/transcriptions（LX06 注入）离线单测。"""
import asyncio
import importlib.util
import json
import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class FakeRequest:
    def __init__(self, body=b"", headers=None):
        self._body = body
        self.headers = headers or {}
        self.transport = None

    async def read(self):
        return self._body


class FakeRelay:
    def __init__(self, final_text="你好", is_final=True, emit=True, accounted=True, dropped=0):
        self.enabled = True
        self.active = False
        self.data_auth = None
        self._seq = 0
        self._text_log = []
        self._current_session = None
        self.closed_reason = None
        self.final_text = final_text
        self.is_final = is_final
        self.emit = emit
        self.accounted = accounted
        self.dropped = dropped

    def publish_text(self, text, is_final=False):
        self._seq += 1
        self._text_log.append((self._seq, text, is_final))

    def public_session(self):
        if not self._current_session:
            return None
        return {"id": self._current_session["epoch"],
                "accounted": self.accounted, "dropped_bytes": self.dropped}

    def close_session(self, reason):
        self.active = False
        self._current_session = None
        self.closed_reason = reason

    async def push_bytes(self, chunks, session=None):
        return {"up_bytes": 0}

    def emit_result(self):
        if self.emit:
            self.publish_text("你", False)
            self.publish_text(self.final_text, self.is_final)


class FakeEventManager:
    gate_until = 0.0
    opens = 0
    closes = 0

    @classmethod
    def reset(cls):
        cls.gate_until = 0.0
        cls.opens = 0
        cls.closes = 0

    @classmethod
    def open_injection_gate(cls, duration=None):
        cls.gate_until = 1e12
        cls.opens += 1
        return 30.0

    @classmethod
    def close_injection_gate(cls):
        cls.gate_until = 0.0
        cls.closes += 1

    @classmethod
    def injection_gate_active(cls):
        return cls.gate_until > 0

    @classmethod
    def injection_gate_remaining(cls):
        return 30.0 if cls.gate_until else 0.0


class FakeServer:
    def __init__(self, relay):
        self.inject_enabled = True
        self.inject_relay = relay
        self._last_inject_open_monotonic = 0.0
        self._scheduled = 0
        self._cancelled = 0

    def _schedule_inject_expiry(self, remaining):
        self._scheduled += 1

    def _cancel_inject_expiry(self):
        self._cancelled += 1


class FakeHook:
    def __init__(self, ready=True, error_code="hook_not_ready"):
        self.ready = ready
        self.error_code = error_code
        self.ensure_calls = 0
        self.release_calls = 0
        self.cmds = []

    def ensure_ready(self):
        self.ensure_calls += 1
        if not self.ready:
            from core.services.lx06_hook_manager import HookManagerError
            raise HookManagerError(self.error_code, "hook unavailable")
        return {"ok": True, "hooked": True, "isolated": True}

    def controller(self):
        hook = self

        class _Ctl:
            def remote(self, cmd, timeout=10, input_bytes=None):
                hook.cmds.append(cmd)
                return (0, "", "")
        return _Ctl()

    def release(self):
        self.release_calls += 1
        return None


def _load_module():
    stub_names = ["core.ref", "core.wakeup_session", "core.utils.logger"]
    saved = {n: sys.modules.get(n) for n in stub_names}
    for name in stub_names:
        sys.modules[name] = types.ModuleType(name)
    sys.modules["core.ref"].get_speaker = lambda: None
    sys.modules["core.wakeup_session"].EventManager = FakeEventManager

    class _Logger:
        def __getattr__(self, _n):
            return lambda *a, **k: None
    sys.modules["core.utils.logger"].logger = _Logger()

    spec = importlib.util.spec_from_file_location(
        "core.services.lx06_transcribe", ROOT / "core/services/lx06_transcribe.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["core.services.lx06_transcribe"] = mod
    spec.loader.exec_module(mod)
    return mod, saved


def multipart_body(audio=b"RIFFfake"):
    return (b"--BOUND\r\n"
            b'Content-Disposition: form-data; name="model"\r\n\r\n'
            b"lx06-xiaomi\r\n"
            b"--BOUND\r\n"
            b'Content-Disposition: form-data; name="file"; filename="a.wav"\r\n'
            b"Content-Type: audio/wav\r\n\r\n" + audio + b"\r\n"
            b"--BOUND--\r\n")


class TranscribeTest(unittest.TestCase):
    def setUp(self):
        self.mod, self.saved = _load_module()
        self.mod._consecutive_empty = 0
        FakeEventManager.reset()
        self.relay = FakeRelay()
        self.server = FakeServer(self.relay)
        self.hook = FakeHook()
        os.environ["INJECT_API_ENABLE"] = "1"
        os.environ["INJECT_API_TIMEOUT_S"] = "1.0"
        self.patches = [
            mock.patch.object(self.mod, "Lx06HookManager", return_value=self.hook),
            mock.patch.object(self.mod, "audio_to_raw8", return_value=(b"\x00" * 32, 256, -6.0)),
            mock.patch.object(self.mod, "LEAD_S", 0.0),
            mock.patch.object(self.mod, "open_injection_window",
                              side_effect=self._fake_open),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        os.environ.pop("INJECT_API_ENABLE", None)
        os.environ.pop("INJECT_API_TIMEOUT_S", None)
        for n, v in self.saved.items():
            if v is None:
                sys.modules.pop(n, None)
            else:
                sys.modules[n] = v
        sys.modules.pop("core.services.lx06_transcribe", None)

    def _fake_open(self, em, relay, speaker, duration):
        self.relay.active = True
        self.relay._current_session = {"epoch": 1, "queued_bytes": 0,
                                       "up_bytes": 0, "down_bytes": 0}
        FakeEventManager.open_injection_gate(duration)
        asyncio.get_running_loop().call_later(0.05, self.relay.emit_result)

        class _Res:
            ok = True
            code = None
            error = ""
            remaining = 30.0
        return _Res()

    def _request(self, body=None, headers=None):
        hdrs = {"Content-Type": "multipart/form-data; boundary=BOUND",
                "Content-Length": "100"}
        hdrs.update(headers or {})
        return FakeRequest(body if body is not None else multipart_body(), hdrs)

    def test_multipart_parse(self):
        parts = self.mod.parse_multipart("multipart/form-data; boundary=BOUND", multipart_body())
        self.assertEqual(parts["model"], b"lx06-xiaomi")
        self.assertEqual(parts["file"], b"RIFFfake")
        with self.assertRaises(ValueError):
            self.mod.parse_multipart("application/json", b"{}")

    def test_pcm16k_to_raw8_shape(self):
        out = self.mod.pcm16k_to_raw8(b"\x00\x40" * 16, gain=256)
        self.assertEqual(len(out), 16 * 3 * 32)
        self.assertEqual(out[8:12], out[0:4])

    def test_api_disabled_503(self):
        os.environ["INJECT_API_ENABLE"] = ""
        r = asyncio.run(self.mod.handle_v1_transcriptions(self._request(), self.server))
        self.assertEqual(r.status, 503)
        self.assertEqual(json.loads(r.text)["error"]["code"], "inject_api_disabled")

    def test_success_returns_text_and_cleans_up(self):
        r = asyncio.run(self.mod.handle_v1_transcriptions(self._request(), self.server))
        self.assertEqual(r.status, 200)
        self.assertEqual(json.loads(r.text), {"text": "你好"})
        self.assertFalse(self.relay.active)
        self.assertEqual(FakeEventManager.closes, 1)
        self.assertEqual(self.server._cancelled, 1)
        self.assertIn("touch /tmp/aivs_isolate.on", self.hook.cmds)
        self.assertIn("rm -f /tmp/aivs_isolate.on", self.hook.cmds)
        self.assertEqual(self.hook.release_calls, 1)

    def test_empty_final_is_200_empty_text_not_fake_success(self):
        self.relay.final_text = ""
        r = asyncio.run(self.mod.handle_v1_transcriptions(self._request(), self.server))
        self.assertEqual(r.status, 200)
        self.assertEqual(json.loads(r.text), {"text": ""})

    def test_no_final_is_504(self):
        self.relay.emit = False
        r = asyncio.run(self.mod.handle_v1_transcriptions(self._request(), self.server))
        self.assertEqual(r.status, 504)
        self.assertEqual(json.loads(r.text)["error"]["code"], "cloud_no_terminal")

    def test_hook_unavailable_is_503(self):
        self.hook.ready = False
        self.hook.error_code = "hook_preflight_failed"
        r = asyncio.run(self.mod.handle_v1_transcriptions(self._request(), self.server))
        self.assertEqual(r.status, 503)
        self.assertEqual(json.loads(r.text)["error"]["code"], "hook_preflight_failed")
        self.assertFalse(self.relay.active)

    def test_bad_upload_is_413(self):
        hdrs = {"Content-Type": "multipart/form-data; boundary=BOUND", "Content-Length": "99999999"}
        r = asyncio.run(self.mod.handle_v1_transcriptions(FakeRequest(b"x", hdrs), self.server))
        self.assertEqual(r.status, 413)

    def test_accounting_mismatch_is_502(self):
        self.relay.accounted = False
        r = asyncio.run(self.mod.handle_v1_transcriptions(self._request(), self.server))
        self.assertEqual(r.status, 502)
        self.assertEqual(json.loads(r.text)["error"]["code"], "supply_underflow")


if __name__ == "__main__":
    unittest.main()
