"""独立歌词源：AMLL TTML DB（逐字主候选）+ LRCLIB（逐行补充）。

设计约束：
- 复用 LyricDocument / WordCue；不伪造逐字时间轴，解析失败返回空文档；
- 只做公开匿名 GET，免 key；遵从限流（429/503 本轮不重试，直接放弃该源）；
- 结果须通过元数据匹配校验（标题/艺人相符），不借用异版本时间轴；
- 进程内缓存减少重复请求：get 结果（id/filename 不可变）长缓存，fuzzy 检索短缓存；
- 本模块不触碰 Qt/播放器，可在后台取词线程内同步调用。
"""
from collections import OrderedDict
import logging
import re

import requests

from ..lyrics import LyricDocument, parse_document, parse_ttml, lyric_score

logger = logging.getLogger(__name__)

_UA = "Starlight/1.0 (local music player; anonymous lyric lookup)"
_TIMEOUT = (3, 8)
_DOC_CACHE_LIMIT = 200
_SEARCH_CACHE_LIMIT = 100

_AMLL_BASE = "https://api.amll.dev"
_LRCLIB_BASE = "https://lrclib.net"
_LRCAPI_BASE = "https://api.lrc.cx"

# 按源隔离文档缓存：避免不同源命中同一键而串用对方歌词。
_amll_cache: "OrderedDict[str, LyricDocument]" = OrderedDict()
_lrclib_cache: "OrderedDict[str, LyricDocument]" = OrderedDict()
_lrcapi_cache: "OrderedDict[str, LyricDocument]" = OrderedDict()
_search_cache: "OrderedDict[str, list]" = OrderedDict()


def _norm(value) -> str:
    return re.sub(r"\s+", "", str(value or "")).lower()


def _meta_matches(title: str, artist: str, names: list, anames: list,
                   ref_duration: float = 0.0, src_duration: float = 0.0) -> bool:
    """标题与艺人任一相符即通过；空目标字段不拦截。双向包含容错译名/后缀。

    时长校验：两侧时长均已知且偏差同时超过 15s 与 20% 时，视为异版本/异录音，拒绝。
    """
    t, a = _norm(title), _norm(artist)
    if t and not any(t in _norm(n) or _norm(n) in t for n in names):
        return False
    if a and not any(a in _norm(n) or _norm(n) in a for n in anames):
        return False
    if ref_duration > 0 and src_duration > 0:
        diff = abs(ref_duration - src_duration)
        if diff > 15 and diff / max(ref_duration, src_duration) > 0.20:
            return False
    return True


def _http_json(url: str, params: dict | None = None) -> dict | None:
    try:
        resp = requests.get(url, params=params, headers={"User-Agent": _UA},
                            timeout=_TIMEOUT)
        if resp.status_code in (429, 503):
            logger.info("lyric source rate-limited: %s", url)
            return None
        if resp.status_code != 200:
            return None
        return resp.json()
    except (requests.RequestException, ValueError) as exc:
        logger.debug("lyric source request failed: %s err=%r", url, exc)
        return None


def _http_text(url: str, params: dict | None = None) -> str | None:
    """取 text/plain 歌词正文（LrcApi 直接回 LRC 文本，非 JSON）。"""
    try:
        resp = requests.get(url, params=params, headers={"User-Agent": _UA},
                            timeout=_TIMEOUT)
        if resp.status_code in (429, 503):
            logger.info("lyric source rate-limited: %s", url)
            return None
        if resp.status_code != 200:
            return None
        return resp.text
    except (requests.RequestException, ValueError) as exc:
        logger.debug("lyric source request failed: %s err=%r", url, exc)
        return None


def _cache_put(cache: "OrderedDict", key: str, value, limit: int) -> None:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > limit:
            cache.popitem(last=False)


def fetch_amll(title: str, artist: str, album: str, duration: float = 0.0) -> LyricDocument | None:
    """AMLL TTML DB：检索 → 取 id 对应 TTML → 归一为 LyricDocument。"""
    key = f"{_norm(title)}|{_norm(artist)}|{_norm(album)}|{round(duration)}"
    if key in _amll_cache:
        return _amll_cache[key]

    search = _search_cache.get(key)
    if search is None:
        body = _http_json(f"{_AMLL_BASE}/v1/lyrics/search", {
            "musicName": title, "artistName": artist, "albumName": album,
            "page": 1, "pageSize": 5,
        })
        items = ((body or {}).get("data") or {}).get("items") or []
        search = items
        _cache_put(_search_cache, key, search, _SEARCH_CACHE_LIMIT)
    if not search:
        return None

    item = search[0]
    if not _meta_matches(title, artist, item.get("musicNames") or [],
                         item.get("artistNames") or [], ref_duration=duration):
        return None

    detail = _http_json(f"{_AMLL_BASE}/v1/lyrics/get", {"id": item.get("id")})
    data = (detail or {}).get("data") or {}
    ttml = data.get("lyrics")
    if not ttml:
        return None
    doc = parse_ttml(ttml)
    if lyric_score(doc) < 0:
        return None
    _cache_put(_amll_cache, key, doc, _DOC_CACHE_LIMIT)
    return doc


