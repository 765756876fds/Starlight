"""在线选源：音质提取 / 归一化 / 首选选择 单测。"""
import pytest

pytestmark = pytest.mark.unit

from app.music.controller import (
    _kw_bonus, _normalize, _pick_best, _pick_candidates, _primary_candidates,
    _quality_score,
)
from app.music.online.models import OnlineTrack


def _trk(name, title, artist, raw, *, album="", duration=0):
    return OnlineTrack(source_name=name, track_id="t1", title=title,
                       artist=artist, album=album, duration_seconds=duration,
                       extra={"_raw": raw})


class FakeMgr:
    """最小 manager 替身：get_latency 支持固定值或按源 dict。"""
    def __init__(self, latency=None):
        self._lat = latency

    def get_latency(self, name):
        if isinstance(self._lat, dict):
            return self._lat.get(name)
        return self._lat


# ---------- _quality_score（字段名来自真实搜索结果核对）----------

def test_quality_kg_super_is_hires():
    raw = {"qualities": {"low": {}, "standard": {}, "high": {}, "super": {}}}
    assert _quality_score("kg", raw) == 4


def test_quality_kw_high_is_high_quality():
    raw = {"qualities": {"low": {}, "standard": {}, "high": {}}}
    assert _quality_score("kw", raw) == 3


def test_quality_wy_standard_only():
    raw = {"qualities": {"low": {}, "standard": {}}}
    assert _quality_score("wy", raw) == 2


def test_quality_suyin_url_bitrate():
    assert _quality_score("溯音网易", {"url": "https://share.duanx.cn/url/wy/1/128k"}) == 1
    assert _quality_score("溯音网易", {"url": "https://share.duanx.cn/url/wy/1/320k"}) == 3


def test_quality_unknown_plugins_return_zero():
    # 开心汽水 / 酷我念心 raw 无音质字段（真实数据核对）
    assert _quality_score("开心汽水", {"id": "1", "title": "晴天"}) == 0
    assert _quality_score("酷我念心", {"id": "1", "title": "晴天"}) == 0


def test_quality_tx_compat_fields():
    assert _quality_score("tx", {"size_flac": 123}) == 3
    assert _quality_score("tx", {"size_320mp3": 123}) == 2


def test_quality_no_false_positive_on_sql_highlight():
    # 无 qualities 结构时，短词 sql/highlight 不误判
    raw = {"note": "sql highlight super_high 320kbps is not a real plugin schema"}
    assert _quality_score("wy", raw) == 0


# ---------- _normalize ----------

def test_normalize_case_punct_feat():
    assert _normalize("  JAY Chou (feat. Jay)  ") == "jaychou"
    assert _normalize("晴天(深情版)") == _normalize("晴天深情版")
    assert _normalize("Sunny Day") == "sunnyday"


# ---------- _pick_best ----------

def test_pick_best_quality_wins_in_same_group():
    tracks = [
        _trk("kw", "晴天", "周杰伦", {"qualities": {"low": {}, "standard": {}}}),          # 2
        _trk("kg", "晴天", "周杰伦", {"qualities": {"low": {}, "high": {}}}),              # 3
    ]
    assert _pick_best(tracks, FakeMgr()).source_name == "kg"


def test_pick_best_faster_wins_same_quality():
    tracks = [
        _trk("kw", "晴天", "周杰伦", {"qualities": {"low": {}, "high": {}}}),   # 3 慢
        _trk("kg", "晴天", "周杰伦", {"qualities": {"low": {}, "high": {}}}),   # 3 快
    ]
    mgr = FakeMgr({"kw": 0.9, "kg": 0.1})
    assert _pick_best(tracks, mgr).source_name == "kg"


def test_pick_best_kw_bonus_when_tied():
    tracks = [
        _trk("kg", "晴天", "周杰伦", {"qualities": {"low": {}, "high": {}}}),
        _trk("kw", "晴天", "周杰伦", {"qualities": {"low": {}, "high": {}}}),
    ]
    # 同音质同耗时（首轮无记录 → 99.0）→ 酷我优先
    assert _pick_best(tracks, FakeMgr(latency=None)).source_name == "kw"


def test_pick_best_does_not_steal_from_other_song():
    # 反例：搜"晴天"，别的歌手的 flac 不能抢周杰伦的 320
    tracks = [
        _trk("kw", "晴天", "周杰伦", {"qualities": {"low": {}, "standard": {}}}),   # 2，首条=首选组
        _trk("kg", "晴天", "晚风纯音", {"qualities": {"low": {}, "high": {}}}),     # 3，但不同歌
    ]
    picked = _pick_best(tracks, FakeMgr())
    assert picked.title == "晴天" and picked.artist == "周杰伦"   # 没跑偏到翻唱
    assert picked.source_name == "kw"


def test_pick_best_single_track():
    t = _trk("kw", "晴天", "周杰伦", None)
    assert _pick_best([t], FakeMgr()) is t


# ---------- _pick_candidates（failover 候选列表）----------

def test_pick_candidates_returns_sorted_list():
    tracks = [
        _trk("kw", "晴天", "周杰伦", {"qualities": {"low": {}, "standard": {}}}),   # 2 慢
        _trk("kg", "晴天", "周杰伦", {"qualities": {"low": {}, "high": {}}}),       # 3 快
    ]
    mgr = FakeMgr({"kw": 0.9, "kg": 0.1})
    cands = _pick_candidates(tracks, mgr)
    assert [c.source_name for c in cands] == ["kg", "kw"]   # 音质优先


