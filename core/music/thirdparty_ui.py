"""B站 / 小红书语音搜索编排（2026-12-17）。

路径（每个环节都已在真机单独验证，见 deploy/cch-tts/README 与本仓 docs）：
  1. POST 到 App 自带的远程输入端点（B站 9529 /input/send，小红书 9527 /），中文直接搜索；
  2. 经 cch-tts :9102 /launch 把 App 切前台；
  3. /tap 点「视频」tab 与首条结果卡片（坐标为 config 中真机标定值）；
  4. /shell_read(focus) + /ui_find 判定是否进入播放页。

不碰原厂语音栈、不改 APK、不假设这两个 App 有 MediaSession（实测没有）。

播放中控制（暂停/继续/下一个）暂不启用：待真机确认 KEYCODE 85/126/127 或播放器
UI 控件可靠后再把 APP_CONFIG['thirdparty_search']['controls_enabled'] 置 true。
"""

import asyncio
import urllib.parse

import aiohttp

from core.music.cch_cast import speak, tts_base, tts_token
from core.utils.logger import logger

LOG_MODULE = "ThirdpartyUI"

# 等待 UI 稳定（秒）——uiautomator dump 在 1GB 设备上较慢，给足窗口
_SETTLE_AFTER_LAUNCH = 1.2
_SETTLE_AFTER_TAB = 0.8
_SETTLE_AFTER_RESULT = 2.5
# POST /input/send 后结果页要 ~2s 才加载完（真机截图实测 0.5s 仍在过渡）。
# 太早点「视频」tab + 首条会点到旧页面/推荐位，播出错视频。
_SETTLE_AFTER_SEARCH = 2.5
# 冷启动时 am start 后 UI 可能数秒才就绪。远程输入服务（9529/9527）只在搜索页监听，
# 点_icon 太早会打空，POST 重试全失败。故先轮询焦点，再点图标，POST 失败再重点一次。
_FOCUS_WAIT_ATTEMPTS = 8
_FOCUS_WAIT_DELAY = 0.5


