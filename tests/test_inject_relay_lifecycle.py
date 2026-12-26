"""InjectRelay 生命周期 / 会话隔离测试（lx06-voice-input-production ticket 01）。

覆盖 ticket 01 的中继侧验收面（不依赖音箱、纯内存 asyncio + 本地 TCP）：
  1. 关窗不再断开下游 hook 连接（连接跨窗保持，无 5s 重连空洞）
  2. 每窗新建独立队列：关窗清空残留，上一窗 PCM 不会串入下一窗
  3. 同窗字节账：up == down、dropped == 0，按会话口径可读
  4. 新连接替换旧连接时旧 handler 退出，不再竞争同一队列
  5. 单会话互斥（已开窗时再次 open 报错；关窗幂等）

用法：
    cd bridge && PYTHONPATH=. .venv-test/bin/python -m unittest tests.test_inject_relay_lifecycle -v
"""

import asyncio
import ipaddress
import importlib.util
import json
import socket
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.services.inject_control import InjectDataAuth  # noqa: E402


def _load_api_server_module():
    stub_names = [
        "open_xiaoai_server", "core.ref", "core.wakeup_session",
        "core.services.admin_api", "core.services.auth",
        "core.services.tts.doubao", "core.services.speaker",
        "core.utils.config", "core.utils.logger",
    ]
    saved = {n: sys.modules.get(n) for n in stub_names}
    for name in stub_names:
        sys.modules[name] = types.ModuleType(name)
    sys.modules["open_xiaoai_server"].__getattr__ = lambda n: (lambda *a, **k: None)
    ref = sys.modules["core.ref"]
    ref.get_speaker = lambda: None
    ref.get_xiaoai = lambda: None
    ref.get_kws = lambda: None

    class _EventManager:
        INJECTION_GATE_TTL = 60.0

        @classmethod
        def injection_gate_active(cls):
            return False

        @classmethod
        def open_injection_gate(cls, duration=None):
            return duration or cls.INJECTION_GATE_TTL

        @classmethod
        def close_injection_gate(cls):
            pass

        @classmethod
        def injection_gate_remaining(cls):
            return 0.0

    sys.modules["core.wakeup_session"].EventManager = _EventManager

    class _AdminAPI:
        async def auth_middleware(self, request, handler):
            return await handler(request)

        def register(self, app):
            pass

    sys.modules["core.services.admin_api"].AdminAPI = _AdminAPI

    class _Allow:
        allowed = True

    sys.modules["core.services.auth"].authorize = lambda *a, **k: _Allow()
    sys.modules["core.services.auth"].classify_route = lambda *a, **k: "read"
    sys.modules["core.services.auth"].configured_tokens = lambda *a, **k: types.SimpleNamespace(
        errors=(), entries=(), labels=()
    )
    sys.modules["core.services.tts.doubao"].DoubaoTTS = type("DoubaoTTS", (), {})
    sys.modules["core.services.speaker"].AnnounceRejected = type(
        "AnnounceRejected", (RuntimeError,), {}
    )

    class _ConfigManager:
        @staticmethod
        def instance():
            return _ConfigManager()

        def get_app_config(self, path, default=None):
            return default

    sys.modules["core.utils.config"].ConfigManager = _ConfigManager

    class _Logger:
        def __getattr__(self, _n):
            return lambda *a, **k: None

    sys.modules["core.utils.logger"].logger = _Logger()

    spec = importlib.util.spec_from_file_location(
        "api_server_lifecycle_under_test", ROOT / "core/services/api_server.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, saved


def _restore(saved):
    for name, original in saved.items():
        if original is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = original


def _reserve_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _FakeContent:
    def __init__(self, chunks):
        self.chunks = chunks

    async def iter_any(self):
        for c in self.chunks:
            yield c


class _UpstreamRequest:
    def __init__(self, chunks):
        self.content = _FakeContent(chunks)
        self.transport = None


class _EmptyRequest:
    query = {}
    headers = {}
    transport = None
    can_read_body = False

    def __init__(self, method="GET", path="/api/inject/relay"):
        self.method = method
        self.path = path


def _json(resp):
    return json.loads(resp.text)


class RelayLifecycleTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod, cls._saved = _load_api_server_module()
        cls.InjectRelay = cls.mod.InjectRelay

    @classmethod
    def tearDownClass(cls):
        _restore(cls._saved)

    async def _start(self):
        relay = self.InjectRelay(enabled=True)
        relay.data_auth = InjectDataAuth(
            mode="cidr", networks=(ipaddress.ip_network("127.0.0.1/32"),)
        )
        port = _reserve_port()
        task = asyncio.create_task(relay.downstream_server("127.0.0.1", port))
        deadline = asyncio.get_running_loop().time() + 2.0
        while True:
            try:
                # 探测连接用非白名单源（127.0.0.2）→ 被 CIDR 拒绝，不接管 downstream_writer
                r, w = await asyncio.open_connection(
                    "127.0.0.1", port, local_addr=("127.0.0.2", 0)
                )
                w.close()
                break
            except OSError:
                if asyncio.get_running_loop().time() >= deadline:
                    raise AssertionError("relay 未监听")
                await asyncio.sleep(0.01)
        return relay, task, port

    async def _connect(self, port):
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", port), timeout=2.0
        )
        return reader, writer

    async def _wait_writer(self, relay, timeout=2.0):
        deadline = asyncio.get_running_loop().time() + timeout
        while relay.downstream_writer is None:
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError("下游连接未接管")
            await asyncio.sleep(0.01)

    async def test_connection_persists_across_window_and_no_5s_gap(self):
        relay, task, port = await self._start()
        try:
            reader, writer = await self._connect(port)
            await self._wait_writer(relay)
            relay.open_session()
            payload_a = b"A" * 32 * 10
            resp = await relay.handle_upstream(_UpstreamRequest([payload_a]))
            self.assertEqual(resp.status, 200)
            got = await asyncio.wait_for(reader.readexactly(len(payload_a)), timeout=2.0)
            self.assertEqual(got, payload_a)

            # 关窗：下游连接保持（不是 EOF），下一窗可直接复用
            server_writer = relay.downstream_writer
            relay.close_session("window 1 done")
            self.assertTrue(relay.downstream_connected)
            self.assertIs(relay.downstream_writer, server_writer)
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(reader.read(1), timeout=0.1)

            relay.open_session()
            payload_b = b"B" * 32 * 10
            resp = await relay.handle_upstream(_UpstreamRequest([payload_b]))
            self.assertEqual(resp.status, 200)
            got_b = await asyncio.wait_for(reader.readexactly(len(payload_b)), timeout=1.0)
            self.assertEqual(got_b, payload_b)
            session = relay.public_session()
            self.assertTrue(session["accounted"])
            self.assertEqual(session["up_bytes"], len(payload_b))
            self.assertEqual(session["down_bytes"], len(payload_b))
            self.assertEqual(session["dropped_bytes"], 0)
            writer.close()
        finally:
            await relay.stop()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_close_clears_queue_isolated_to_next_session(self):
        relay, task, port = await self._start()
        try:
            relay.open_session()
            stale = b"S" * 32 * 5
            await relay.handle_upstream(_UpstreamRequest([stale]))
            self.assertEqual(relay.chunks.qsize(), 1)
            old_session = relay._current_session
            relay.close_session("close with residue")
            # 残留被清空并计入 discarded，不进入下一窗
            self.assertEqual(relay.chunks.qsize(), 1)  # 只剩结束哨兵
            self.assertEqual(old_session["discarded_bytes"], len(stale))
            self.assertEqual(old_session["queued_bytes"], 0)

            relay.open_session()
            reader, writer = await self._connect(port)
            await self._wait_writer(relay)
            fresh = b"N" * 32 * 4
            await relay.handle_upstream(_UpstreamRequest([fresh]))
            got = await asyncio.wait_for(reader.readexactly(len(fresh)), timeout=2.0)
            self.assertEqual(got, fresh, "上一窗残留 PCM 不得串入下一窗")
            writer.close()
        finally:
            await relay.stop()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_replacement_old_handler_exits_not_competing(self):
        relay, task, port = await self._start()
        try:
            relay.open_session()
            r1, w1 = await self._connect(port)
            await self._wait_writer(relay)
            first_writer = relay.downstream_writer
            r2, w2 = await self._connect(port)
            deadline = asyncio.get_running_loop().time() + 2.0
            while relay.downstream_writer is first_writer:
                if asyncio.get_running_loop().time() >= deadline:
                    raise AssertionError("新连接未替换旧连接")
                await asyncio.sleep(0.01)
            # 旧连接被关闭 / 旧 handler 取消，不再与新连接竞争队列
            eof = await asyncio.wait_for(r1.read(1), timeout=1.0)
            self.assertEqual(eof, b"")
            payload = b"Z" * 32 * 8
            await relay.handle_upstream(_UpstreamRequest([payload]))
            got = await asyncio.wait_for(r2.readexactly(len(payload)), timeout=2.0)
            self.assertEqual(got, payload)
            w1.close()
            w2.close()
        finally:
            await relay.stop()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_single_session_mutex_and_idempotent_close(self):
        relay = self.InjectRelay(enabled=True)
        relay.open_session()
        with self.assertRaises(RuntimeError):
            relay.open_session()
        relay.close_session("done")
        relay.close_session("done-again")
        self.assertFalse(relay.active)
        resp = await relay.handle_upstream(_UpstreamRequest([b"x" * 32]))
        self.assertEqual(resp.status, 409)

    async def test_empty_final_text_is_published(self):
        relay = self.InjectRelay(enabled=True)
        relay.open_session()
        relay.publish_text("")
        relay.publish_text("", is_final=True)
        entries = [(t, f) for _, t, f in relay._text_log]
        # 空非终态忽略（保持既有语义）；空终态必须落日志供 WS 回放
        self.assertEqual(entries, [("", True)])

    async def test_health_reports_session_accounting_and_downstream(self):
        relay = self.InjectRelay(enabled=True)
        relay.open_session()
        resp = await relay.handle_health(_EmptyRequest())
        self.assertEqual(resp.status, 200)
        body = _json(resp)
        self.assertTrue(body["enabled"])
        self.assertTrue(body["active"])
        self.assertIn("downstream_connected", body)
        self.assertIsNotNone(body["session"])
        self.assertIn("accounted", body["session"])
        self.assertEqual(body["session"]["dropped_bytes"], 0)
        self.assertNotIn("text", body)
        self.assertNotIn("text", body["session"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
