"""
OnlineResolver —— 在线歌曲纯网络解析器

职责边界：接收 query（歌名+歌手）或 track 对象，返回真实的播放 url 及
track 元数据。内部完成：多源搜索 → 候选排序（音质/耗时/酷我兜底）→
逐个源试 get_play_url（failover）。

不碰 mpv、不碰播放队列、不碰 Qt 信号——解析结果由调用方
（MusicController 的后台 worker）消费并决定是否落盘播放。
"""
import math
import re
from typing import Any

from ...core.logger import get_logger
from .content_choices import _identifiers, _id_evidence, _version

logger = get_logger()

# 时长容差（秒）：两条都有有效时长且差距超过该值，判为不同录音
# （如 45s 试听片段 vs 267s 完整版）。
_DURATION_TOLERANCE = 3.0


# mpv http-header-fields 用逗号分隔，值含逗号会破坏语法；只转发安全字段。
_HEADER_WHITELIST = ("Referer", "User-Agent", "Cookie", "Authorization")
_WL_LOWER = {h.lower() for h in _HEADER_WHITELIST}


def _pick_play_headers(headers):
    """过滤插件 headers：只留白名单字段（大小写不敏感，HTTP 头大小写不敏感），
    值含逗号跳过；空返回 None。"""
    if not headers or not isinstance(headers, dict):
        return None
    out = {}
    for k, v in headers.items():
        if not isinstance(k, str) or k.lower() not in _WL_LOWER:
            continue
        if (not isinstance(v, str) or len(v) > 8192 or "," in v
                or any(ord(char) < 32 or ord(char) == 127 for char in v)):
            continue
        out[k] = v
    return out or None


# ---------- 在线选源：同一首歌多源时，音质最优 → 同音质选最快 ----------

def _quality_score(source_name: str, raw) -> int:
    """从插件原始 item 提取音质等级：4=HiRes 3=高品/无损 2=标准 1=低 0=未知。
    字段名来自真实搜索结果核对（kg/kw/wy 用 qualities 档位；溯音用 URL 码率）。"""
    if not isinstance(raw, dict):
        return 0
    src = (source_name or "").lower()
    # 溯音网易：search 直接给 url（share.duanx.cn/.../128k）→ 按 URL 实际码率
    if "溯音" in src:
        m = re.search(r"/(\d+)k", str(raw.get("url") or ""))
        if m:
            b = int(m.group(1))
            return 3 if b >= 320 else (2 if b >= 192 else 1)
        return 0
    # 通用 qualities 档位（kg/kw/wy 真实结构）
    q = raw.get("qualities")
    if isinstance(q, dict):
        keys = set(q.keys())
        if keys & {"super", "lossless", "hires"}: return 4
        if "high" in keys: return 3
        if "standard" in keys: return 2
        if "low" in keys: return 1
        return 0
    # tx 腾讯（当前搜索返回 0 条，留字段兼容）
    if "tx" in src or "腾讯" in src:
        if raw.get("size_flac"): return 3
        if raw.get("size_320mp3"): return 2
        return 0
    return 0


def _normalize(s: str) -> str:
    """归一化：小写 + 去标点空格 + 去 feat. 后缀。归一化相同 = 同一首歌。"""
    s = (s or "").strip().lower()
    s = re.sub(r"[\[\(]feat\..*?[\]\)]", "", s)   # (feat. xx) / [feat. xx]
    s = re.sub(r"\W+", "", s)                      # 去标点/空格/符号
    return s


def _kw_bonus(name: str) -> int:
    """酷我系优先（验证过能播）——同音质同耗时的兜底 tie-break。"""
    n = (name or "").lower()
    return 0 if ("kw" in n or "酷我" in n) else 1


def _recording_conflict(a, b) -> bool:
    """两条候选是否明确指向**不同录音**。

    仅在标题/歌手归一化相同的桶内调用；结合版本字段、时长、专辑与
    ISRC/MBID 标识符做冲突判定。任一关键证据缺失时**不否决**（证据不足
    不误拆），避免把缺元数据的同源多源错误拆散。返回 True = 冲突，应分属不同组。
    """
    # 版本标记（Live/伴奏/翻唱/剧场版等 extra 版本字段）不同 → 不同录音
    va, vb = _version(a), _version(b)
    if va and vb and va != vb:
        return True
    # 时长：两条都有有效时长且差距超容差 → 不同录音（试听片段 vs 完整版）
    da, db = a.duration_seconds, b.duration_seconds
    if (isinstance(da, (int, float)) and isinstance(db, (int, float))
            and math.isfinite(da) and math.isfinite(db) and da > 0 and db > 0
            and abs(da - db) > _DURATION_TOLERANCE):
        return True
    # 专辑：两条都有专辑且归一化不同 → 不同录音
    aa, ab = _normalize(a.album), _normalize(b.album)
    if aa and ab and aa != ab:
        return True
    # 标识符（ISRC/MBID）明确冲突 → 不同录音
    _, conflict = _id_evidence(_identifiers(a), _identifiers(b))
    if conflict:
        return True
    return False