async def _tts_post(path: str, body: dict) -> tuple[bool, dict]:
    """调用 cch-tts :9102（Bearer 同源 cch_cast）。返回 (ok, json_body)。"""
    token = tts_token()
    if not token:
        logger.warning("[ThirdpartyUI] tts token missing", module=LOG_MODULE)
        return False, {}
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    try:
        async with aiohttp.ClientSession() as http:
            async with http.post(
                f"{tts_base()}{path}", json=body, headers=headers,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                text = await resp.text()
                ok = 200 <= resp.status < 300
                try:
                    import json
                    data = json.loads(text) if text else {}
                except Exception:  # noqa: BLE001
                    data = {"raw": text[:400]}
                if not ok:
                    logger.warning(
                        "[ThirdpartyUI] POST %s http=%s %s" % (path, resp.status, str(data)[:200]),
                        module=LOG_MODULE,
                    )
                return ok, data
    except Exception as exc:  # noqa: BLE001
        logger.warning("[ThirdpartyUI] POST %s error %s" % (path, exc), module=LOG_MODULE)
        return False, {}


async def _app_search(url: str, field: str, keyword: str,
                      *, retries: int = 4, delay: float = 1.0) -> bool:
    """POST 到 App 原生远程输入端点。

    BT 0.9.45 与 XT 的远程输入服务都只在搜索页打开时才监听；拉起 App 后
    先点搜索图标，服务可能晚一拍起来，所以这里带重试（默认 4 次 × 1s）。
    """
    data = urllib.parse.urlencode({field: keyword}).encode("utf-8")
    last = ""
    for attempt in range(1, retries + 1):
        try:
            async with aiohttp.ClientSession() as http:
                async with http.post(
                    url, data=data,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    ok = 200 <= resp.status < 300
                    logger.info(
                        "[ThirdpartyUI] app search http=%s attempt=%d url=%s len=%d"
                        % (resp.status, attempt, url, len(keyword)), module=LOG_MODULE,
                    )
                    if ok:
                        return True
                    last = "http %s" % resp.status
        except Exception as exc:  # noqa: BLE001
            last = str(exc)
        if attempt < retries:
            await asyncio.sleep(delay)
    logger.warning(
        "[ThirdpartyUI] app search failed after %d attempts: %s" % (retries, last),
        module=LOG_MODULE,
    )
    return False


async def _focus_of(app_cfg: dict) -> tuple[str, str]:
    """返回 (raw_focus_output, err)。raw 含 mCurrentFocus=<pkg>/<activity>。"""
    ok, body = await _tts_post("/shell_read", {"what": "focus"})
    if not ok:
        return "", body.get("err") or "shell_read failed"
    return str(body.get("out", "")), ""


async def _wait_for_focus(app: dict) -> bool:
    """轮询直到目标 App 出现在焦点窗口（冷启动兜底）。"""
    for _ in range(_FOCUS_WAIT_ATTEMPTS):
        focus, err = await _focus_of(app)
        if not err and app["launch_pkg"] in focus:
            return True
        await asyncio.sleep(_FOCUS_WAIT_DELAY)
    return False


async def run_search_and_play(app_key: str, keyword: str, tp_cfg: dict) -> bool:
    """完整搜索+起播链。返回是否确认进入播放页（失败也尽量播报提示）。"""
    apps = tp_cfg.get("apps") or {}
    app = apps.get(app_key)
    if not app:
        logger.warning("[ThirdpartyUI] unknown app %r" % app_key, module=LOG_MODULE)
        return False

    # 1. 切前台 + 防息屏
    await _tts_post("/stayon", {"on": True})
    ok, _ = await _tts_post("/launch", {
        "pkg": app["launch_pkg"], "activity": app["launch_activity"],
    })
    if not ok:
        return False
    await asyncio.sleep(_SETTLE_AFTER_LAUNCH)
    if not await _wait_for_focus(app):
        logger.warning("[ThirdpartyUI] focus not ready after launch: %s", app["launch_pkg"],
                       module=LOG_MODULE)
        # 不立即失败：继续点按仍有概率命中（某些 App 冷启动焦点上报慢）。

    # 播放中处于全屏播放器/详情页时没有侧栏，搜索图标坐标会打空：
    # 先按返回键回到主页（launch_activity），再点搜索图标。
    focus, _ = await _focus_of(app)
    home_activity = str(app["launch_activity"]).lstrip(".")
    if focus and home_activity not in focus:
        await _tts_post("/keyevent", {"code": 4})   # KEYCODE_BACK，白名单内
        await asyncio.sleep(_SETTLE_AFTER_TAB)

    # 2. 先打开搜索页——BT 0.9.45 与 XT 的远程输入服务都只在搜索页监听
    icon = app.get("search_icon")
    if icon:
        await _tts_post("/tap", {"x": icon[0], "y": icon[1]})
        await asyncio.sleep(_SETTLE_AFTER_TAB)
    sent = await _app_search(app["search_url"], app["search_field"], keyword,
                             retries=6, delay=1.2)
    if not sent and icon:
        # 首轮点图标太早（冷启动 UI 未就绪）⇒ 再点一次搜索图标后重试。
        await _tts_post("/tap", {"x": icon[0], "y": icon[1]})
        await asyncio.sleep(_SETTLE_AFTER_TAB)
        sent = await _app_search(app["search_url"], app["search_field"], keyword,
                                 retries=6, delay=1.2)
    if not sent:
        if tp_cfg.get("ack_enabled"):
            await speak("搜索没有发出去，请稍后再试")
        return False

    # 结果页加载窗口：太早 tap 会点到过渡页（真机曾播出错视频）
    await asyncio.sleep(_SETTLE_AFTER_SEARCH)

    # 3. 视频 tab -> 首条结果（坐标为真机标定；布局变更须重标 config）
    tab = app.get("video_tab")
    first = app.get("first_result")
    if tab:
        await _tts_post("/tap", {"x": tab[0], "y": tab[1]})
        await asyncio.sleep(_SETTLE_AFTER_TAB)
    if first:
        await _tts_post("/tap", {"x": first[0], "y": first[1]})
        await asyncio.sleep(_SETTLE_AFTER_RESULT)

    # 4. 判定：焦点 activity 命中播放器页 + 页面上可见播放控件文本
    focus, _ = await _focus_of(app)
    markers = app.get("player_activities") or []
    playing = any(m in focus for m in markers)
    if not playing:
        for by, val in (("text", "暂停"), ("text", "倍速"), ("desc", "暂停")):
            ok, res = await _tts_post("/ui_find", {"by": by, "value": val})
            if ok and res.get("ok"):
                playing = True
                break

    logger.info(
        "[ThirdpartyUI] app=%s keyword_len=%d playing=%s focus=%r"
        % (app_key, len(keyword), playing, focus[:160]),
        module=LOG_MODULE,
    )
    if tp_cfg.get("ack_enabled"):
        await speak("已在%s搜索：%s" % (app_key, keyword) if playing
                    else "已发起搜索，请看屏幕")
    return playing


# 控制动作的播报文案（ack_enabled 才发声）
_ACTION_ACK = {
    "launch": "已打开{app}",
    "close": "已关闭{app}",
    "play_pause": "已切换播放状态",
    "next": "已切到下一个",
    "prev": "已切到上一个",
    "favorites": "已打开{app}收藏",
    "following": "已打开{app}关注",
    "back": "已返回",
}

# 不支持时的提示（如 XT 详情页无上/下一条、无关注列表页）
_UNSUPPORTED_ACK = {
    "next": "小红书详情页不支持切换上一条，请返回列表后选择",
    "prev": "小红书详情页不支持切换上一条，请返回列表后选择",
    "following": "小红书只有账号页显示关注数，没有独立的关注列表页",
}


async def _ack(tp_cfg: dict, text: str) -> None:
    if tp_cfg.get("ack_enabled"):
        await speak(text)


async def send_back() -> bool:
    """「返回上一页」。

    搜索页是自定义覆盖层：BT 的「后退」按钮其实是键盘退格，系统返回键也无效，
    必须点侧栏主页图标退出；其它页面退回系统 KEYCODE_BACK。
    """
    for hint, home_icon in (("支持BV号/链接等跳转", (25, 26)),
                            ("搜索小红书", (25, 27))):
        ok, res = await _tts_post("/ui_find", {"by": "text", "value": hint})
        if ok and res.get("ok"):
            ok, _ = await _tts_post("/tap", {"x": home_icon[0], "y": home_icon[1]})
            logger.info("[ThirdpartyUI] back from search page via home icon ok=%s" % ok,
                        module=LOG_MODULE)
            return ok
    ok, _ = await _tts_post("/keyevent", {"code": 4})
    logger.info("[ThirdpartyUI] back via keyevent ok=%s" % ok, module=LOG_MODULE)
    return ok


async def run_app_action(app_key: str, action: str, tp_cfg: dict) -> bool:
    """执行非搜索类控制命令。返回是否成功下发（ack 由 tp_cfg 决定）。"""
    apps = tp_cfg.get("apps") or {}
    app = apps.get(app_key)
    if not app:
        logger.warning("[ThirdpartyUI] unknown app %r" % app_key, module=LOG_MODULE)
        return False
    if not tp_cfg.get("controls_enabled"):
        logger.info("[ThirdpartyUI] controls disabled, ignore action=%s" % action,
                    module=LOG_MODULE)
        return False

    ok = False
    unsupported = _UNSUPPORTED_ACK.get(action) if app_key == "小红书" else None

    if action == "launch":
        ok, _ = await _tts_post("/launch", {
            "pkg": app["launch_pkg"], "activity": app["launch_activity"],
        })
    elif action == "back":
        ok = await send_back()
    elif action == "close":
        ok, _ = await _tts_post("/stop", {"pkg": app["launch_pkg"]})
    elif action in ("play_pause", "next", "prev"):
        code = {"play_pause": 85, "next": 126, "prev": 127}[action]
        # BT 的 126/127 会落到「视频详情页」（暂停封面），媒体键在那里无效：
        # 先发媒体键，再用按键后的焦点判断是否要补点详情页封面起播。
        if app.get("media_keys"):
            ok, _ = await _tts_post("/keyevent", {"code": code})
            if ok and app.get("detail_play_button"):
                await asyncio.sleep(1.0)
                focus2, _ = await _focus_of(app)
                if "VideoDetailActivity" in focus2:
                    px, py = app["detail_play_button"]
                    ok, _ = await _tts_post("/tap", {"x": px, "y": py})
        elif action == "play_pause" and app.get("player_toggle"):
            px, py = app["player_toggle"]
            ok, _ = await _tts_post("/tap", {"x": px, "y": py})
        else:
            await _ack(tp_cfg, unsupported or "这个 App 暂不支持该操作")
            return False
    elif action in ("favorites", "following"):
        sidebar = app.get("sidebar_favorites")
        tab = app.get("favorites_tab") if action == "favorites" else app.get("following_tab")
        if not sidebar or not tab:
            await _ack(tp_cfg, unsupported or "这个 App 暂不支持该页面")
            return False
        launched, _ = await _tts_post("/launch", {
            "pkg": app["launch_pkg"], "activity": app["launch_activity"],
        })
        if not launched:
            return False
        await asyncio.sleep(_SETTLE_AFTER_LAUNCH)
        await _tts_post("/tap", {"x": sidebar[0], "y": sidebar[1]})
        await asyncio.sleep(_SETTLE_AFTER_TAB)
        ok, _ = await _tts_post("/tap", {"x": tab[0], "y": tab[1]})
    else:
        logger.warning("[ThirdpartyUI] unknown action %r" % action, module=LOG_MODULE)
        return False

    if ok:
        await _ack(tp_cfg, _ACTION_ACK.get(action, "已执行").format(app=app_key))
    else:
        await _ack(tp_cfg, "操作没有成功，请看一下屏幕")
    logger.info("[ThirdpartyUI] action=%s app=%s ok=%s" % (action, app_key, ok),
                module=LOG_MODULE)
    return ok
