# -*- coding: utf-8 -*-
"""Phase-2 clarity identification unit tests.

No real network, no real ffprobe, no Qt. Network/ffprobe seams are patched;
the classification, evidence grading, manifest parsing and worker generation
isolation are exercised directly.
"""
import threading
from unittest.mock import patch

import pytest

from app.movie import clarity
from app.movie.clarity_worker import ClarityWorker


# ---- resolution classification ---------------------------------------------

@pytest.mark.parametrize("w,h,label", [
    (3840, 2160, "4K"),
    (2560, 1440, "2K"),
    (1920, 1080, "1080P"),
    (1280, 720, "720P"),
    (854, 480, "480P"),
])
def test_standard_tiers(w, h, label):
    assert clarity.classify_resolution(w, h)[0] == label


def test_widescreen_crop_is_not_misjudged_as_720p():
    # 1920×800 (anamorphic widescreen) keeps the 1080P-class width, not 720P.
    label, note = clarity.classify_resolution(1920, 800)
    assert label == "1080P"
    assert note == "1920×800"


def test_unknown_when_dimensions_missing():
    assert clarity.classify_resolution(None, None) == ("未知", None)
    assert clarity.classify_resolution(0, 0)[0] == "未知"


@pytest.mark.parametrize("w,h,label", [
    (960, 540, "960×540"),   # 540P must not be promoted to 480P
    (640, 360, "640×360"),   # 360P
    (480, 270, "480×270"),   # 270P
    (768, 432, "768×432"),
])
def test_non_standard_sizes_show_actual_dimensions(w, h, label):
    result = clarity.classify_resolution(w, h)
    assert result == (label, None)


def test_true_480_line_stays_480p():
    assert clarity.classify_resolution(640, 480)[0] == "480P"
    assert clarity.classify_resolution(848, 480)[0] == "480P"


# ---- manifest parsing -------------------------------------------------------

MASTER = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720,CODECS="avc1.4d401f",FRAME-RATE=24.000
v6/prog_index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=4500000,RESOLUTION=1920x1080,CODECS="avc1.640028"
v9/prog_index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360,CODECS="avc1.42E01E"
low/prog_index.m3u8
"""


def test_parse_master_variants_absolutizes_uris():
    base = "https://cdn.example.com/demo/master.m3u8"
    parsed = clarity.parse_hls_master(MASTER, base)
    variants = parsed["variants"]
    assert len(variants) == 3
    assert parsed["audio_groups"] == {}
    assert variants[0]["resolution"] == "1280x720"
    assert variants[0]["bandwidth"] == 2000000
    assert variants[0]["uri"] == "https://cdn.example.com/demo/v6/prog_index.m3u8"
    assert variants[1]["codecs"] == "avc1.640028"


def _probe_ok(width=1920, height=1080, codec="h264"):
    return {"ok": True, "duration_s": 10.0, "format_bit_rate": "4000000",
            "video": {"codec": codec, "profile": "High", "width": width,
                      "height": height, "fps": "24/1", "bit_rate": "3500000"},
            "audio": {"codec": "aac", "sample_rate": "44100", "channels": "2",
                      "bit_rate": "128000"}}


def test_master_manifest_options_carry_declared_evidence():
    with patch.object(clarity, "fetch_manifest",
                      return_value={"ok": True, "http": 200, "text": MASTER,
                                    "url": "https://cdn.example.com/demo/master.m3u8"}), \
         patch.object(clarity, "probe_ffprobe", return_value={"ok": False, "error": "x"}):
        report = clarity.probe_media_url("https://cdn.example.com/demo/master.m3u8")
    assert report.status == clarity.STATUS_OK
    assert len(report.options) == 3
    assert all(o.evidence == clarity.EVIDENCE_MANIFEST for o in report.options)
    labels = [o.label for o in report.options]
    assert "720P" in labels and "1080P" in labels


def test_probe_upgrades_evidence_and_confirms_dimensions():
    with patch.object(clarity, "fetch_manifest",
                      return_value={"ok": True, "http": 200, "text": MASTER,
                                    "url": "https://cdn.example.com/demo/master.m3u8"}), \
         patch.object(clarity, "probe_ffprobe", return_value=_probe_ok(1920, 1080)):
        report = clarity.probe_media_url("https://cdn.example.com/demo/master.m3u8")
    probed = [o for o in report.options if o.evidence == clarity.EVIDENCE_PROBE]
    assert probed, "at least one variant should be probed"
    top = report.primary_option()
    assert top.label == "1080P"
    assert (top.width, top.height) == (1920, 1080)


def test_declared_vs_measured_mismatch_is_recorded_not_silently_aligned():
    # Declared 720P, but the actual decoded frame is 1080P: the measured
    # dimensions win, and the declared value is kept in the note.
    with patch.object(clarity, "fetch_manifest",
                      return_value={"ok": True, "http": 200, "text": MASTER,
                                    "url": "https://cdn.example.com/demo/master.m3u8"}), \
         patch.object(clarity, "probe_ffprobe", return_value=_probe_ok(1920, 1080)):
        report = clarity.probe_media_url("https://cdn.example.com/demo/master.m3u8")
    # The probed option that was declared 1280x720 now reports measured 1080P
    # with the declared size retained in the note.
    mismatch = next(o for o in report.options if o.note and "清单 1280×720" in o.note)
    assert (mismatch.width, mismatch.height) == (1920, 1080)
    assert mismatch.label == "1080P"


EXTERNAL_AUDIO_MASTER = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud1",LANGUAGE="en",NAME="English",CHANNELS="2",URI="a1/prog_index.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720,CODECS="avc1.4d401f,mp4a.40.2",AUDIO="aud1"
v6/prog_index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360,CODECS="avc1.42E01E"
low/prog_index.m3u8
"""