def _group_tracks(all_tracks):
    """先按 标题|歌手 归一化归桶；桶内再按时长/专辑/版本/标识符细分录音。

    返回 (groups, order)：groups[key] = [(原序号, track), ...]；
    order 为组首次出现顺序。同名不同录音（试听片段、异专辑、异版本、
    标识符冲突）不并入同一首选组，避免自动 failover 错替换。
    """
    buckets: dict[str, list] = {}
    order: list[str] = []
    for idx, r in enumerate(all_tracks):
        key = _normalize(r.title) + "|" + _normalize(r.artist)
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append((idx, r))

    groups: dict[str, list] = {}
    gorder: list[str] = []
    for key in order:
        clusters: list[list] = []
        for idx, r in buckets[key]:
            placed = False
            for cluster in clusters:
                if not _recording_conflict(r, cluster[0][1]):
                    cluster.append((idx, r))
                    placed = True
                    break
            if not placed:
                clusters.append([(idx, r)])
        for cluster in clusters:
            ckey = f"{key}#{len(groups)}"
            groups[ckey] = cluster
            gorder.append(ckey)
    return groups, gorder


def _sort_group(items, manager):
    def _lat(name):
        v = manager.get_latency(name) if hasattr(manager, "get_latency") else None
        return v if isinstance(v, (int, float)) else 99.0

    items.sort(key=lambda t: (-_quality_score(t[1].source_name, t[1].extra.get("_raw")),
                              _lat(t[1].source_name),
                              _kw_bonus(t[1].source_name),
                              t[0]))


def _pick_candidates(all_tracks, manager):
    """平铺候选（供界面展示 / 用户手动点选）：同一录音（标题+歌手归一）合并为一组；
    不同版本（翻唱/伴奏/Live/不同歌手/不同录音）全部保留，不丢弃。

    - 首选组 = 首条结果所在组（保留"搜到啥播啥"的相关性语义，不全局抢音质）；
      组内按 (音质降序, 耗时升序, 酷我优先, 原顺序) 择优排序一次。
    - 其余版本组按首次出现顺序附后，组内保持原顺序，不再跨组反复重排
      （后台收集完成后只自动择优排序一次）。

    注意：这是"展示列表"，不是自动播放的 failover 顺序；自动播放请用
    `_primary_candidates`，避免原唱资源失败后自动落到翻唱/伴奏。
    """
    if not all_tracks:
        return []
    groups, order = _group_tracks(all_tracks)
    first_key = order[0]
    _sort_group(groups[first_key], manager)
    picked = [t[1] for t in groups[first_key]]
    for key in order[1:]:
        picked.extend(t[1] for t in groups[key])
    return picked


def _primary_candidates(all_tracks, manager):
    """仅首选录音组（首条所在同录音）组内择优后的候选——供自动播放 failover。

    同一录音的不同音源可在此组内自动择优、失败替换；翻唱 / 伴奏 / Live /
    不同歌手 / 不同录音版本不在此列：原唱组全部拿不到可用地址时，不自动
    跨版本播放，交由用户在界面手动选择其他版本。
    """
    if not all_tracks:
        return []
    groups, order = _group_tracks(all_tracks)
    primary = list(groups[order[0]])
    _sort_group(primary, manager)
    return [t[1] for t in primary]


def _pick_best(all_tracks, manager):
    """首选（兼容旧接口）：首选录音组择优后的第一条，无候选返回 None。"""
    cands = _primary_candidates(all_tracks, manager)
    return cands[0] if cands else None


class OnlineResolver:
    """纯网络解析器：把 query/track 变成可播放的 url + 元数据。

    不碰 mpv、不碰播放队列、不碰 Qt 信号。解析结果由调用方
    （Controller 的后台 worker）消费；调用方负责 request_id 过期检查与
    loadfile 播放。
    """

    def __init__(self, manager=None, *, play_url=None):
        self._play_url = play_url
        self._manager = manager

    def set_manager(self, manager):
        """注入在线源管理器（可延迟到源就绪后）。"""
        self._manager = manager

    def search_tracks(self, query: str, limit_per_source: int = 5) -> list:
        """多源搜索并合并 track 列表（保持源遍历顺序）。"""
        if self._manager is None:
            return []
        online_dict = self._manager.search_all(query, limit_per_source=limit_per_source)
        return [t for tracks in online_dict.values() for t in tracks]

    def pick_candidates(self, all_tracks: list) -> list:
        """平铺候选（界面展示 / 手动点选）：含全部版本，见 `_pick_candidates`。"""
        return _pick_candidates(all_tracks, self._manager)

    def primary_candidates(self, all_tracks: list) -> list:
        """首选录音组候选（自动播放 failover 用）：不跨翻唱/伴奏/异版本。"""
        return _primary_candidates(all_tracks, self._manager)

    def resolve(self, query: str, limit_per_source: int = 5):
        """完整管线：搜索 → 首选录音组内择优 → 组内逐个试 get_play_url（failover）。

        只在同一录音的不同音源间替换；原唱组全部拿不到可用地址时返回 None，
        不自动落到翻唱/伴奏/Live/异歌手版本。

        返回 {'url', 'track', 'play_result'}（首个拿到 URL 的候选），
        无候选或首选组全部失败返回 None。
        """
        all_tracks = self.search_tracks(query, limit_per_source)
        if not all_tracks:
            logger.info("[Resolver] 搜索无结果: %s", query)
            return None
        for cand in self.primary_candidates(all_tracks):
            play_result = (self._play_url or self._manager.get_play_url)(cand)
            if play_result and play_result.get("url"):
                return {
                    "url": play_result["url"],
                    "track": cand,
                    "play_result": play_result,
                }
        logger.warning("[Resolver] 首选录音组均无播放 URL（其他版本未自动播放）: %s", query)
        return None
