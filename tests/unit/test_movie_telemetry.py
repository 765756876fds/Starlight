# -*- coding: utf-8 -*-
"""Movie playback telemetry unit tests (phase 1).

Covers the state machine, media/unknown handling, byte-vs-bit units, the
read-only IPC batch reader, monitor lifecycle/generation isolation/failure
isolation, and controller wiring. No real mpv, no QApplication, no network.
"""
import json
import threading
import time
from unittest.mock import MagicMock, Mock, patch

import pytest

from app.movie.playback_telemetry import (
    TelemetryMonitor, derive_state, read_telemetry_sample, _media_info,
    READ_PROPS, UNKNOWN,
)


# ---- state machine ---------------------------------------------------------

def props(**kw):
    base = {key: None for key in READ_PROPS}
    base.update(kw)
    return base


def ev(**kw):
    return {"file_loaded": None, "playback_restart": None,
            "end_file_reason": None, **kw}


@pytest.mark.parametrize("events,expected", [
    (ev(end_file_reason="error"), "error"),
    (ev(end_file_reason="eof"), "ended"),
    (ev(end_file_reason="stop"), "ended"),
    (ev(end_file_reason="quit"), "ended"),
])
def test_end_file_reason_maps_to_ended_or_error(events, expected):
    assert derive_state(props(), events) == expected


def test_eof_reached_is_ended():
    assert derive_state(props(**{"eof-reached": True}), ev()) == "ended"


def test_end_file_outranks_stale_restart_evidence():
    # An end-file means the old title left; a leftover restart must not
    # qualify the gap after it as playing.
    events = ev(end_file_reason="stop", playback_restart=1.0)
    assert derive_state(props(), events) == "ended"


def test_new_file_load_resets_ended():
    events = ev(file_loaded=1.0, end_file_reason="eof")
    assert derive_state(props(**{"idle-active": False}), events) != "ended"


def test_paused_for_cache_outranks_user_pause():
    p = props(**{"pause": True, "paused-for-cache": True})
    assert derive_state(p, ev()) == "paused_for_cache"


def test_paused_when_user_paused():
    assert derive_state(props(**{"pause": True, "paused-for-cache": False}), ev()) == "paused"


def test_idle_when_idle_active():
    assert derive_state(props(**{"idle-active": True}), ev()) == "idle"


def test_playing_on_restart_event():
    assert derive_state(props(), ev(playback_restart=1.0)) == "playing"


def test_playing_on_advancing_position():
    p = props(**{"time-pos": 5.0, "core-idle": False})
    assert derive_state(p, ev()) == "playing"


def test_loading_after_file_loaded_before_restart():
    assert derive_state(props(), ev(file_loaded=1.0)) == "loading"


def test_unknown_when_no_evidence():
    assert derive_state(props(), ev()) == "unknown"


def test_accepted_loadfile_is_not_playing():
    # loadfile acceptance must not be reported as playback without restart/position.
    assert derive_state(props(), ev(file_loaded=0.5)) == "loading"


# ---- media info / units / unknown -----------------------------------------

def test_media_info_reads_real_video_params():
    p = props(**{
        "video-params": {"w": 1280, "h": 720, "codec": "h264"},
        "video-bitrate": 3_000_000,
        "audio-codec-name": "aac", "audio-samplerate": 48000,
        "audio-bitrate": 128_000, "current-ao": "wasapi",
    })
    info = _media_info(p)
    assert info["video_width"] == 1280 and info["video_height"] == 720
    assert info["video_codec"] == "h264"
    assert info["video_bitrate_bps"] == 3_000_000
    assert info["audio_codec"] == "aac"
    assert info["audio_samplerate"] == 48000
    assert info["audio_bitrate_bps"] == 128_000


def test_unsupported_media_properties_stay_unknown():
    info = _media_info(props())
    assert info["video_width"] == UNKNOWN and info["video_height"] == UNKNOWN
    assert info["video_codec"] == UNKNOWN and info["audio_codec"] == UNKNOWN
    assert info["video_bitrate_bps"] is None and info["audio_bitrate_bps"] is None
    assert info["audio_samplerate"] is None and info["current_ao"] == UNKNOWN


