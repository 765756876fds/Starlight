# -*- coding: utf-8 -*-
"""Phase-2 controller wiring tests for clarity probe, quality selection and
post-playback resolution verification.

Reuses the FakeMpv / ExitStack harness from test_movie_playback. No real mpv,
no network, no QApplication.
"""
from contextlib import ExitStack
from unittest.mock import patch, Mock

import pytest

from app.movie import clarity
from tests.unit.test_movie_playback import (
    FakeMpv, make_controller, _make_config, ITEM_SINGLE,
)


class FakeClarityWorker:
    """Records probe requests and lets the test drive the callback directly."""

    def __init__(self):
        self.requests = []
        self.cancelled = False

    def request(self, url, on_result, *, ffprobe_path=None):
        self.requests.append((url, on_result))
        return len(self.requests)

    def cancel(self):
        self.cancelled = True


@pytest.fixture
def env():
    with ExitStack() as stack:
        yield stack


def _make_mc(env, tmp_path):
    fake = FakeMpv(running=True)
    mc, _, _ = make_controller(env, fake, _make_config(tmp_path))
    return mc, fake


def test_probe_clarity_stores_report_under_candidate_key(env, tmp_path):
    mc, _ = _make_mc(env, tmp_path)
    worker = FakeClarityWorker()
    mc._clarity_worker = worker

    mc.probe_clarity(ITEM_SINGLE, None)
    assert len(worker.requests) == 1
    url, on_result = worker.requests[0]
    assert url  # episode/first url resolved

    report = clarity.ClarityReport(source_url=url, status=clarity.STATUS_OK)
    on_result(1, report)
    assert mc.clarity_report(ITEM_SINGLE, None) is report


def test_stale_report_for_other_candidate_is_hidden(env, tmp_path):
    mc, _ = _make_mc(env, tmp_path)
    worker = FakeClarityWorker()
    mc._clarity_worker = worker
    mc.probe_clarity(ITEM_SINGLE, None)
    _, on_result = worker.requests[0]
    on_result(1, clarity.ClarityReport(source_url="x", status=clarity.STATUS_OK))

    other = dict(ITEM_SINGLE, vod_id="other", first_url="http://example.com/other")
    # A probe for a different candidate has not populated this key.
    assert mc.clarity_report(other, None) is None


def test_stale_callback_does_not_overwrite_new_candidate(env, tmp_path):
    mc, _ = _make_mc(env, tmp_path)
    worker = FakeClarityWorker()
    mc._clarity_worker = worker
    mc.probe_clarity(ITEM_SINGLE, None)
    _, cb_a = worker.requests[0]
    other = dict(ITEM_SINGLE, vod_id="other", first_url="http://example.com/other")
    mc.probe_clarity(other, None)
    _, cb_b = worker.requests[1]

    rep_b = clarity.ClarityReport(source_url="b")
    cb_b(2, rep_b)
    # Stale A callback finishes last after the user already switched to B.
    rep_a = clarity.ClarityReport(source_url="a")
    cb_a(1, rep_a)

    assert mc.clarity_report(other, None) is rep_b
    assert mc.clarity_report(ITEM_SINGLE, None) is None


def test_cancel_clarity_clears_state_and_cancels_worker(env, tmp_path):
    mc, _ = _make_mc(env, tmp_path)
    worker = FakeClarityWorker()
    mc._clarity_worker = worker
    mc.probe_clarity(ITEM_SINGLE, None)
    _, on_result = worker.requests[0]
    on_result(1, clarity.ClarityReport(source_url="x"))

    mc.cancel_clarity()
    assert worker.cancelled is True
    assert mc.clarity_report(ITEM_SINGLE, None) is None
    assert mc._clarity["report"] is None


def test_play_uses_selected_rendition_uri(env, tmp_path):
    mc, fake = _make_mc(env, tmp_path)
    worker = FakeClarityWorker()
    mc._clarity_worker = worker
    option = clarity.QualityOption(
        label="1080P", width=1920, height=1080,
        uri="http://example.com/variant-1080.m3u8",
        evidence=clarity.EVIDENCE_PROBE)

    ok = mc.play(ITEM_SINGLE, quality_uri=option.uri, quality_option=option)

    assert ok
    loads = [c for c in fake.calls if c[0] == "loadfile"]
    assert loads and loads[0][1] == option.uri
    assert mc._clarity["option"] is option
    # Background probe was started after the session transition completed.
    assert len(worker.requests) == 1


