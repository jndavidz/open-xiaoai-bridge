"""统一音乐库 B-01：本地优先检索与回落策略契约测试。

纯离线：stub Songloft client（`songloft_api.local_search`）与既有搜索函数。
覆盖：仅歌手意图、歌手+歌名精确匹配、规范化、tier 过滤/区分、命中不混在线、
未命中/检索失败回落在线。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.music import local_library  # noqa: E402
from core.music import songloft_api  # noqa: E402
from core.tools import song_request  # noqa: E402


def _raw(song_id, title, artist, *, tier="mp3", state="organized", album="专辑",
         duration=180.0):
    return {
        "song_id": song_id,
        "kind": "local",
        "tier": tier,
        "state": state,
        "title": title,
        "artist": artist,
        "album": album,
        "duration": duration,
        "file_path": f"/volume1/music/{tier}/{song_id}.mp3",
        "format": "mp3",
        "bit_rate": 320,
        "ref": {"kind": "local", "source": "local", "id": str(song_id),
                "song_id": song_id},
    }


class LocalIntentMatchTest(unittest.IsolatedAsyncioTestCase):
    async def test_artist_only_exact_match_excludes_lossless_and_other_artists(self):
        raw = [
            _raw(1, "风吹麦浪", "李健"),
            _raw(2, "贝加尔湖畔", "李健", tier="staging", state="unorganized"),
            _raw(3, "传奇", "王菲"),                       # 其他歌手 → 排除
            _raw(4, "故乡", "李健", tier="lossless"),      # lossless 不参与本地优先
        ]
        client = mock.AsyncMock(return_value=raw)
        items = await local_library.search_local("", "李健", client=client,
                                                 http=object())
        self.assertEqual(["风吹麦浪", "贝加尔湖畔"], [i["name"] for i in items])
        self.assertTrue(all(local_library.is_local_item(i) for i in items))
        # 区分正式库与未整理 staging 曲目，供后续播放/展示使用
        self.assertEqual(("mp3", "organized"), (items[0]["tier"], items[0]["state"]))
        self.assertEqual(("staging", "unorganized"),
                         (items[1]["tier"], items[1]["state"]))
        self.assertTrue(items[1]["unorganized"])
        self.assertEqual({"kind": "local", "source": "local", "id": "1",
                          "song_id": 1}, local_library.local_track_ref(items[0]))
        # 881 客户端收到的是精确意图参数
        client.assert_awaited_once()
        self.assertEqual("李健", client.await_args.kwargs["artist"])
        self.assertEqual("", client.await_args.kwargs["title"])

    async def test_artist_plus_song_requires_both_exact(self):
        raw = [
            _raw(1, "风吹麦浪", "李健"),
            _raw(2, "风吹麦浪", "翻唱歌手"),      # 同名不同歌手 → 不算命中
            _raw(3, "贝加尔湖畔", "李健"),        # 同歌手不同歌 → 不算命中
        ]
        client = mock.AsyncMock(return_value=raw)
        items = await local_library.search_local("风吹麦浪", "李健", client=client,
                                                 http=object())
        self.assertEqual(["风吹麦浪"], [i["name"] for i in items])
        self.assertEqual(1, items[0]["song_id"])
        self.assertEqual("风吹麦浪", client.await_args.kwargs["title"])

    async def test_normalization_fullwidth_case_and_whitespace(self):
        raw = [_raw(1, "ＭＹ  Song", "  Adele   Smith ")]
        client = mock.AsyncMock(return_value=raw)
        items = await local_library.search_local("my song", "adele smith",
                                                 client=client, http=object())
        self.assertEqual(1, len(items))
        self.assertEqual("my song", local_library.normalize_text("ＭＹ  Song"))
        self.assertEqual("adele smith",
                         local_library.normalize_text("  Adele   Smith "))

    async def test_song_equals_artist_falls_back_to_artist_only_intent(self):
        raw = [_raw(1, "风吹麦浪", "李健"), _raw(2, "贝加尔湖畔", "李健")]
        client = mock.AsyncMock(return_value=raw)
        items = await local_library.search_local("李健", "李健", client=client,
                                                 http=object())
        self.assertEqual(["风吹麦浪", "贝加尔湖畔"], [i["name"] for i in items])
        self.assertEqual("李健", client.await_args.kwargs["artist"])
        self.assertEqual("", client.await_args.kwargs["title"])

    async def test_song_plus_artist_query_params_include_both(self):
        client = mock.AsyncMock(return_value=[])
        await local_library.search_local("风吹麦浪", "李健", client=client,
                                         http=object())
        kwargs = client.await_args.kwargs
        self.assertEqual("李健", kwargs["artist"])
        self.assertEqual("风吹麦浪", kwargs["title"])

    def test_normalize_text_nfkc_and_spaces(self):
        self.assertEqual("abc def", local_library.normalize_text("  ＡＢＣ   Ｄｅｆ "))
        self.assertEqual("风吹麦浪", local_library.normalize_text(" 风吹麦浪 "))


class CollectSeamLocalFirstTest(unittest.IsolatedAsyncioTestCase):
    """既有候选收集 seam：本地命中不混在线，未命中/异常回落在线。"""

    async def test_collect_for_play_local_hit_skips_online_browse(self):
        raw = [_raw(1, "风吹麦浪", "李健"), _raw(2, "贝加尔湖畔", "李健")]
        with mock.patch.object(songloft_api, "local_search",
                               mock.AsyncMock(return_value=raw)), \
                mock.patch.object(songloft_api, "browse_search",
                                  mock.AsyncMock(side_effect=AssertionError(
                                      "online search must not run on local hit"))), \
                mock.patch.object(song_request, "_managed_collect",
                                  mock.AsyncMock(side_effect=AssertionError(
                                      "online fallback must not run on local hit"))):
            items = await song_request._collect_for_play("风吹麦浪", "李健", {})
        self.assertEqual(1, len(items))
        self.assertEqual("local", items[0]["source"])
        self.assertEqual(1, items[0]["song_id"])

    async def test_collect_for_play_artist_only_local_hit_returns_all_local(self):
        raw = [_raw(1, "风吹麦浪", "李健"),
               _raw(2, "贝加尔湖畔", "李健", tier="staging", state="unorganized")]
        with mock.patch.object(songloft_api, "local_search",
                               mock.AsyncMock(return_value=raw)), \
                mock.patch.object(songloft_api, "browse_search",
                                  mock.AsyncMock(side_effect=AssertionError("no online"))):
            items = await song_request._collect_for_play("", "李健", {})
        self.assertEqual(2, len(items))
        self.assertTrue(all(i["source"] == "local" for i in items))

    async def test_collect_for_play_local_miss_falls_back_online(self):
        online = [{"id": "O1", "name": "风吹麦浪", "artist": "李健",
                   "source": "kugou"}]
        with mock.patch.object(songloft_api, "local_search",
                               mock.AsyncMock(return_value=[
                                   _raw(1, "贝加尔湖畔", "李健")])), \
                mock.patch.object(songloft_api, "browse_search",
                                  mock.AsyncMock(return_value=online)):
            items = await song_request._collect_for_play("风吹麦浪", "李健", {})
        self.assertEqual(["O1"], [i["id"] for i in items])
        self.assertEqual("kugou", items[0]["source"])

    async def test_collect_for_play_local_search_error_falls_back_online(self):
        online = [{"id": "O1", "name": "风吹麦浪", "artist": "李健",
                   "source": "kugou"}]
        with mock.patch.object(songloft_api, "local_search",
                               mock.AsyncMock(side_effect=RuntimeError("down"))), \
                mock.patch.object(songloft_api, "browse_search",
                                  mock.AsyncMock(return_value=online)):
            items = await song_request._collect_for_play("风吹麦浪", "李健", {})
        self.assertEqual(["O1"], [i["id"] for i in items])

    async def test_managed_collect_local_hit_skips_songloft_online_search(self):
        raw = [_raw(7, "风吹麦浪", "李健")]
        with mock.patch.object(songloft_api, "local_search",
                               mock.AsyncMock(return_value=raw)), \
                mock.patch.object(songloft_api, "search",
                                  mock.AsyncMock(side_effect=AssertionError(
                                      "online search must not run on local hit"))):
            items = await song_request._managed_collect("风吹麦浪", None, artist="李健")
        self.assertEqual(["local"], [i["source"] for i in items])
        self.assertEqual(7, items[0]["song_id"])

    async def test_managed_collect_local_miss_falls_back_songloft_search(self):
        online = [{"id": "K1", "name": "风吹麦浪", "artist": "李健",
                   "source": "kugou"}]
        search = mock.AsyncMock(return_value=online)
        with mock.patch.object(songloft_api, "local_search",
                               mock.AsyncMock(return_value=[])), \
                mock.patch.object(songloft_api, "search", search):
            items = await song_request._managed_collect("风吹麦浪", None, artist="李健")
        self.assertEqual(["K1"], [i["id"] for i in items])
        search.assert_awaited_once()

    async def test_managed_collect_artist_only_local_hit(self):
        raw = [_raw(8, "贝加尔湖畔", "李健")]
        with mock.patch.object(songloft_api, "local_search",
                               mock.AsyncMock(return_value=raw)), \
                mock.patch.object(songloft_api, "search",
                                  mock.AsyncMock(side_effect=AssertionError("no online"))):
            items = await song_request._managed_collect("", None, artist="李健")
        self.assertEqual(["贝加尔湖畔"], [i["name"] for i in items])
        self.assertEqual("local", items[0]["source"])


class LocalApiContractTest(unittest.IsolatedAsyncioTestCase):
    async def test_songloft_local_search_passes_params_and_returns_items(self):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer

        seen = {}

        async def handler(req):
            seen["params"] = dict(req.query)
            seen["auth"] = req.headers.get("Authorization", "")
            return web.json_response({"items": [_raw(5, "风吹麦浪", "李健")],
                                      "total": 1})

        app = web.Application()
        app.router.add_get("/api/v1/library/local-search", handler)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            base = str(client.make_url("")).rstrip("/")
            from core.music import song_bridge

            orig_cfg = song_bridge._songloft_cfg
            orig_token = song_bridge._songloft_token

            async def fake_token(_base, _http):
                return "jwt"

            song_bridge._songloft_cfg = lambda k, d=None: base if k == "songloft_base" else d
            song_bridge._songloft_token = fake_token
            try:
                import aiohttp

                async with aiohttp.ClientSession() as http:
                    items = await songloft_api.local_search(
                        artist="李健", title="风吹麦浪", limit=20, http=http)
            finally:
                song_bridge._songloft_cfg = orig_cfg
                song_bridge._songloft_token = orig_token
            self.assertEqual(1, len(items))
            self.assertEqual(5, items[0]["song_id"])
            self.assertEqual("李健", seen["params"]["artist"])
            self.assertEqual("风吹麦浪", seen["params"]["title"])
            self.assertEqual("20", seen["params"]["limit"])
            self.assertEqual("Bearer jwt", seen["auth"])
        finally:
            await client.close()


if __name__ == "__main__":
    unittest.main()