def test_codec_falls_back_to_selected_track_list():
    p = props(**{
        "video-params": {"w": 1920, "h": 1080},  # video-params carries no codec key
        "track-list": [
            {"type": "video", "selected": True, "codec": "h264"},
            {"type": "audio", "selected": True, "codec": "aac"},
        ],
    })
    info = _media_info(p)
    assert info["video_codec"] == "h264"
    assert info["audio_codec"] == "aac"


def test_zero_samplerate_is_unknown():
    info = _media_info(props(**{"audio-samplerate": 0}))
    assert info["audio_samplerate"] is None


def test_bitrate_rejects_non_finite_and_non_positive():
    info = _media_info(props(**{"video-bitrate": float("nan"), "audio-bitrate": 0}))
    assert info["video_bitrate_bps"] is None and info["audio_bitrate_bps"] is None


def test_cache_speed_byte_and_bit_units_are_separate():
    monitor = TelemetryMonitor(interval=.01)
    sample = monitor._build_snapshot(
        props(**{"cache-speed": 2048.0}), time.monotonic(),
        ("pipe", 1, lambda: True, "unknown", None, None))
    buf = sample["buffer"]
    assert buf["cache_speed_Bps"] == 2048.0
    assert buf["cache_speed_KBps"] == 2.0  # KiB/s, not kbps
    assert "KBps" in sample["units_note"] and "bps" in sample["units_note"]


# ---- read-only IPC batch reader -------------------------------------------

def fake_pipe(payload):
    pipe = MagicMock()
    pipe.__enter__.return_value = pipe
    remaining = [payload]

    def available(_handle, _buf, _size, _read, count, _left):
        count._obj.value = len(remaining[0])
        return True

    def read(size):
        chunk, remaining[0] = remaining[0][:size], remaining[0][size:]
        return chunk

    pipe.read.side_effect = read
    return pipe, Mock(PeekNamedPipe=Mock(side_effect=available))


def test_reader_batch_reads_success_and_missing_properties():
    props_order = ["pause", "time-pos", "video-bitrate"]
    data = {"pause": True, "time-pos": 3.0, "video-bitrate": None}
    payload = b"".join((json.dumps({
        "request_id": i,
        "error": "success" if value is not None else "property not found",
        "data": value,
    }) + "\n").encode() for i, value in enumerate(
        [data[k] for k in props_order], 1))
    pipe, kernel = fake_pipe(payload)
    with patch("builtins.open", return_value=pipe), patch(
            "ctypes.WinDLL", return_value=kernel), patch(
            "msvcrt.get_osfhandle", return_value=123):
        result = read_telemetry_sample("isolated", props=props_order, timeout=.04)
    assert result["pause"] is True
    assert result["time-pos"] == 3.0
    assert result["video-bitrate"] is None
    commands = [json.loads(line)["command"] for line in pipe.write.call_args.args[0].splitlines()]
    assert all(command[0] == "get_property" for command in commands)


def test_missing_pipe_returns_no_valid_response():
    start = time.monotonic()
    result = read_telemetry_sample(r"\\.\pipe\missing_telemetry_test_pipe", timeout=.2)
    # A missing/broken pipe yields None (no proven IPC round-trip), not a dict.
    assert result is None
    assert time.monotonic() - start < 1


def test_all_error_responses_yield_no_valid_response():
    props_order = ["pause", "time-pos"]
    payload = b"".join((json.dumps({
        "request_id": i, "error": "property not found", "data": None,
    }) + "\n").encode() for i in (1, 2))
    pipe, kernel = fake_pipe(payload)
    with patch("builtins.open", return_value=pipe), patch(
            "ctypes.WinDLL", return_value=kernel), patch(
            "msvcrt.get_osfhandle", return_value=123):
        result = read_telemetry_sample("isolated", props=props_order, timeout=.04)
    # No success reply -> communication is not proven working.
    assert result is None


# ---- monitor lifecycle / isolation ----------------------------------------

def fixed_reader(**kw):
    def reader(_pipe):
        return props(**kw)
    return reader