def test_same_source_switch_keeps_position_and_pause(env, tmp_path):
    mc, fake = _make_mc(env, tmp_path)
    worker = FakeClarityWorker()
    mc._clarity_worker = worker
    # Establish the current session first.
    assert mc.play(ITEM_SINGLE) is True
    # Pretend playback is at 12.5s and currently paused.
    fake.get_live_playback_time = lambda: 12.5
    fake._properties["pause"] = True

    option = clarity.QualityOption(
        label="720P", width=1280, height=720,
        uri="http://example.com/variant-720.m3u8",
        evidence=clarity.EVIDENCE_PROBE)
    ok = mc.play(ITEM_SINGLE, quality_uri=option.uri, quality_option=option)

    assert ok
    loads = [c for c in fake.calls if c[0] == "loadfile"]
    assert loads[-1][1] == option.uri
    # Position is preserved for the post-load seek-back; pause is kept.
    pending = mc._resume_pending
    assert pending is not None and abs(pending[2] - 12.5) < 1e-6
    assert fake._properties["pause"] is True


def test_fresh_load_does_not_reuse_stale_position(env, tmp_path):
    mc, fake = _make_mc(env, tmp_path)
    worker = FakeClarityWorker()
    mc._clarity_worker = worker
    # No prior session: a normal load must not invent a resume position.
    mc._resume_pending = None
    ok = mc.play(ITEM_SINGLE)
    assert ok
    assert mc._resume_pending is None


def test_verify_played_quality_matches_measured_dimensions(env, tmp_path):
    mc, _ = _make_mc(env, tmp_path)
    option = clarity.QualityOption(label="720P", width=1280, height=720,
                                   uri="http://example.com/720.m3u8")
    mc._telemetry = Mock()
    mc._telemetry.snapshot.return_value = {
        "media": {"video_width": 1280, "video_height": 720}}

    result = mc.verify_played_quality(option)
    assert result["matched"] is True
    assert result["actual"] == (1280, 720)


def test_verify_played_quality_flags_mismatch_honestly(env, tmp_path):
    # Chose 1080P but playback measured 720P: must not be relabelled 1080P.
    mc, _ = _make_mc(env, tmp_path)
    option = clarity.QualityOption(label="1080P", width=1920, height=1080,
                                   uri="http://example.com/1080.m3u8")
    mc._telemetry = Mock()
    mc._telemetry.snapshot.return_value = {
        "media": {"video_width": 1280, "video_height": 720}}

    result = mc.verify_played_quality(option)
    assert result["matched"] is False
    assert result["actual"] == (1280, 720)
    assert result["selected"] == "1080P"


def test_verify_played_quality_unknown_without_telemetry(env, tmp_path):
    mc, fake = _make_mc(env, tmp_path)
    # No live video-params read available either: stay honestly unknown.
    fake.get_video_params = lambda: {}
    option = clarity.QualityOption(label="1080P", width=1920, height=1080)
    mc._telemetry = None

    result = mc.verify_played_quality(option)
    assert result["matched"] is None
    assert result["actual"] is None


def test_verify_rejects_unknown_string_and_falls_back_to_live_read(env, tmp_path):
    mc, fake = _make_mc(env, tmp_path)
    fake.get_video_params = lambda: {"w": 1280, "h": 720}
    option = clarity.QualityOption(label="720P", width=1280, height=720,
                                   uri="http://example.com/720.m3u8")
    mc._telemetry = Mock()
    mc._telemetry.snapshot.return_value = {
        "media": {"video_width": "unknown", "video_height": "unknown"}}

    result = mc.verify_played_quality(option)
    # The "unknown" string must not be treated as a real size; the live
    # video-params read supplies the actual dimensions instead.
    assert result["actual"] == (1280, 720)
    assert result["source"] == "live"
    assert result["matched"] is True


def test_verify_reads_live_when_diagnostics_are_off(env, tmp_path):
    mc, fake = _make_mc(env, tmp_path)
    fake.get_video_params = lambda: {"w": 1920, "h": 1080}
    option = clarity.QualityOption(label="1080P", width=1920, height=1080,
                                   uri="http://example.com/1080.m3u8")
    # Telemetry monitor was never attached (diagnostics off); verification
    # still reads MPV properties directly without starting a second monitor.
    mc._telemetry = None

    result = mc.verify_played_quality(option)
    assert result["actual"] == (1920, 1080)
    assert result["source"] == "live"
    assert result["matched"] is True