def fetch_lrclib(title: str, artist: str, album: str, duration: float = 0.0) -> LyricDocument | None:
    """LRCLIB：行级 LRC（synced）优先，普通文本兜底。"""
    key = f"{_norm(title)}|{_norm(artist)}|{_norm(album)}|{round(duration)}"
    if key in _lrclib_cache:
        return _lrclib_cache[key]

    params = {"artist_name": artist, "track_name": title}
    if album:
        params["album_name"] = album
    if duration and duration > 0:
        params["duration"] = int(round(duration))
    body = _http_json(f"{_LRCLIB_BASE}/api/get", params)
    if not body:
        return None
    src_duration = body.get("duration") or 0
    if not _meta_matches(title, artist, [body.get("track_name") or ""],
                          [body.get("artist_name") or ""],
                          ref_duration=duration, src_duration=src_duration):
        return None
    synced = body.get("syncedLyrics")
    plain = body.get("plainLyrics")
    doc = parse_document(synced) if synced else LyricDocument()
    if lyric_score(doc) < 0 and plain:
        doc = parse_document(plain)
    if lyric_score(doc) < 0:
        return None
    _cache_put(_lrclib_cache, key, doc, _DOC_CACHE_LIMIT)
    return doc


def fetch_lrcapi(title: str, artist: str, album: str = "",
                 duration: float = 0.0) -> LyricDocument | None:
    """LrcApi：行级 LRC 补充源（text/plain 正文，免 key GET）。

    约束：该端点不回传曲名/艺人/时长，无法做回传字段双向包含与时长校验；
    按 title+artist 检索取回，作为 LRCLIB 之外的行级补充。上层分级择优保证
    不覆盖现有更优匹配版本，异版本风险由现有「外部词不降级」规则兜底。
    """
    key = f"{_norm(title)}|{_norm(artist)}|{_norm(album)}|{round(duration)}"
    if key in _lrcapi_cache:
        return _lrcapi_cache[key]

    text = _http_text(f"{_LRCAPI_BASE}/lyrics", {"title": title, "artist": artist})
    if not text or not text.strip():
        return None
    doc = parse_document(text)
    if lyric_score(doc) < 0:
        return None
    _cache_put(_lrcapi_cache, key, doc, _DOC_CACHE_LIMIT)
    return doc


def collect_external(title: str, artist: str, album: str = "",
                     duration: float = 0.0) -> list[tuple[str, LyricDocument]]:
    """返回 [(source, doc)]：AMLL 逐字、LRCLIB 行级为已验证源；LrcApi 为未验证兜底。

    择优由 pick_best 保证：已验证源优先，LrcApi 仅在已验证源均无结果时兜底参与。
    """
    out: list[tuple[str, LyricDocument]] = []
    amll = fetch_amll(title, artist, album, duration)
    if amll is not None:
        out.append(("amll-ttml", amll))
    lrclib = fetch_lrclib(title, artist, album, duration)
    if lrclib is not None:
        out.append(("lrclib", lrclib))
    lrcapi = fetch_lrcapi(title, artist, album, duration)
    if lrcapi is not None:
        out.append(("lrcapi", lrcapi))
    return out


# 已通过标题/艺人/时长版本校验的源；其余源（如 LrcApi 无回传元数据）仅作兜底。
_VERIFIED_SOURCES = {"amll-ttml", "lrclib"}


def _split_entry(item):
    """兼容 (source, doc) 元组与旧的裸 doc 列表两种入参。"""
    if isinstance(item, tuple) and len(item) == 2:
        return item[0], item[1]
    return None, item


def pick_best(entries) -> LyricDocument | None:
    """择优：已验证版本源优先；其为空时才采用未验证兜底源。

    同等级内按覆盖评分（逐字 > 逐行 > 普通文本）比较。未验证兜底源（LrcApi）
    缺少曲名/艺人/时长回传，不能仅凭歌词行数更多替换已有准确版本。
    """
    valid = []
    for item in entries or []:
        src, doc = _split_entry(item)
        if doc is not None and lyric_score(doc) >= 0:
            valid.append((src, doc))
    if not valid:
        return None
    verified = [(s, d) for s, d in valid if s in _VERIFIED_SOURCES]
    pool = verified or valid
    return max(pool, key=lambda sd: lyric_score(sd[1]))[1]