def test_external_audio_group_is_parsed():
    base = "https://cdn.example.com/demo/master.m3u8"
    parsed = clarity.parse_hls_master(EXTERNAL_AUDIO_MASTER, base)
    assert parsed["audio_groups"] == {
        "aud1": "https://cdn.example.com/demo/a1/prog_index.m3u8"}
    ext = next(v for v in parsed["variants"] if v["audio_group"] == "aud1")
    assert ext["uri"].endswith("v6/prog_index.m3u8")


def test_external_audio_variant_falls_back_to_master_not_child():
    with patch.object(clarity, "fetch_manifest",
                      return_value={"ok": True, "http": 200, "text": EXTERNAL_AUDIO_MASTER,
                                    "url": "https://cdn.example.com/demo/master.m3u8"}), \
         patch.object(clarity, "probe_ffprobe", return_value={"ok": False, "error": "x"}):
        report = clarity.probe_media_url("https://cdn.example.com/demo/master.m3u8")
    by_label = {o.label: o for o in report.options}
    # The external-audio 720P variant is not offered as a locked standalone
    # quality; it collapses into one master-playback fallback.
    fallback = by_label["源自动选择"]
    assert fallback.uri == "https://cdn.example.com/demo/master.m3u8"
    assert fallback.audio_external is True
    assert fallback.reliable is False
    # The self-contained 360P variant stays selectable from its own playlist.
    inline = next(o for o in report.options if (o.width, o.height) == (640, 360))
    assert inline.uri.endswith("low/prog_index.m3u8")
    assert inline.reliable is True
    assert inline.audio_external is False


MEDIA_PLAYLIST = """#EXTM3U
#EXT-X-VERSION:3
#EXTINF:6.0,
seg0.ts
#EXTINF:6.0,
seg1.ts
#EXT-X-ENDLIST
"""


def test_same_resolution_variants_are_collapsed():
    duplicated = MASTER + """#EXT-X-STREAM-INF:BANDWIDTH=7000000,RESOLUTION=1920x1080,CODECS="avc1.640028"
v10/prog_index.m3u8
"""
    with patch.object(clarity, "fetch_manifest",
                      return_value={"ok": True, "http": 200, "text": duplicated,
                                    "url": "https://cdn.example.com/demo/master.m3u8"}), \
         patch.object(clarity, "probe_ffprobe", return_value={"ok": False, "error": "x"}):
        report = clarity.probe_media_url("https://cdn.example.com/demo/master.m3u8")
    labels = [o.label for o in report.options]
    # The repeated 1080P variants collapse to a single ordinary entry.
    assert labels.count("1080P") == 1
    top = next(o for o in report.options if o.label == "1080P")
    assert top.alt_count >= 1
    assert len(top.bandwidths) >= 2


def test_http_404_is_unavailable_not_unknown():
    with patch.object(clarity, "fetch_manifest",
                      return_value={"ok": True, "http": 404, "text": "<html/>",
                                    "url": "https://cdn.example.com/m/idx.m3u8"}):
        report = clarity.probe_media_url("https://cdn.example.com/m/idx.m3u8")
    assert report.status == clarity.STATUS_UNAVAILABLE
    assert report.options == []


