"""本地优先检索与本地曲目身份（unified-music-library B-01）。

- 本地检索域由 Songloft 唯一索引权威提供（`/api/v1/library/local-search`）；
- bridge 只查 mp3 正式库与 staging 已完成 mp3（排除 lossless/）；
- 点播意图匹配：点名歌手 → 规范化 artist 精确匹配；点名歌手+歌名 →
  规范化 artist 与 title 同时精确匹配；不做模糊包含；
- 本地曲目身份统一为 `kind=local + song_id`，供托管 prepare 出票。
"""
from __future__ import annotations

import time
import unicodedata

from core.utils.logger import logger

LOCAL_SOURCE = "local"
_TIER_LOSSLESS = "lossless"


def normalize_text(value) -> str:
    """规范化匹配文本：全半角折叠（NFKC）、去首尾/连续空白、统一小写。"""
    text = unicodedata.normalize("NFKC", str(value or ""))
    return " ".join(text.split()).lower()


def is_local_item(item: dict) -> bool:
    item = item or {}
    return (
        item.get("kind") == LOCAL_SOURCE
        or str(item.get("source") or "").lower() == LOCAL_SOURCE
        or bool(item.get("local"))
    )


def is_local_ref(ref: dict) -> bool:
    ref = ref or {}
    return (
        str(ref.get("kind") or "").lower() == LOCAL_SOURCE
        or str(ref.get("source") or "").lower() == LOCAL_SOURCE
        or bool(ref.get("local"))
    )


def local_song_id(item_or_ref: dict) -> str:
    data = item_or_ref or {}
    extra = data.get("extra") if isinstance(data.get("extra"), dict) else {}
    ref = data.get("ref") if isinstance(data.get("ref"), dict) else {}
    sid = (
        data.get("song_id")
        or extra.get("song_id")
        or ref.get("song_id")
        or ref.get("id")
        or data.get("id")
        or ""
    )
    return str(sid).strip()


def _numeric_song_id(song_id: str) -> int | str:
    return int(song_id) if str(song_id).isdigit() else str(song_id)


def local_track_ref(item_or_ref: dict) -> dict:
    """统一本地曲目身份：`kind=local + song_id`（与 Songloft LocalTrackRef 对齐）。"""
    sid = local_song_id(item_or_ref)
    return {
        "kind": LOCAL_SOURCE,
        "source": LOCAL_SOURCE,
        "id": sid,
        "song_id": _numeric_song_id(sid),
    }


def local_meta(item: dict) -> dict:
    """本地 item → build_render_data 消费的 meta（不发任何在线请求）。"""
    item = item or {}
    duration = item.get("duration_s") or item.get("duration") or 0
    return {
        "id": str(item.get("id") or item.get("song_id") or ""),
        "name": str(item.get("name") or item.get("title") or ""),
        "singer": str(item.get("artist") or item.get("singer") or ""),
        "album": str(item.get("album") or ""),
        "cover": str(item.get("cover") or ""),
        "duration": duration,
        "duration_s": duration,
    }


def _search_params(song: str, artist: str) -> dict | None:
    """按点播意图生成 Songloft 本地检索参数。仅点名歌手或歌手+歌名才走本地优先。"""
    artist_text = str(artist or "").strip()
    if not artist_text:
        return None
    params = {"artist": artist_text, "limit": 1000}
    song_text = str(song or "").strip()
    if song_text:
        params["title"] = song_text
    return params


def _to_item(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    tier = str(raw.get("tier") or "").strip().lower()
    if tier == _TIER_LOSSLESS:
        return None
    sid = local_song_id(raw)
    if not sid:
        return None
    title = str(raw.get("title") or raw.get("name") or "").strip()
    artist = str(raw.get("artist") or raw.get("singer") or "").strip()
    if not title or not artist:
        return None
    try:
        duration = float(raw.get("duration") or raw.get("duration_s") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    state = str(raw.get("state") or "").strip().lower()
    item = {
        "name": title,
        "title": title,
        "artist": artist,
        "singer": artist,
        "album": str(raw.get("album") or ""),
        "cover": str(raw.get("cover") or ""),
        "duration_s": duration,
        "source": LOCAL_SOURCE,
        "id": sid,
        "kind": LOCAL_SOURCE,
        "local": True,
        "song_id": _numeric_song_id(sid),
        "tier": tier,
        "state": state,
        # 便于队列/检索展示区分正式库与未整理 staging 曲目。
        "organized": state != "unorganized",
        "unorganized": state == "unorganized",
        "extra": {"kind": LOCAL_SOURCE, "song_id": sid},
    }
    return item


def _matches_intent(item: dict, song: str, artist: str) -> bool:
    if normalize_text(item.get("artist")) != normalize_text(artist):
        return False
    if str(song or "").strip():
        if normalize_text(item.get("title") or item.get("name")) != normalize_text(song):
            return False
    return True


async def _call_search(client, params: dict, http) -> list[dict]:
    if client is not None:
        return await client(artist=params["artist"],
                            title=params.get("title", ""),
                            limit=params["limit"], http=http)
    from core.music import songloft_api

    return await songloft_api.local_search(
        artist=params["artist"], title=params.get("title", ""),
        limit=params["limit"], http=http)


async def search_local(song: str = "", artist: str = "", *, http=None,
                       client=None, limit: int = 1000) -> list[dict]:
    """按点播意图查本地 mp3 检索域，返回 bridge item 列表（命中才返回）。

    仅点名歌手时按 artist 精确匹配；歌手+歌名同时精确匹配。若调用方把
    「播放李健的歌」的歌手名同时填进 song 字段（song==artist），按仅歌手处理。
    失败抛异常由调用方决定是否回落在线（本地优先 fail-open）。
    """
    artist_text = str(artist or "").strip()
    song_text = str(song or "").strip()
    if song_text and artist_text and normalize_text(song_text) == normalize_text(artist_text):
        song_text = ""
    params = _search_params(song_text, artist_text)
    if params is None:
        return []
    if limit and limit != params["limit"]:
        params["limit"] = int(limit)
    started = time.monotonic()
    if http is None and client is None:
        import aiohttp

        async with aiohttp.ClientSession() as session:
            raw = await _call_search(client, params, session)
    else:
        raw = await _call_search(client, params, http)
    if isinstance(raw, dict):
        raw = raw.get("items") or []
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for entry in raw:
        item = _to_item(entry)
        if item is None or not _matches_intent(item, song_text, artist_text):
            continue
        key = item["song_id"]
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    elapsed_ms = round((time.monotonic() - started) * 1000, 1)
    logger.info(f"[LocalLibrary] local-first search intent="
                f"{'artist+song' if song_text else 'artist'} "
                f"hits={len(out)} elapsed_ms={elapsed_ms}", module="LocalLibrary")
    return out


async def local_first_candidates(song: str = "", artist: str = "", *,
                                 http=None, client=None) -> list[dict]:
    """本地优先候选（异常收敛为空，调用方回落在线搜索链路）。"""
    try:
        return await search_local(song=song, artist=artist, http=http, client=client)
    except Exception as exc:  # noqa: BLE001 - 本地检索不可用即回落在线
        logger.warning(
            f"[LocalLibrary] local search failed, fallback online: {type(exc).__name__}",
            module="LocalLibrary")
        return []
