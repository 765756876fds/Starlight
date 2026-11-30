# -*- coding: utf-8 -*-
"""独立歌词源：TTML 解析、分级择优、元数据匹配与客户端兜底测试。"""
from unittest.mock import MagicMock, patch

import pytest

from app.music.lyrics import (
    LyricDocument, WordCue, lyric_grade, lyric_score, parse_document, parse_ttml,
)
from app.music.online import lyric_sources

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clear_lyric_cache():
    lyric_sources._amll_cache.clear()
    lyric_sources._lrclib_cache.clear()
    lyric_sources._lrcapi_cache.clear()
    lyric_sources._search_cache.clear()
    yield


_TTML_SAMPLE = """
<tt xmlns="http://www.w3.org/ns/ttml" xmlns:itunes="http://music.apple.com/lyric-ttml-internal">
<head><metadata/></head>
<body dur="00:05.00"><div begin="00:01.00" end="00:05.00">
<p begin="00:01.00" end="00:03.00" itunes:key="L1">
<span begin="00:01.00" end="00:01.50">故</span>
<span begin="00:01.50" end="00:02.00">事</span>
</p>
<p begin="00:03.00" end="00:05.00" itunes:key="L2">
<span begin="00:03.00" end="00:03.60">从</span>
<span class="translation" begin="00:03.00" end="00:03.60">translation</span>
</p>
</div></body></tt>
"""


def test_parse_ttml_lines_and_word_cues():
    doc = parse_ttml(_TTML_SAMPLE)
    assert doc.lines == [(1.0, "故事"), (3.0, "从")]
    first, second = doc.words[0]
    assert (first.first, first.last, first.start, first.end) == (0, 1, 1.0, 1.5)
    assert (second.first, second.last, second.start, second.end) == (1, 2, 1.5, 2.0)
    # 翻译注释 span 不并入正文
    assert "translation" not in doc.lines[1][1]


def test_parse_ttml_bad_xml_returns_empty():
    assert parse_ttml("not xml <<<").lines == []
    assert parse_ttml(None).words == {}


def test_grade_and_score_ordering():
    word_doc = LyricDocument([(1.0, "星光")],
                            {0: (WordCue(0, 1, 1.1, 1.5),)})
    line_doc = parse_document("[00:01.00]星光")
    plain_doc = parse_document("夜里有光")
    assert lyric_grade(word_doc) == 2
    assert lyric_grade(line_doc) == 1
    assert lyric_grade(plain_doc) == 0
    assert lyric_score(word_doc) > lyric_score(line_doc) > lyric_score(plain_doc)


def test_pick_best_prefers_word_level():
    word_doc = LyricDocument([(1.0, "星光")],
                             {0: (WordCue(0, 1, 1.1, 1.5),)})
    line_doc = parse_document("[00:01.00]星光")
    assert lyric_sources.pick_best([line_doc, word_doc]) is word_doc
    assert lyric_sources.pick_best([]) is None


def test_pick_best_verified_beats_unverified_fallback():
    """已验证版本源优先；未验证兜底（LrcApi）不能仅凭行数更多替换准确版本。"""
    verified = parse_document("[00:01.00]晴天")
    fallback = parse_document("[00:01.00]晴\n[00:04.00]天\n[00:07.00]周杰伦")
    # 兜底覆盖度更高，但已验证源仍被选中
    assert lyric_sources.pick_best([("lrclib", verified), ("lrcapi", fallback)]) is verified
    # 无已验证源时才采用兜底
    assert lyric_sources.pick_best([("lrcapi", fallback)]) is fallback


def test_meta_match_title_and_artist():
    assert lyric_sources._meta_matches("晴天", "周杰伦", ["晴天"], ["周杰伦"])
    # 双向包含容错专辑后缀/译名
    assert lyric_sources._meta_matches("ME!", "Taylor Swift", ["ME! (feat. ...)"],
                                       ["Taylor Swift"])
    # 异歌手 → 拒绝
    assert not lyric_sources._meta_matches("晴天", "周杰伦", ["晴天"], ["林俊杰"])


def _mock_response(payload, status=200):
    resp = MagicMock()
    resp.status_code = status
    resp.json.return_value = payload
    return resp


def test_fetch_amll_search_then_get_parses_ttml():
    search_body = {"status": 200, "data": {"items": [{
        "id": 123, "musicNames": ["晴天"], "artistNames": ["周杰伦"],
        "albumNames": ["叶惠美"]}]}}
    get_body = {"status": 200, "data": {"id": 123, "format": "ttml",
                                        "lyrics": _TTML_SAMPLE}}

    def fake_get(url, params=None, headers=None, timeout=None):
        if "/search" in url:
            return _mock_response(search_body)
        return _mock_response(get_body)

    with patch.object(lyric_sources.requests, "get", side_effect=fake_get):
        doc = lyric_sources.fetch_amll("晴天", "周杰伦", "叶惠美")
    assert doc is not None
    assert lyric_grade(doc) == 2
    assert doc.lines[0] == (1.0, "故事")


def test_fetch_amll_rejects_mismatched_recording():
    search_body = {"status": 200, "data": {"items": [{
        "id": 123, "musicNames": ["晴天"], "artistNames": ["林俊杰"]}]}}
    with patch.object(lyric_sources.requests, "get",
                      return_value=_mock_response(search_body)):
        assert lyric_sources.fetch_amll("晴天", "周杰伦", "") is None


def test_fetch_lrclib_prefers_synced_falls_back_to_plain():
    body = {"id": 9, "track_name": "晴天", "artist_name": "周杰伦",
            "syncedLyrics": "[00:01.00]故事的小黄花", "plainLyrics": "夜里有光"}

    def fake_get(url, params=None, headers=None, timeout=None):
        return _mock_response(body)

    with patch.object(lyric_sources.requests, "get", side_effect=fake_get):
        doc = lyric_sources.fetch_lrclib("晴天", "周杰伦", "叶惠美")
    assert doc is not None
    assert doc.lines == [(1.0, "故事的小黄花")]


def test_fetch_lrclib_mismatch_returns_none():
    body = {"id": 9, "track_name": "晴天", "artist_name": "林俊杰"}
    with patch.object(lyric_sources.requests, "get",
                      return_value=_mock_response(body)):
        assert lyric_sources.fetch_lrclib("晴天", "周杰伦", "") is None


def _text_response(text, status=200):
    resp = MagicMock()
    resp.status_code = status
    resp.text = text
    return resp


def test_fetch_lrcapi_parses_line_lrc():
    body = "[Verse]\n[00:36.934]風到這裡就是黏\n[00:40.501]黏住過客的思念"

    def fake_get(url, params=None, headers=None, timeout=None):
        return _text_response(body)

    with patch.object(lyric_sources.requests, "get", side_effect=fake_get):
        doc = lyric_sources.fetch_lrcapi("江南", "林俊杰", "")
    assert doc is not None
    assert doc.lines == [(36.934, "風到這裡就是黏"), (40.501, "黏住過客的思念")]


def test_fetch_lrcapi_empty_returns_none():
    with patch.object(lyric_sources.requests, "get",
                      return_value=_text_response("   ")):
        assert lyric_sources.fetch_lrcapi("晴天", "周杰伦", "") is None