def test_html_error_page_is_unavailable_not_unknown():
    # Origin may answer 200 with an HTML error page; it is not a playable playlist.
    with patch.object(clarity, "fetch_manifest",
                      return_value={"ok": True, "http": 200,
                                    "text": "<!DOCTYPE html><html>Not Found</html>",
                                    "url": "https://cdn.example.com/m/idx.m3u8"}):
        report = clarity.probe_media_url("https://cdn.example.com/m/idx.m3u8")
    assert report.status == clarity.STATUS_UNAVAILABLE
    assert report.error == "not_a_playlist"


def test_single_layer_hls_is_single_quality():
    with patch.object(clarity, "fetch_manifest",
                      return_value={"ok": True, "http": 200, "text": MEDIA_PLAYLIST,
                                    "url": "https://cdn.example.com/m/idx.m3u8"}), \
         patch.object(clarity, "probe_ffprobe", return_value=_probe_ok(1280, 720)):
        report = clarity.probe_media_url("https://cdn.example.com/m/idx.m3u8")
    assert report.status == clarity.STATUS_OK
    assert report.is_single_quality
    assert report.options[0].kind == clarity.KIND_SINGLE
    assert report.options[0].label == "720P"


def test_direct_mp4_probed_as_single_quality():
    with patch.object(clarity, "probe_ffprobe", return_value=_probe_ok(1920, 800)):
        report = clarity.probe_media_url("https://cdn.example.com/movie.mp4")
    assert report.status == clarity.STATUS_OK
    assert report.is_single_quality
    assert report.options[0].evidence == clarity.EVIDENCE_PROBE
    assert report.options[0].label == "1080P"  # widescreen crop kept by width


# ---- failure / unknown evidence --------------------------------------------

def test_unreachable_playlist_is_unavailable():
    with patch.object(clarity, "fetch_manifest",
                      return_value={"ok": False, "error": "HTTPError"}):
        report = clarity.probe_media_url("https://cdn.example.com/m/idx.m3u8")
    assert report.status == clarity.STATUS_UNAVAILABLE
    assert report.options == []


def test_probe_failure_yields_unknown_but_playable_option():
    with patch.object(clarity, "probe_ffprobe",
                      return_value={"ok": False, "error": "timeout"}):
        report = clarity.probe_media_url("https://cdn.example.com/movie.mp4")
    assert report.status == clarity.STATUS_UNKNOWN
    assert len(report.options) == 1
    assert report.options[0].label == "未知"
    assert report.options[0].evidence == clarity.EVIDENCE_UNKNOWN
    # The unknown option still carries the address for a normal attempt.
    assert report.options[0].uri == "https://cdn.example.com/movie.mp4"


def test_resolution_is_not_inferred_from_filename():
    # A file name advertising 1080p must not set the tier when neither the
    # manifest nor ffprobe confirms dimensions.
    with patch.object(clarity, "probe_ffprobe",
                      return_value={"ok": True, "duration_s": 5.0,
                                    "video": {"codec": "h264", "width": None,
                                              "height": None, "bit_rate": None},
                                    "audio": {}}):
        report = clarity.probe_media_url("https://cdn.example.com/film.1080p.mp4")
    assert report.options[0].label == "未知"


# ---- worker generation isolation --------------------------------------------

def test_worker_discards_stale_generation():
    import time
    entered_first = threading.Event()
    release_first = threading.Event()
    results = []

    def slow_probe(url, **kwargs):
        if url == "first":
            entered_first.set()
            release_first.wait(1.0)
        return clarity.ClarityReport(source_url=url, status=clarity.STATUS_OK)

    worker = ClarityWorker(probe_fn=slow_probe)
    worker.request("first", lambda gen, r: results.append(r.source_url))
    assert entered_first.wait(1.0)
    # A second request supersedes the first: the old in-flight probe must not
    # publish its result once it finishes.
    worker.request("second", lambda gen, r: results.append(r.source_url))
    release_first.set()

    deadline = time.monotonic() + 1
    while time.monotonic() < deadline and "second" not in results:
        time.sleep(.01)
    assert results == ["second"]


def test_worker_cancel_invalidates_inflight_probe():
    entered = threading.Event()
    release = threading.Event()
    results = []

    def probe(url, **kwargs):
        entered.set()
        release.wait(1.0)
        return clarity.ClarityReport(source_url=url)

    worker = ClarityWorker(probe_fn=probe)
    worker.request("x", lambda gen, r: results.append(r.source_url))
    assert entered.wait(1.0)
    worker.cancel()
    release.set()
    assert results == []
