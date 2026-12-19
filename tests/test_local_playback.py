"""统一音乐库 B-02：本地命中曲目托管播放契约测试。

纯离线：stub Songloft prepare/数据面与设备下行，不连设备不联网。
覆盖：TrackRef 本地身份、managed prepare local body、CCH 票据 local body、
托管队列 local 入队、CCH local 出票不调在线 kwqq、本地准备失败可见回落在线搜索、
换代撤票身份。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from core.music import cch_cast, cch_np, local_library, song_bridge  # noqa: E402
from core.music import songloft_api  # noqa: E402
from core.music.model import ManagedError, TrackRef  # noqa: E402
from core.music.playback_session import PlaybackSession  # noqa: E402
from core.music.player import RPC, Decision  # noqa: E402
from core.music.runtime import ManagedRuntime, set_runtime  # noqa: E402
from core.music.service import ManagedService  # noqa: E402
from core.music.store import ManagedStore  # noqa: E402
from core.tools import song_request as sr  # noqa: E402


def _local_raw(song_id=42, title="风吹麦浪", artist="李健", *, tier="mp3",
               state="organized"):
    return {
        "song_id": song_id,
        "kind": "local",
        "tier": tier,
        "state": state,
        "title": title,
        "artist": artist,
        "album": "依然",
        "duration": 180.0,
        "file_path": f"/volume1/music/{tier}/李健/{title}.mp3",
        "format": "mp3",
        "bit_rate": 320,
        "ref": {"kind": "local", "source": "local", "id": str(song_id),
                "song_id": song_id},
    }


def _local_item(song_id=42, title="风吹麦浪", artist="李健", tier="mp3",
                state="organized"):
    return {
        "name": title, "title": title, "artist": artist, "singer": artist,
        "album": "依然", "cover": "", "duration_s": 180.0,
        "source": "local", "id": str(song_id), "kind": "local",
        "local": True, "song_id": str(song_id), "tier": tier, "state": state,
        "organized": state != "unorganized",
        "unorganized": state == "unorganized",
        "extra": {"kind": "local", "song_id": str(song_id)},
    }


class TrackRefLocalTest(unittest.TestCase):
    def test_local_track_ref_shape_and_canonical(self):
        ref = TrackRef.make("local", "42", {"kind": "local", "song_id": "42"})
        self.assertTrue(ref.is_local)
        self.assertEqual("local", ref.kind)
        self.assertEqual("42", ref.local_song_id)
        canon = ref.canonical()
        self.assertIn('"kind":"local"', canon)
        self.assertIn('"song_id":42', canon)
        # 远程 canonical 形状保持不变
        remote = TrackRef.make("kuwo", "228908", {})
        self.assertEqual('{"extra":{},"id":"228908","source":"kuwo"}',
                         remote.canonical())

    def test_local_song_id_required(self):
        with self.assertRaises(ManagedError):
            TrackRef.make_local("")


class _FakeBackendState:
    def __init__(self, value="paused"):
        self.value = value

    async def state(self):
        return self.value


class _FakePlayer:
    profile = RPC

    def __init__(self):
        self.started = []
        self.backend = _FakeBackendState()

    async def play(self, uri):
        self.started.append(uri)
        return True

    async def start(self, session_id):
        self.started.append(session_id)
        return True

    def skip_failed(self, session_id, reason):
        return False

    async def stop(self):
        self.backend.value = "idle"
        return True

    async def stop_backend(self):
        self.backend.value = "idle"

    async def tick(self, session_id):
        return Decision.WAIT


class LocalManagedQueueTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._cfg_patch = mock.patch.object(
            sr, "_cfg", lambda key, default=None: default)
        self._cfg_patch.start()
        self._tmp = tempfile.TemporaryDirectory()
        self.store = ManagedStore(Path(self._tmp.name) / "local.db")
        self.service = ManagedService(store=self.store)
        self.player = _FakePlayer()
        self.runtime = ManagedRuntime(self.player, service=self.service,
                                      interval_s=0.05)
        set_runtime(self.runtime)

    async def asyncTearDown(self):
        await self.runtime.stop()

    def tearDown(self):
        set_runtime(None)
        self._cfg_patch.stop()
        self.store.close()
        self._tmp.cleanup()

    async def test_play_items_enqueues_local_trackref_with_duration(self):
        result = await song_bridge.play_items([_local_item(42)], album=False)
        self.assertNotEqual(song_bridge.PLAY_ITEMS_ALL_FAILED, result)
        sid = self.runtime.session_id
        state = self.store.get(sid)
        self.assertEqual(1, len(state.entries))
        ref = state.entries[0].ref
        self.assertTrue(ref.is_local)
        self.assertEqual("42", ref.local_song_id)
        self.assertEqual(180.0, state.entries[0].duration_s)

    async def test_local_queue_next_stop_semantics_match_online(self):
        with mock.patch.object(self.runtime, "start", mock.AsyncMock()):
            await song_bridge.play_items([_local_item(42), _local_item(43, "贝加尔湖畔")],
                                         album=False)
        sid = self.runtime.session_id
        await song_bridge.command("next")
        self.assertEqual(1, self.store.get(sid).current_index)
        joined = await song_bridge.command("stop")
        self.assertIn("stop", joined)
        self.assertIsNone(self.runtime.session_id)
        self.assertEqual("stopped", self.store.get(sid).intent.value)
        self.assertFalse(self.runtime.running)

    async def test_default_resolver_routes_local_to_songloft_not_online(self):
        entry = type("Entry", (), {})()
        entry.entry_id = "e1"
        entry.ref = TrackRef.make_local(42)
        called = {}

        async def fake_songloft(e):
            called["songloft"] = e
            return "http://songloft/media?media_ticket=t", 180.0

        with mock.patch.object(song_bridge, "_songloft_resolver", fake_songloft), \
                mock.patch.object(sr, "_pick_url",
                                  mock.AsyncMock(side_effect=AssertionError(
                                      "local ref must not resolve online"))):
            url, duration = await song_bridge._default_resolver(entry)
        self.assertEqual("http://songloft/media?media_ticket=t", url)
        self.assertEqual(180.0, duration)
        self.assertIs(entry, called["songloft"])


class LocalPrepareBodyTest(unittest.IsolatedAsyncioTestCase):
    async def test_songloft_resolver_local_prepare_sends_kind_and_song_id(self):
        bodies = []
        polls = []

        async def login(req):
            return web.json_response({"access_token": "jwt"})

        async def prepare(req):
            bodies.append(await req.json())
            return web.json_response({}, status=202)

        async def poll(req):
            polls.append(req.query)
            return web.json_response({"state": "ready",
                                      "media_url": "/media?media_ticket=local-t",
                                      "duration_s": 180.0,
                                      "validation_status": "verified"})

        async def fake_token(_base, _http):
            return "jwt"

        app = web.Application()
        app.router.add_post("/api/v1/auth/login", login)
        app.router.add_post("/api/v1/managed/prepare", prepare)
        app.router.add_get("/api/v1/managed/prepare", poll)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            base = str(client.make_url("")).rstrip("/")
            song_bridge._songloft_token_cache.clear()
            orig_cfg = song_bridge._songloft_cfg
            orig_token = song_bridge._songloft_token
            song_bridge._songloft_cfg = lambda k, d=None: (
                base if k == "songloft_base" else d)
            song_bridge._songloft_token = fake_token
            try:
                from core.music.player import QueueEntry

                entry = QueueEntry(entry_id="e-local",
                                    ref=TrackRef.make_local(42), duration_s=180.0)
                with mock.patch("asyncio.sleep", mock.AsyncMock()):
                    url, duration = await song_bridge._songloft_resolver(entry)
            finally:
                song_bridge._songloft_cfg = orig_cfg
                song_bridge._songloft_token = orig_token
                song_bridge._songloft_token_cache.clear()
            self.assertEqual(base + "/media?media_ticket=local-t", url)
            self.assertEqual(180.0, duration)
            body = bodies[0]
            self.assertEqual("local", body["kind"])
            self.assertEqual(42, body["song_id"])
            self.assertEqual("local", body["ref"]["kind"])
            self.assertEqual("local", body["ref"]["source"])
            self.assertEqual(42, body["ref"]["song_id"])
            self.assertEqual("42", body["ref"]["id"])
            self.assertEqual("e-local", body["entry"])
            self.assertEqual("e-local", polls[0]["entry"])
        finally:
            await client.close()

    async def test_cch_resolve_ticket_url_local_body(self):
        bodies = []

        async def login(req):
            return web.json_response({"access_token": "jwt"})

        async def prepare(req):
            bodies.append(await req.json())
            return web.json_response({}, status=202)

        async def poll(req):
            return web.json_response({"state": "ready",
                                      "media_url": "/media?media_ticket=cch-local",
                                      "validation_status": "verified",
                                      "duration_s": 180.0})

        app = web.Application()
        app.router.add_post("/api/v1/auth/login", login)
        app.router.add_post("/api/v1/managed/prepare", prepare)
        app.router.add_get("/api/v1/managed/prepare", poll)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            base = str(client.make_url("")).rstrip("/")
            song_bridge._songloft_token_cache.clear()
            orig_cfg = song_bridge._songloft_cfg
            orig_token = song_bridge._songloft_token

            async def fake_token(_base, _http):
                return "jwt"

            song_bridge._songloft_cfg = lambda k, d=None: (
                base if k == "songloft_base" else d)
            song_bridge._songloft_token = fake_token
            try:
                url = await cch_cast.resolve_ticket_url(
                    local_library.local_track_ref({"song_id": 42}),
                    session="cch", epoch=3, entry="local:42")
            finally:
                song_bridge._songloft_cfg = orig_cfg
                song_bridge._songloft_token = orig_token
                song_bridge._songloft_token_cache.clear()
            self.assertEqual(base + "/media?media_ticket=cch-local", url)
            body = bodies[0]
            self.assertEqual("local", body["kind"])
            self.assertEqual(42, body["song_id"])
            self.assertEqual("local", body["ref"]["kind"])
            self.assertEqual(42, body["ref"]["song_id"])
            self.assertEqual("local:42", body["entry"])
        finally:
            await client.close()


class ManagedFallbackTest(unittest.IsolatedAsyncioTestCase):
    async def test_local_hit_no_online_search(self):
        local_raw = [_local_raw(42)]
        play = mock.AsyncMock(return_value="托管队列已接管（1 首）")
        local_search = mock.AsyncMock(return_value=local_raw)
        online_search = mock.AsyncMock(side_effect=AssertionError("no online"))
        with mock.patch.object(songloft_api, "local_search", local_search), \
                mock.patch.object(songloft_api, "search", online_search), \
                mock.patch.object(song_bridge, "play_items", play), \
                mock.patch("core.tools.registry.suppress_reply"):
            result = await sr._run_managed("play", {"song": "风吹麦浪", "artist": "李健"})
        self.assertIn("托管队列", result)
        items = play.await_args.args[0]
        self.assertEqual("local", items[0]["source"])
        self.assertEqual(42, items[0]["song_id"])
        local_search.assert_awaited_once()
        online_search.assert_not_awaited()

    async def test_local_prepare_failure_falls_back_online_visibly(self):
        local_raw = [_local_raw(42)]
        online = [{"id": "K9", "name": "风吹麦浪", "artist": "李健", "source": "kugou",
                   "duration_s": 180.0}]
        play = mock.AsyncMock(side_effect=[song_bridge.PLAY_ITEMS_ALL_FAILED,
                                           "托管队列已接管（1 首）"])
        with mock.patch.object(songloft_api, "local_search",
                               mock.AsyncMock(return_value=local_raw)), \
                mock.patch.object(songloft_api, "search",
                                  mock.AsyncMock(return_value=online)), \
                mock.patch.object(song_bridge, "play_items", play), \
                mock.patch("core.tools.registry.suppress_reply"):
            with self.assertLogs("xiaozhi", level="WARNING") as logs:
                result = await sr._run_managed(
                    "play", {"song": "风吹麦浪", "artist": "李健"})
        self.assertIn("托管队列", result)
        self.assertEqual(2, play.await_count)
        first_items = play.await_args_list[0].args[0]
        second_items = play.await_args_list[1].args[0]
        self.assertEqual("local", first_items[0]["source"])
        self.assertEqual("kugou", second_items[0]["source"])
        self.assertTrue(any("fallback online" in line for line in logs.output))


class CchLocalHitTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._state_backup = dict(sr._cch_state)
        from core.music import playback_session

        _s = playback_session.for_renderer("cch")
        _s.phase = playback_session.PlaybackPhase.IDLE
        _s._recent_freeze.clear()

    def tearDown(self):
        sr._cch_state.clear()
        sr._cch_state.update(self._state_backup)

    def _setup(self, stack, *, local_raw, online_items, resolve, calls):
        from core.music import playback_observation

        async def fake_speak(text):
            calls["speak"].append(text)
            return True, ""

        stack.enter_context(mock.patch.object(songloft_api, "local_search",
                                              mock.AsyncMock(return_value=local_raw)))
        stack.enter_context(mock.patch.object(songloft_api, "browse_search",
                                              mock.AsyncMock(return_value=online_items)))
        stack.enter_context(mock.patch.object(songloft_api, "artist_works",
                                              mock.AsyncMock(return_value=[])))
        stack.enter_context(mock.patch.object(sr, "_managed_collect",
                                              mock.AsyncMock(return_value=online_items)))
        stack.enter_context(mock.patch.object(sr, "_ensure_host_key", mock.AsyncMock()))
        stack.enter_context(mock.patch.object(sr, "_pick_url",
                                              mock.AsyncMock(
                                                  side_effect=AssertionError("no online pick"))))
        stack.enter_context(mock.patch.object(sr, "_sources", lambda req: ["kugou"]))
        stack.enter_context(mock.patch.object(sr, "_cfg",
                                              lambda key, default=None: default))
        stack.enter_context(mock.patch.object(sr, "_tts_wait_seconds", lambda text: 0))
        stack.enter_context(mock.patch.object(cch_cast, "np_enabled", lambda: True))
        stack.enter_context(mock.patch.object(cch_cast, "m5_enabled", lambda: False))
        stack.enter_context(mock.patch.object(cch_cast, "kwqq_meta",
                                              mock.AsyncMock(
                                                  side_effect=AssertionError(
                                                      "local must not call online meta"))))
        stack.enter_context(mock.patch.object(cch_cast, "resolve_ticket_url",
                                              side_effect=resolve))
        stack.enter_context(mock.patch.object(cch_cast, "build_render_data",
                                              mock.MagicMock(return_value={"audioUrl": "x"})))
        stack.enter_context(mock.patch.object(cch_cast, "cast_native",
                                              mock.AsyncMock(return_value=(True, "OK"))))
        stack.enter_context(mock.patch.object(cch_cast, "wait_np_play",
                                              mock.AsyncMock(return_value=True)))
        stack.enter_context(mock.patch.object(cch_cast, "host_cmd",
                                              mock.AsyncMock(return_value=(True, "OK"))))
        stack.enter_context(mock.patch.object(cch_cast, "host_cmd_nowait",
                                              mock.AsyncMock()))
        stack.enter_context(mock.patch.object(cch_cast, "musicctl",
                                              mock.AsyncMock()))
        stack.enter_context(mock.patch.object(cch_cast, "push_queue",
                                              mock.AsyncMock()))
        stack.enter_context(mock.patch.object(cch_cast, "speak", side_effect=fake_speak))
        stack.enter_context(mock.patch.object(cch_cast, "prepare_background",
                                              mock.AsyncMock(return_value="")))
        stack.enter_context(mock.patch.object(cch_cast, "silence_for_new_intent",
                                              mock.AsyncMock(return_value=True)))
        stack.enter_context(mock.patch.object(cch_cast, "write_lyric",
                                              mock.AsyncMock(return_value=True)))
        stack.enter_context(mock.patch("core.music.cch_click.note_recent_play",
                                       mock.MagicMock()))
        stack.enter_context(mock.patch("core.music.cch_history.note", mock.MagicMock()))
        stack.enter_context(mock.patch("core.tools.registry.suppress_reply",
                                       mock.MagicMock()))
        stack.enter_context(mock.patch.object(playback_observation, "observe_play",
                                              mock.AsyncMock(return_value=True)))
        from core.music.playback_session import PlaybackSession as _PS

        stack.enter_context(mock.patch.object(_PS, "_present", mock.AsyncMock()))

    async def test_local_hit_prepares_local_ticket_without_online_meta(self):
        calls = {"resolve": [], "speak": []}

        async def fake_resolve(ref, *, session, epoch, entry):
            calls["resolve"].append((ref, session, epoch, entry))
            return "http://songloft/media?media_ticket=local"

        with ExitStack() as stack:
            self._setup(stack, local_raw=[_local_raw(42)], online_items=[],
                        resolve=fake_resolve, calls=calls)
            sr.set_playback_target("cch")
            try:
                out = await sr._run_cch(
                    "play", {"song": "风吹麦浪", "artist": "李健"})
            finally:
                sr.reset_playback_target()
        self.assertIn("已在 CCH 上为你播放", out)
        self.assertEqual(1, len(calls["resolve"]))
        ref, _sess, _epoch, entry = calls["resolve"][0]
        self.assertEqual("local", ref["kind"])
        self.assertEqual(42, ref["song_id"])
        self.assertEqual("local:42", entry)
        self.assertEqual(["local:42"],
                         [PlaybackSession.entry_for(item)
                          for item in sr._cch_state.get("items") or []])

    async def test_local_prepare_failure_falls_back_online_visibly(self):
        calls = {"resolve": [], "speak": []}
        online = [{"id": "K9", "name": "风吹麦浪", "artist": "李健",
                   "source": "kugou", "duration_s": 180.0}]

        async def fake_resolve(ref, *, session, epoch, entry):
            calls["resolve"].append((ref, session, epoch, entry))
            if local_library.is_local_ref(ref):
                raise ManagedError("local file missing")
            return "http://songloft/media?media_ticket=online"

        with ExitStack() as stack:
            self._setup(stack, local_raw=[_local_raw(42)], online_items=online,
                        resolve=fake_resolve, calls=calls)
            # 在线分支需要 meta（本地分支不应调用 kwqq_meta）
            stack.enter_context(mock.patch.object(
                cch_cast, "kwqq_meta",
                mock.AsyncMock(return_value={"name": "风吹麦浪",
                                             "singer": "李健"})))
            sr.set_playback_target("cch")
            try:
                with self.assertLogs("xiaozhi", level="WARNING") as logs:
                    out = await sr._run_cch(
                        "play", {"song": "风吹麦浪", "artist": "李健"})
            finally:
                sr.reset_playback_target()
        self.assertIn("已在 CCH 上为你播放", out)
        self.assertEqual(2, len(calls["resolve"]))
        self.assertTrue(local_library.is_local_ref(calls["resolve"][0][0]))
        self.assertEqual("kugou", calls["resolve"][1][0]["source"])
        self.assertTrue(any("fallback online" in line for line in logs.output))
        self.assertEqual("kugou",
                         (sr._cch_state.get("items") or [{}])[0].get("source"))

    async def test_local_prepare_failure_in_prepare_cast_falls_back_online(self):
        item = _local_item(42)
        online = {"id": "K9", "source": "kugou", "name": "风吹麦浪",
                  "artist": "李健", "album": "依然", "duration_s": 180.0,
                  "extra": {}}
        calls = []

        async def fake_resolve(ref, *, session, epoch, entry):
            calls.append((dict(ref), entry))
            if local_library.is_local_ref(ref):
                raise ManagedError("local file missing")
            return "http://songloft/media?media_ticket=online"

        with mock.patch.object(songloft_api, "local_search",
                               mock.AsyncMock(return_value=[_local_raw(42)])), \
                mock.patch.object(cch_cast, "resolve_ticket_url", side_effect=fake_resolve), \
                mock.patch.object(sr, "_collect_for_play",
                                  mock.AsyncMock(return_value=[online])), \
                mock.patch.object(cch_cast, "kwqq_meta",
                                  mock.AsyncMock(return_value={"name": "风吹麦浪",
                                                               "singer": "李健"})), \
                mock.patch.object(cch_cast, "prepare_background",
                                  mock.AsyncMock(return_value="")), \
                mock.patch.object(cch_cast, "build_render_data",
                                  mock.MagicMock(return_value={"audioUrl": "online"})):
            with self.assertLogs("xiaozhi", level="WARNING") as logs:
                url, rd = await cch_np._prepare_cast(0, item)
        self.assertEqual("http://songloft/media?media_ticket=online", url)
        self.assertEqual({"audioUrl": "online"}, rd)
        self.assertEqual("kugou", item["source"], "队列项应更新为在线回落曲")
        self.assertTrue(any("fallback online search" in line for line in logs.output))
        self.assertEqual(2, len(calls))

    async def test_local_revoke_uses_local_entry_identity(self):
        item = _local_item(42)
        revoke = mock.AsyncMock(return_value=True)
        with mock.patch.object(cch_cast, "revoke", revoke):
            ok = await cch_np._revoke_entry(0, item)
        self.assertTrue(ok)
        args = revoke.await_args.args
        self.assertEqual("local:42", args[2])

    async def test_cch_np_prepare_cast_local_uses_local_ref_and_meta(self):
        calls = {}

        async def fake_resolve(ref, *, session, epoch, entry):
            calls["ref"] = ref
            calls["entry"] = entry
            return "http://songloft/media?media_ticket=local"

        with mock.patch.object(cch_cast, "resolve_ticket_url", side_effect=fake_resolve), \
                mock.patch.object(cch_cast, "kwqq_meta",
                                  mock.AsyncMock(side_effect=AssertionError(
                                      "local must not call kwqq_meta"))), \
                mock.patch.object(cch_cast, "prepare_background",
                                  mock.AsyncMock(return_value="")), \
                mock.patch.object(cch_cast, "build_render_data",
                                  mock.MagicMock(return_value={"audioUrl": "ticket"})):
            url, rd = await cch_np._prepare_cast(0, _local_item(42))
        self.assertEqual("http://songloft/media?media_ticket=local", url)
        self.assertEqual("local", calls["ref"]["kind"])
        self.assertEqual(42, calls["ref"]["song_id"])
        self.assertEqual("local:42", calls["entry"])
        self.assertEqual({"audioUrl": "ticket"}, rd)


if __name__ == "__main__":
    unittest.main()
