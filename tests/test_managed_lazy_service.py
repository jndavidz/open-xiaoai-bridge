"""托管面依赖延迟解析（B-05 失败关闭加固）。

回归：启动时 build_runtime 撞 DB 锁曾让整个托管面路由消失（404），而不是
失败关闭的 503。修复后路由无条件注册，service 延迟到请求时解析：

  1. provider 持续失败 ⇒ 已鉴权请求返回 503（而非 404/500）；
  2. 无凭据仍先 401，不被依赖状态绕过；
  3. provider 由失败转成功 ⇒ 下一次请求自愈，无需重启。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, Path(__file__).resolve().parent):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from core.music.auth import MusicAuth  # noqa: E402
from core.music.service import ManagedService  # noqa: E402
from core.music.store import ManagedStore  # noqa: E402
from core.services.managed_api import ManagedAPI  # noqa: E402

TOKENS = json.dumps({"tok-app": {"name": "songloft", "targets": ["lx06"]}})


class LazyServiceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = ManagedStore(Path(self._tmp.name) / "api.db")
        self.service = ManagedService(store=self.store)
        self.calls = 0

        def provider():
            self.calls += 1
            if self.fail:
                raise RuntimeError("database is locked")
            return self.service

        self.fail = True
        self.api = ManagedAPI(None, MusicAuth(TOKENS), service_provider=provider)
        app = web.Application()
        self.api.register(app)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        self.store.close()
        self._tmp.cleanup()

    async def _create(self, token="tok-app"):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return await self.client.post("/api/music/sessions",
                                      json={"target": "lx06"}, headers=headers)

    async def test_provider_failure_is_503_not_404(self) -> None:
        resp = await self._create()
        self.assertEqual(503, resp.status)
        self.assertEqual(1, self.calls)
        # 路由存在且是 fail-closed，不是 404。
        self.assertNotEqual(404, resp.status)

    async def test_missing_credential_still_401_before_service(self) -> None:
        resp = await self._create(token=None)
        self.assertEqual(401, resp.status)
        self.assertEqual(0, self.calls, "无凭据应在解析依赖前就被拒绝")

    async def test_recovers_when_provider_succeeds(self) -> None:
        resp = await self._create()
        self.assertEqual(503, resp.status)

        self.fail = False
        resp = await self._create()
        self.assertEqual(201, resp.status)
        self.assertEqual(2, self.calls, "失败不应缓存，下一次请求重试并最终自愈")

        # 自愈后复用已建 service，不再重复调用 provider。
        resp = await self._create()
        self.assertEqual(201, resp.status)
        self.assertEqual(2, self.calls)


if __name__ == "__main__":
    unittest.main()