def wait_snapshot(monitor, timeout=1.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snap = monitor.snapshot()
        if snap["updated_at"] is not None:
            return snap
        time.sleep(.01)
    return monitor.snapshot()


def test_monitor_reports_playing_and_does_not_call_commands():
    monitor = TelemetryMonitor(reader=fixed_reader(
        **{"pause": False, "paused-for-cache": False, "core-idle": False,
           "time-pos": 2.0, "idle-active": False}), interval=.01)
    monitor._events = {"playback_restart": 1.0}
    monitor.start("pipe", 1, lambda: True)
    try:
        snap = wait_snapshot(monitor)
        assert snap["state"] == "playing"
        assert snap["available"] is True
        assert snap["generation"] == 1
    finally:
        monitor.close()
        monitor._thread.join(1)
    assert not monitor._thread.is_alive()


def test_monitor_paused_and_cache_pause_states():
    monitor = TelemetryMonitor(reader=fixed_reader(
        **{"pause": True, "paused-for-cache": False}), interval=.01)
    monitor.start("pipe", 1, lambda: True)
    try:
        assert wait_snapshot(monitor)["state"] == "paused"
    finally:
        monitor.close()
        monitor._thread.join(1)

    monitor2 = TelemetryMonitor(reader=fixed_reader(
        **{"paused-for-cache": True, "pause": False}), interval=.01)
    monitor2.start("pipe", 2, lambda: True)
    try:
        assert wait_snapshot(monitor2)["state"] == "paused_for_cache"
    finally:
        monitor2.close()
        monitor2._thread.join(1)


def test_monitor_ended_and_error_states_from_events():
    # EOF reached via property -> ended without relying on a prior event record.
    monitor = TelemetryMonitor(reader=fixed_reader(**{"eof-reached": True}), interval=.01)
    monitor.start("pipe", 1, lambda: True)
    try:
        assert wait_snapshot(monitor)["state"] == "ended"
    finally:
        monitor.close()
        monitor._thread.join(1)

    monitor2 = TelemetryMonitor(reader=fixed_reader(), interval=.01)
    monitor2.start("pipe", 2, lambda: True)
    wait_snapshot(monitor2)  # let the first session reset settle
    monitor2._events = {"end_file_reason": "error"}
    try:
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline and monitor2.snapshot()["state"] != "error":
            time.sleep(.01)
        snap = monitor2.snapshot()
        assert snap["state"] == "error"
        assert snap["quality"]["failure_reason"] == "error"
    finally:
        monitor2.close()
        monitor2._thread.join(1)


def test_process_exit_marks_unavailable_without_crash():
    alive = threading.Event()
    alive.set()
    monitor = TelemetryMonitor(reader=fixed_reader(**{"time-pos": 1.0}), interval=.01)
    monitor.start("pipe", 1, lambda: alive.is_set())
    wait_snapshot(monitor)
    alive.clear()  # process exited
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline and monitor.snapshot()["available"] is True:
        time.sleep(.01)
    monitor.close()
    monitor._thread.join(1)
    snap = monitor.snapshot()
    assert snap["available"] is False or snap["state"] == "unknown"
    assert not monitor._thread.is_alive()


def test_generation_replacement_discards_old_session():
    calls = []

    def reader(pipe):
        calls.append(pipe)
        return fixed_reader(**{"time-pos": 1.0, "core-idle": False})(pipe)

    monitor = TelemetryMonitor(reader=reader, interval=.01)
    monitor.start("old", 1, lambda: True)
    time.sleep(.03)
    monitor.start("new", 2, lambda: True)
    try:
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline and monitor.snapshot()["generation"] != 2:
            time.sleep(.01)
        assert monitor.snapshot()["generation"] == 2
        assert "new" in calls
    finally:
        monitor.close()
        monitor._thread.join(1)


def test_reader_exception_isolated_and_thread_released():
    monitor = TelemetryMonitor(reader=Mock(side_effect=RuntimeError("boom")), interval=.01)
    monitor.start("pipe", 1, lambda: True)
    time.sleep(.05)
    monitor.close()
    monitor._thread.join(1)
    assert not monitor._thread.is_alive()


def test_on_snapshot_exception_does_not_escape():
    def bad_callback(_snap):
        raise RuntimeError("callback boom")

    monitor = TelemetryMonitor(reader=fixed_reader(**{"time-pos": 1.0}), interval=.01)
    monitor.start("pipe", 1, lambda: True, on_snapshot=bad_callback)
    try:
        assert wait_snapshot(monitor)["state"] in ("playing", "unknown")
    finally:
        monitor.close()
        monitor._thread.join(1)


def test_close_clears_snapshot_to_idle():
    monitor = TelemetryMonitor(reader=fixed_reader(**{"time-pos": 1.0}), interval=.01)
    monitor.start("pipe", 1, lambda: True)
    wait_snapshot(monitor)
    monitor.close()
    monitor._thread.join(1)
    snap = monitor.snapshot()
    assert snap["available"] is False
    assert snap["state"] == "unknown"
    assert not monitor._thread.is_alive()


def test_exception_clears_previous_healthy_snapshot():
    calls = {"n": 0}

    def reader(_pipe):
        calls["n"] += 1
        if calls["n"] == 1:
            return props(**{"time-pos": 2.0, "core-idle": False})
        raise RuntimeError("boom after a healthy frame")

    monitor = TelemetryMonitor(reader=reader, interval=.01)
    monitor.start("pipe", 1, lambda: True)
    try:
        snap = wait_snapshot(monitor)
        assert snap["available"] is True and snap["state"] == "playing"
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline and monitor.snapshot()["available"]:
            time.sleep(.01)
        snap = monitor.snapshot()
        assert snap["available"] is False and snap["state"] == "unknown"
    finally:
        monitor.close()
        monitor._thread.join(1)
    assert not monitor._thread.is_alive()


def test_current_false_after_read_discards_sample():
    alive = threading.Event()
    alive.set()
    monitor = TelemetryMonitor(
        reader=fixed_reader(**{"time-pos": 2.0, "core-idle": False}), interval=.01)
    monitor.start("pipe", 1, lambda: alive.is_set())
    try:
        snap = wait_snapshot(monitor)
        assert snap["state"] == "playing"
        alive.clear()  # external generation/index/process changed; job not replaced
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline and monitor.snapshot()["available"]:
            time.sleep(.01)
        snap = monitor.snapshot()
        assert snap["available"] is False and snap["state"] == "unknown"
    finally:
        monitor.close()
        monitor._thread.join(1)


def test_suspend_clears_snapshot_to_idle():
    monitor = TelemetryMonitor(reader=fixed_reader(**{"time-pos": 2.0}), interval=.01)
    monitor.start("pipe", 1, lambda: True)
    try:
        assert wait_snapshot(monitor)["available"] is True
        monitor.interrupt(suspend=True)
        snap = monitor.snapshot()
        assert snap["available"] is False and snap["state"] == "unknown"
    finally:
        monitor.close()
        monitor._thread.join(1)


def test_new_session_hides_previous_until_first_valid_sample():
    enter_new = threading.Event()

    def reader(pipe):
        if pipe == "old":
            return props(**{"time-pos": 1.0, "core-idle": False})
        enter_new.wait(1.0)
        return props(**{"time-pos": 9.0, "core-idle": False})

    monitor = TelemetryMonitor(reader=reader, interval=.01)
    monitor.start("old", 1, lambda: True)
    try:
        assert wait_snapshot(monitor)["generation"] == 1
        monitor.start("new", 2, lambda: True)
        # Before the new session's first valid sample, the old movie's healthy
        # frame must not be exposed.
        snap = monitor.snapshot()
        assert snap["generation"] is None and snap["available"] is False
        enter_new.set()
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline and monitor.snapshot()["generation"] != 2:
            time.sleep(.01)
        assert monitor.snapshot()["generation"] == 2
    finally:
        monitor.close()
        monitor._thread.join(1)


def test_reader_none_marks_snapshot_unavailable():
    monitor = TelemetryMonitor(reader=Mock(return_value=None), interval=.01)
    monitor.start("pipe", 1, lambda: True)
    try:
        snap = wait_snapshot(monitor)
        assert snap["available"] is False
        assert snap["state"] == "unknown"
    finally:
        monitor.close()
        monitor._thread.join(1)


def test_old_session_reader_switch_does_not_publish_stale_snapshot():
    # Regression: while the old session's reader is blocked, a new session
    # replaces the job. The stale old-generation result must not be published
    # or handed to a callback after the reader returns.
    enter_old = threading.Event()
    release_old = threading.Event()
    old_return = props(**{"time-pos": 1.0, "core-idle": False})
    new_return = props(**{"time-pos": 9.0, "core-idle": False})
    published = []

    def reader(pipe):
        if pipe == "old":
            enter_old.set()
            release_old.wait(1.0)
            return old_return
        return new_return

    def on_snapshot(snap):
        published.append(snap["generation"])

    monitor = TelemetryMonitor(reader=reader, interval=.01)
    monitor.start("old", 1, lambda: True, on_snapshot=on_snapshot)
    assert enter_old.wait(1.0)
    monitor.start("new", 2, lambda: True, on_snapshot=on_snapshot)
    release_old.set()
    try:
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline and monitor.snapshot()["generation"] != 2:
            time.sleep(.01)
        snap = monitor.snapshot()
        assert snap["generation"] == 2
        assert snap["position"]["time_pos"] == 9.0
        # The old generation snapshot was never published to the callback.
        assert 1 not in published
    finally:
        monitor.close()
        monitor._thread.join(1)


def test_drop_increments_and_buffer_exhaustion_count():
    frames = [
        props(**{"decoder-frame-drop-count": 0, "frame-drop-count": 0,
                 "time-pos": 1.0, "paused-for-cache": False}),
        props(**{"decoder-frame-drop-count": 3, "frame-drop-count": 2,
                 "time-pos": 2.0, "paused-for-cache": True}),
        props(**{"decoder-frame-drop-count": 5, "frame-drop-count": 3,
                 "time-pos": 2.5, "paused-for-cache": False}),
    ]
    state = {"i": 0}

    def reader(_pipe):
        frame = frames[min(state["i"], len(frames) - 1)]
        state["i"] += 1
        return frame

    monitor = TelemetryMonitor(reader=reader, interval=.01)
    monitor.start("pipe", 1, lambda: True)
    try:
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline and state["i"] < len(frames):
            time.sleep(.01)
        snap = monitor.snapshot()
        assert snap["quality"]["decoder_frame_drops"] == 5
        assert snap["quality"]["render_frame_drops"] == 3
        assert snap["quality"]["buffer_exhaustion_count"] >= 1
    finally:
        monitor.close()
        monitor._thread.join(1)


def test_snapshot_never_stores_sensitive_url_or_token():
    secret = "https://name:secret@example.invalid/video?token=abc&sign=xyz"
    monitor = TelemetryMonitor(reader=fixed_reader(), interval=.01)
    monitor.start("pipe", 1, lambda: True, source=secret)
    try:
        snap = wait_snapshot(monitor)
        blob = json.dumps(snap, ensure_ascii=False)
        assert "secret" not in blob and "token" not in blob and "sign=" not in blob
        assert "example.invalid" not in blob  # only anonymous tag retained
        assert snap["source_tag"] != secret
    finally:
        monitor.close()
        monitor._thread.join(1)


# ---- phase-1 closure: ownership atomicity, pipe ownership, generation ------

def test_event_pipe_is_reowned_when_session_replaces():
    # The event pipe belongs to one session job. A replaced session's handle is
    # closed and reopened for the new job; the same job reuses the existing one.
    monitor = TelemetryMonitor(reader=fixed_reader(), interval=.01)
    job_a = object()
    job_b = object()
    handles = []

    def fake_open(_path, _mode, buffering=0):
        handle = Mock()
        handles.append(handle)
        return handle

    with patch("builtins.open", fake_open):
        monitor._ensure_event_pipe("pipe-a", job_a)
        assert monitor._event_pipe_job is job_a
        assert len(handles) == 1

        monitor._ensure_event_pipe("pipe-b", job_b)
        # Old handle closed, a fresh handle opened for the new job.
        handles[0].close.assert_called_once()
        assert len(handles) == 2
        assert monitor._event_pipe_job is job_b

        monitor._ensure_event_pipe("pipe-b", job_b)
        # Same job: handle reused, no reopen.
        assert len(handles) == 2
    monitor._close_event_pipe()
    assert monitor._event_pipe_job is None


def test_old_job_exception_does_not_wipe_new_session():
    # If the old job's collector raises after a new session replaced it, the
    # except path must not close the new session's pipe or clear its snapshot.
    published = []

    def reader(pipe):
        if pipe == "old":
            # Swap to the new session, then fail on the old job's behalf.
            monitor.start("new", 2, lambda: True,
                          on_snapshot=lambda s: published.append(s["generation"]))
            raise RuntimeError("old job boom")
        return props(**{"time-pos": 9.0, "core-idle": False})

    monitor = TelemetryMonitor(reader=reader, interval=.01)
    monitor.start("old", 1, lambda: True,
                  on_snapshot=lambda s: published.append(s["generation"]))
    try:
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline and monitor.snapshot()["generation"] != 2:
            time.sleep(.01)
        snap = monitor.snapshot()
        assert snap["generation"] == 2
        assert snap["available"] is True
        assert snap["position"]["time_pos"] == 9.0
        # The new session was not torn down by the old job's exception.
        assert monitor._thread.is_alive()
        # Callback frames carry a generation the consumer can match against its
        # own recorded generation; no old-generation frame leaks after swap.
        assert published and 1 not in published
    finally:
        monitor.close()
        monitor._thread.join(1)
    assert not monitor._thread.is_alive()


def test_publish_and_ownership_check_are_one_critical_section():
    # After close during a collect cycle the final snapshot must be the idle
    # frame: the ownership check and the snapshot write share the condition
    # lock, so a closed/replaced job cannot republish an old healthy frame.
    monitor = TelemetryMonitor(reader=fixed_reader(
        **{"time-pos": 3.0, "core-idle": False}), interval=.01)
    monitor.start("pipe", 1, lambda: True)
    wait_snapshot(monitor)
    monitor.close()
    monitor._thread.join(1)
    snap = monitor.snapshot()
    assert snap["available"] is False
    assert snap["state"] == "unknown"
    assert snap["generation"] is None


# ---- controller wiring -----------------------------------------------------

def make_controller():
    from app.movie.movie_controller import MovieController
    controller = MovieController.__new__(MovieController)
    controller._config = Mock(get=Mock(return_value=False))
    process = Mock(poll=Mock(return_value=None))
    controller.mpv = Mock(ipc_pipe=r"\\.\pipe\telemetry_wire_test", _process=process)
    controller._playback_gen = 1
    controller._current_index = 0
    controller._media_voice_closed = False
    controller._telemetry = None
    return controller, process


def test_controller_starts_telemetry_without_player_command():
    controller, process = make_controller()
    controller._start_telemetry(controller.mpv.ipc_pipe, process, "https://example.invalid/x?token=1")
    try:
        snap = wait_snapshot(controller._telemetry)
        assert snap is not None and snap["generation"] == 1
        # No playback command was issued on the mpv controller.
        controller.mpv.loadfile.assert_not_called()
        controller.mpv.set_property.assert_not_called()
    finally:
        controller._telemetry.close()
        controller._telemetry._thread.join(1)


def test_controller_telemetry_failure_does_not_raise():
    controller, process = make_controller()
    with patch("app.movie.playback_telemetry.TelemetryMonitor.start",
               side_effect=RuntimeError("construct boom")):
        controller._start_telemetry(controller.mpv.ipc_pipe, process)
    assert controller.playback_telemetry() is None


def test_controller_closed_telemetry_releases_thread():
    controller, process = make_controller()
    controller._start_telemetry(controller.mpv.ipc_pipe, process)
    monitor = controller._telemetry
    monitor.close()
    monitor._thread.join(1)
    assert not monitor._thread.is_alive()


def test_telemetry_not_attached_when_diagnostics_and_quality_off():
    # Both opt-in switches off: no resident sampler thread / event pipe.
    controller, process = make_controller()
    controller._start_playback_diagnostics("local")
    assert controller._telemetry is None
    assert controller.playback_telemetry() is None


def test_telemetry_attached_when_diagnostics_enabled():
    controller, process = make_controller()
    controller._config = Mock(get=Mock(return_value=True))
    with patch("app.movie.playback_diagnostics.MoviePlaybackMonitor"):
        controller._start_playback_diagnostics("local")
    try:
        assert controller._telemetry is not None
        snap = wait_snapshot(controller._telemetry)
        assert snap["generation"] == 1
    finally:
        controller._telemetry.close()
        controller._telemetry._thread.join(1)