def test_pick_candidates_keeps_other_version_as_fallback():
    # 平铺候选（界面展示/手动点选）：首选组排最前；不同版本/翻唱附后保留，不丢弃。
    tracks = [
        _trk("kw", "晴天", "周杰伦", {"qualities": {"low": {}, "standard": {}}}),  # 首选组
        _trk("kg", "晴天", "晚风纯音", {"qualities": {"low": {}, "high": {}}}),    # 其他版本
    ]
    cands = _pick_candidates(tracks, FakeMgr())
    assert cands[0].artist == "周杰伦"            # 首选不被高音质翻唱抢走
    assert [c.artist for c in cands] == ["周杰伦", "晚风纯音"]  # 其他版本保留供手动选择


# ---------- _primary_candidates（自动播放 failover 仅限同录音首选组）----------

def test_primary_candidates_excludes_other_versions():
    # 自动 failover 只在同一录音的不同音源间替换；翻唱/伴奏/Live/异歌手版本
    # 不在首选组内：原唱组拿不到地址时不自动落播这些版本。
    tracks = [
        _trk("kw", "晴天", "周杰伦", {"qualities": {"low": {}, "standard": {}}}),  # 首选组
        _trk("kg", "晴天", "周杰伦", {"qualities": {"low": {}, "high": {}}}),       # 同录音另一音源
        _trk("wy", "晴天 (伴奏)", "周杰伦", {"qualities": {"low": {}}}),            # 伴奏版本
        _trk("tx", "晴天", "晚风纯音", {"qualities": {"low": {}, "high": {}}}),    # 异歌手翻唱
    ]
    primary = _primary_candidates(tracks, FakeMgr())
    assert [c.source_name for c in primary] == ["kg", "kw"]
    assert all(c.title == "晴天" and c.artist == "周杰伦" for c in primary)


def test_primary_candidates_empty_and_single():
    assert _primary_candidates([], FakeMgr()) == []
    t = _trk("kw", "晴天", "周杰伦", None)
    assert _primary_candidates([t], FakeMgr()) == [t]


def test_pick_candidates_groups_same_recording_keeps_versions():
    # 同一录音多源合并到首选组并组内择优；伴奏/Live 等不同版本附后保留。
    tracks = [
        _trk("kw", "晴天", "周杰伦", {"qualities": {"low": {}, "standard": {}}}),
        _trk("kg", "晴天", "周杰伦", {"qualities": {"low": {}, "high": {}}}),
        _trk("wy", "晴天 (伴奏)", "周杰伦", {"qualities": {"low": {}}}),
    ]
    cands = _pick_candidates(tracks, FakeMgr())
    assert [c.source_name for c in cands[:2]] == ["kg", "kw"]  # 首选组内音质优先
    assert cands[2].title == "晴天 (伴奏)"                      # 伴奏版本后备保留


def test_pick_candidates_empty():
    assert _pick_candidates([], FakeMgr()) == []


def test_pick_candidates_single():
    t = _trk("kw", "晴天", "周杰伦", None)
    assert _pick_candidates([t], FakeMgr()) == [t]


# ---------- 多特征录音细分（时长/专辑/版本/标识符）----------

def test_primary_excludes_short_preview_by_duration():
    # 同名同歌手：完整版 267.9s 与 45.0s 试听片段时长冲突，不并入同一首选组；
    # 自动 failover 不把试听片段当作完整版替换。
    tracks = [
        _trk("kw", "江南", "林俊杰", {"qualities": {"high": {}}},
             album="第二天堂", duration=267.9),
        _trk("kg", "江南", "林俊杰", {"qualities": {"high": {}}},
             album="第二天堂", duration=45.0),
    ]
    primary = _primary_candidates(tracks, FakeMgr())
    assert len(primary) == 1
    assert primary[0].source_name == "kw"
    assert primary[0].duration_seconds == 267.9


def test_primary_keeps_same_album_duration_multi_source():
    # 同名同歌手、同专辑同时长：不同音源属同一录音，组内择优保留。
    tracks = [
        _trk("kw", "曹操", "林俊杰", {"qualities": {"standard": {}}},
             album="曹操", duration=242.0),
        _trk("kg", "曹操", "林俊杰", {"qualities": {"high": {}}},
             album="曹操", duration=242.0),
    ]
    primary = _primary_candidates(tracks, FakeMgr())
    assert [c.source_name for c in primary] == ["kg", "kw"]


def test_primary_splits_conflicting_album():
    # 同名同歌手但专辑不同 → 不同录音，不并入首选组。
    tracks = [
        _trk("kw", "晴天", "周杰伦", {"qualities": {"high": {}}},
             album="叶惠美", duration=269.0),
        _trk("wy", "晴天", "周杰伦", {"qualities": {"high": {}}},
             album="精选集", duration=269.0),
    ]
    primary = _primary_candidates(tracks, FakeMgr())
    assert len(primary) == 1
    assert primary[0].album == "叶惠美"


# ---------- _kw_bonus ----------

def test_kw_bonus():
    assert _kw_bonus("酷我音乐") == 0
    assert _kw_bonus("kw") == 0
    assert _kw_bonus("kg") == 1
    assert _kw_bonus("开心汽水") == 1
