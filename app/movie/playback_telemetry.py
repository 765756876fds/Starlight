"""Lightweight, read-only movie MPV playback telemetry.

Scope (phase 1): report whether playback actually started, whether it is healthy,
how much buffer remains, whether the cache ran dry, the real video resolution /
bitrate, drops and abnormal end. No scheduling, no source switch, no clarity
change, no database writes, no third-party dependencies.

Design notes
------------
- Reuses the existing movie MPV instance's IPC pipe; this module never launches
  a second mpv process and never sends a playback command.
- Event-driven where the IPC exposes events, with a ~1s low-frequency property
  sample as the fallback. The observer must never affect playback: every IPC /
  parse failure is isolated and recorded as ``unknown`` rather than raised.
- Missing or unsupported properties stay ``unknown``/``None``; synthetic zeros
  are not invented. Manifest-advertised resolution/bandwidth are kept separate
  from what the player actually reads.
- No URL, token, cookie or signed parameter is stored or logged. Only an
  anonymous ``source_tag`` is kept for correlation.

Units
-----
- ``cache_speed_Bps``: mpv ``cache-speed`` in bytes/second; ``cache_speed_KBps``
  is KiB/s (bytes/1024/s). These are byte figures, NOT bit rates.
- ``video_bitrate_bps`` / ``audio_bitrate_bps``: bits/second (mpv bitrate props);
  divide by 1000 for kbps. KB/s and kbps must not be mixed.
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from collections.abc import Callable
from typing import Any

from .playback_diagnostics import number, source_tag

UNKNOWN = "unknown"

# --- Properties requested in one bounded batch (missing -> None) -------------

STATE_PROPS = (
    "pause", "idle-active", "paused-for-cache", "seeking", "core-idle",
    "eof-reached", "time-pos", "duration", "speed",
)
BUFFER_PROPS = (
    "demuxer-cache-duration", "demuxer-cache-state", "cache-speed",
    "demuxer-cache-idle",
)
VIDEO_PROPS = ("video-params", "video-bitrate", "width", "height", "track-list")
AUDIO_PROPS = ("audio-codec-name", "audio-samplerate", "audio-bitrate", "current-ao")
QUALITY_PROPS = ("frame-drop-count", "decoder-frame-drop-count", "total-avsync-change")

READ_PROPS = STATE_PROPS + BUFFER_PROPS + VIDEO_PROPS + AUDIO_PROPS + QUALITY_PROPS

# demuxer-cache-state numeric sub-fields retained (nested URLs/strings discarded).
_CACHE_STATE_NUMERIC = ("fw-bytes", "raw-input-rate", "cache-end", "reader-pts")

END_REASONS = ("eof", "stop", "quit", "error", "redirect")


def _is_bool(value: Any) -> bool:
    return isinstance(value, bool)


def _clean_cache_state(value: Any) -> dict[str, Any]:
    state = value if isinstance(value, dict) else {}
    return {key: number(state.get(key)) for key in _CACHE_STATE_NUMERIC if key in state}


def _safe_bitrate(value: Any) -> float | None:
    """mpv bitrate props are bits/second; reject non-finite / non-positive."""
    num = number(value)
    return num if num is not None and num > 0 else None


def read_telemetry_sample(pipe_name: str, props=READ_PROPS, timeout: float = .3):
    """One isolated, read-only IPC batch: get_property only, bounded deadline.

    Does not acquire the controller's shared command lock.

    Returns a ``dict`` only when at least one ``success`` response was received
    (communication proven working; individual unsupported properties stay
    ``None``). Returns ``None`` when the pipe is missing/broken, the deadline
    elapses with no valid reply, or parsing fails — a non-empty dict alone is
    NOT treated as a successful IPC round-trip. Windows named pipe only.
    """
    result: dict[str, Any] = {key: None for key in props}
    if os.name != "nt":
        return None
    import ctypes
    import msvcrt
    from ctypes import wintypes

    peek = ctypes.WinDLL("kernel32", use_last_error=True).PeekNamedPipe
    peek.argtypes = (wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                     ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p)
    peek.restype = wintypes.BOOL
    deadline = time.monotonic() + min(max(timeout, .01), .5)
    got_success = 0
    try:
        with open(pipe_name, "r+b", buffering=0) as pipe:
            packet = b"".join((json.dumps({
                "command": ["get_property", key], "request_id": i,
            }) + "\n").encode() for i, key in enumerate(props, 1))
            pipe.write(packet)
            handle = msvcrt.get_osfhandle(pipe.fileno())
            pending, found, total = b"", {}, 0
            while time.monotonic() < deadline and len(found) < len(props):
                available = wintypes.DWORD()
                if not peek(handle, None, 0, None, ctypes.byref(available), None):
                    return None
                if not available.value:
                    time.sleep(.005)
                    continue
                chunk = pipe.read(min(available.value, 65536 - total))
                if not chunk:
                    return None
                total += len(chunk)
                if total >= 65536:
                    return None
                pending += chunk
                while b"\n" in pending:
                    line, pending = pending.split(b"\n", 1)
                    try:
                        message = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    request_id = message.get("request_id")
                    if type(request_id) is int and 1 <= request_id <= len(props):
                        if message.get("error") == "success":
                            found[props[request_id - 1]] = message.get("data")
                            got_success += 1
                        else:
                            found[props[request_id - 1]] = None
        result.update(found)
    except (OSError, ValueError, TypeError):
        # Deliberately do not log anything that may carry pipe/media payloads.
        return None
    return result if got_success > 0 else None


def derive_state(props: dict[str, Any], events: dict[str, Any]) -> str:
    """Pure state machine. A loadfile acceptance is NOT treated as playback.

    States: idle / loading / playing / paused / paused_for_cache / ended /
    error / unknown. ``events`` carries file-loaded / playback-restart /
    end-file reason observations recorded by the monitor.
    """
    end_reason = events.get("end_file_reason")
    if end_reason == "error":
        return "error"
    eof = props.get("eof-reached")
    if eof is True or (end_reason in ("eof", "stop", "quit") and not events.get("file_loaded")):
        return "ended"
    if props.get("paused-for-cache") is True:
        return "paused_for_cache"
    if props.get("pause") is True:
        return "paused"
    if props.get("idle-active") is True:
        return "idle"

    restarted = events.get("playback_restart") is not None
    position = number(props.get("time-pos"))
    core_idle = props.get("core-idle")
    advancing = position is not None and position > 0 and core_idle is not True
    if restarted or advancing:
        return "playing"
    if events.get("file_loaded") is not None:
        return "loading"
    return "unknown"


def _selected_track(tracks: Any, kind: str) -> dict[str, Any]:
    if not isinstance(tracks, list):
        return {}
    for track in tracks:
        if isinstance(track, dict) and track.get("type") == kind and track.get("selected"):
            return track
    return {}


def _media_info(props: dict[str, Any]) -> dict[str, Any]:
    params = props.get("video-params")
    params = params if isinstance(params, dict) else {}
    width = number(params.get("w")) or number(props.get("width"))
    height = number(params.get("h")) or number(props.get("height"))
    video_track = _selected_track(props.get("track-list"), "video")
    audio_track = _selected_track(props.get("track-list"), "audio")
    codec = params.get("codec") if isinstance(params.get("codec"), str) else None
    if not codec and isinstance(video_track.get("codec"), str):
        codec = video_track["codec"]
    audio_codec = props.get("audio-codec-name")
    if not isinstance(audio_codec, str) and isinstance(audio_track.get("codec"), str):
        audio_codec = audio_track["codec"]
    samplerate = number(props.get("audio-samplerate"))
    if samplerate is not None and samplerate <= 0:
        samplerate = None
    return {
        "video_width": int(width) if width else UNKNOWN,
        "video_height": int(height) if height else UNKNOWN,
        "video_codec": codec if codec else UNKNOWN,
        "video_bitrate_bps": _safe_bitrate(props.get("video-bitrate")),
        "audio_codec": audio_codec if isinstance(audio_codec, str) else UNKNOWN,
        "audio_samplerate": samplerate,
        "audio_bitrate_bps": _safe_bitrate(props.get("audio-bitrate")),
        "current_ao": props.get("current-ao") if isinstance(
            props.get("current-ao"), str) else UNKNOWN,
    }


class TelemetryMonitor:
    """One opt-in read-only collector per movie session.

    Replacing a job never starts a second worker. Ownership is checked before
    and after each sample; stale results from an old generation cannot be
    reported for the current movie. The collector thread is a daemon and is
    released on close.
    """

    EVENTS = ("file-loaded", "playback-restart", "end-file")

    def __init__(self, emit: Callable[[dict[str, Any]], None] | None = None,
                 reader: Callable[[str], dict[str, Any]] | None = None,
                 interval: float = 1.0):
        self._emit = emit
        self._reader = reader or read_telemetry_sample
        self._interval = max(0.2, float(interval))
        self._condition = threading.Condition()
        self._job = None
        self._closed = False
        self._thread = None
        # The condition lock guards both the job ownership record and the
        # published snapshot, so an ownership check and its snapshot write are
        # atomic. There is no separate snapshot lock.
        self._snapshot: dict[str, Any] = self._idle_snapshot()
        self._event_pipe = None
        self._event_pipe_job = None
        self._event_buffer = b""
        self._event_source = UNKNOWN
        # Session evidence, reset per generation.
        self._events: dict[str, Any] = {}
        self._prev_drops: dict[str, int] = {}
        self._prev_pos: float | None = None
        self._buffer_wait_s = 0.0
        self._exhaustion_count = 0
        self._was_cache_pause = False
        self._last_sample_at: float | None = None

    # ---- public API ---------------------------------------------------------

    def start(self, pipe: str, generation: int, current: Callable[[], bool], *,
              source: str | None = None, advertised: dict[str, Any] | None = None,
              on_snapshot: Callable[[dict[str, Any]], None] | None = None):
        with self._condition:
            if self._closed:
                return
            self._job = (pipe, generation, current, source_tag(source),
                         advertised if isinstance(advertised, dict) else None, on_snapshot)
            self._reset_session()
            # A fresh session must not expose the previous movie's healthy frame
            # before its first valid sample arrives.
            self._snapshot = self._idle_snapshot()
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="movie-telemetry", daemon=True)
                self._thread.start()
            self._condition.notify_all()

    def interrupt(self, *, suspend: bool = False):
        """Ownership transition marker; no IPC or UI callbacks."""
        with self._condition:
            if suspend:
                self._job = None
                self._snapshot = self._idle_snapshot()
                self._condition.notify_all()
        if suspend:
            # Suspend releases the old session: drop its healthy frame and close
            # its event pipe so a later read cannot report stale movie state.
            self._close_event_pipe()

    def close(self):
        with self._condition:
            self._closed = True
            self._job = None
            # Drop the last healthy frame: after close the snapshot must report
            # an unavailable idle session, not a stale playing/healthy record.
            self._snapshot = self._idle_snapshot()
            self._condition.notify_all()
        self._close_event_pipe()

    def snapshot(self) -> dict[str, Any]:
        """Non-blocking snapshot for the controller / diagnostics to read."""
        with self._condition:
            return dict(self._snapshot)

    # ---- internals ----------------------------------------------------------

    def _idle_snapshot(self) -> dict[str, Any]:
        return {
            "state": "unknown", "available": False, "generation": None,
            "source_tag": "unknown", "advertised": None,
            "events": {"file_loaded_at": None, "playback_restart_at": None,
                       "end_file_reason": None, "end_file_at": None,
                       "event_source": UNKNOWN},
            "position": {"time_pos": None, "duration": None, "speed": None},
            "buffer": {"cache_duration_s": None, "paused_for_cache": None,
                       "cache_speed_Bps": None, "cache_speed_KBps": None,
                       "cache_idle": None, "cache_state": {}},
            "media": {"video_width": UNKNOWN, "video_height": UNKNOWN,
                      "video_codec": UNKNOWN, "video_bitrate_bps": None,
                      "audio_codec": UNKNOWN, "audio_samplerate": None,
                      "audio_bitrate_bps": None, "current_ao": UNKNOWN},
            "quality": {"decoder_frame_drops": 0, "render_frame_drops": 0,
                        "avsync_change": None, "buffer_exhaustion_count": 0,
                        "buffer_wait_s": 0.0, "failure_reason": None},
            "units_note": ("cache_speed_Bps=bytes/s; cache_speed_KBps=KiB/s; "
                           "*_bitrate_bps=bits/s; kbps=bits/s/1000"),
            "updated_at": None,
        }

    def _reset_session(self):
        self._events = {}
        self._prev_drops = {}
        self._prev_pos = None
        self._buffer_wait_s = 0.0
        self._exhaustion_count = 0
        self._was_cache_pause = False
        self._last_sample_at = None
        self._event_source = UNKNOWN

    def _close_event_pipe(self):
        if self._event_pipe is not None:
            try:
                self._event_pipe.close()
            except OSError:
                pass
        self._event_pipe = None
        self._event_pipe_job = None
        self._event_buffer = b""

    def _ensure_event_pipe(self, pipe: str, job):
        # The event pipe is owned by one session job. A pipe left over from a
        # replaced/suspended session is closed before opening the new one, so
        # old and new sessions never share a handle.
        if self._event_pipe is not None and self._event_pipe_job is job:
            return
        self._close_event_pipe()
        if os.name != "nt":
            self._event_source = "unsupported"
            return
        try:
            self._event_pipe = open(pipe, "r+b", buffering=0)
            enable = b"".join(
                json.dumps({"command": ["enable_event", event]}).encode() + b"\n"
                for event in self.EVENTS)
            self._event_pipe.write(enable)
            self._event_pipe_job = job
            self._event_source = "ipc"
        except OSError:
            self._close_event_pipe()
            self._event_source = "unavailable"

    def _drain_events(self, now: float):
        if self._event_pipe is None:
            return
        try:
            available = self._pipe_available()
            if available is None:
                self._close_event_pipe()
                self._event_source = "unavailable"
                return
            if available <= 0:
                return
            self._event_buffer += self._event_pipe.read(min(available, 65536))
            while b"\n" in self._event_buffer:
                line, self._event_buffer = self._event_buffer.split(b"\n", 1)
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(event, dict) or "event" not in event:
                    continue
                name = event["event"]
                if name == "file-loaded":
                    # A new file resets any prior end-file observation.
                    self._events = {"file_loaded": now}
                elif name == "playback-restart":
                    self._events["playback_restart"] = now
                elif name == "end-file":
                    reason = event.get("reason")
                    reason = reason if reason in END_REASONS else "unknown"
                    # The old file has left: its file-loaded / restart evidence
                    # must not keep qualifying a later title as playing. Reset
                    # everything but this end-file observation until the next
                    # file-loaded.
                    self._events = {"end_file_reason": reason, "end_file_at": now}
        except Exception:
            # Any read/parse failure on the event pipe closes it; it is
            # re-opened lazily on a later sample. Never leave a broken handle.
            self._close_event_pipe()
            self._event_source = "unavailable"

    def _pipe_available(self) -> int | None:
        """Bytes readable on the event pipe, or ``None`` when it is broken.

        A ``None`` return means the caller must close the pipe. We never fabricate
        a non-zero readable byte count on failure or exception.
        """
        try:
            import ctypes
            import msvcrt
            from ctypes import wintypes
            fd = self._event_pipe.fileno()
            if not isinstance(fd, int):
                return None
            handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd))
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            peek = kernel32.PeekNamedPipe
            peek.argtypes = (wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                              ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD),
                              ctypes.c_void_p)
            peek.restype = wintypes.BOOL
            total = wintypes.DWORD()
            ok = peek(handle, None, 0, None, ctypes.byref(total), None)
            if not ok:
                return None
            return total.value
        except Exception:
            return None

    def _build_snapshot(self, props, now: float, job) -> dict[str, Any]:
        pipe, generation, _current, tag, advertised, _on_snapshot = job
        events = dict(self._events)
        reachable = props is not None
        props = props or {}
        state = derive_state(props, events) if reachable else "unknown"

        position = {
            "time_pos": number(props.get("time-pos")),
            "duration": number(props.get("duration")),
            "speed": number(props.get("speed")),
        }
        cache_speed = number(props.get("cache-speed"))
        buffer = {
            "cache_duration_s": number(props.get("demuxer-cache-duration")),
            "paused_for_cache": (props.get("paused-for-cache")
                                 if _is_bool(props.get("paused-for-cache")) else None),
            "cache_speed_Bps": cache_speed,
            "cache_speed_KBps": (cache_speed / 1024.0 if cache_speed is not None else None),
            "cache_idle": (props.get("demuxer-cache-idle")
                           if _is_bool(props.get("demuxer-cache-idle")) else None),
            "cache_state": _clean_cache_state(props.get("demuxer-cache-state")),
        }

        # Drop increments between consecutive samples (render + decode).
        decoder = number(props.get("decoder-frame-drop-count"))
        render = number(props.get("frame-drop-count"))
        prev_decoder = self._prev_drops.get("decoder", 0)
        prev_render = self._prev_drops.get("render", 0)
        decoder_total = self._quality_total("decoder", decoder, prev_decoder)
        render_total = self._quality_total("render", render, prev_render)
        if decoder is not None:
            self._prev_drops["decoder"] = int(decoder)
        if render is not None:
            self._prev_drops["render"] = int(render)

        # Buffer exhaustion: rising edge of paused-for-cache after playback.
        cache_pause = props.get("paused-for-cache") is True
        if cache_pause and not self._was_cache_pause and self._prev_pos is not None:
            self._exhaustion_count += 1
        self._was_cache_pause = cache_pause

        dt = (now - self._last_sample_at) if self._last_sample_at is not None else 0.0
        if cache_pause and dt > 0:
            self._buffer_wait_s += min(dt, 5.0)

        avsync = number(props.get("total-avsync-change"))
        failure = events.get("end_file_reason")
        quality = {
            "decoder_frame_drops": decoder_total,
            "render_frame_drops": render_total,
            "avsync_change": avsync,
            "buffer_exhaustion_count": self._exhaustion_count,
            "buffer_wait_s": round(self._buffer_wait_s, 3),
            "failure_reason": failure,
        }

        self._prev_pos = position["time_pos"]
        self._last_sample_at = now

        return {
            "state": state,
            "available": reachable,
            "generation": generation,
            "source_tag": tag,
            "advertised": advertised,
            "events": {
                "file_loaded_at": events.get("file_loaded"),
                "playback_restart_at": events.get("playback_restart"),
                "end_file_reason": failure,
                "end_file_at": events.get("end_file_at"),
                "event_source": self._event_source,
            },
            "position": position,
            "buffer": buffer,
            "media": _media_info(props),
            "quality": quality,
            "units_note": ("cache_speed_Bps=bytes/s; cache_speed_KBps=KiB/s; "
                           "*_bitrate_bps=bits/s; kbps=bits/s/1000"),
            "updated_at": now,
        }

    def _quality_total(self, key: str, current: float | None, prev: int) -> int:
        if current is None:
            return self._prev_drops.get(key + "_total", 0)
        total = self._prev_drops.get(key + "_total", 0)
        total += max(int(current) - prev, 0)
        self._prev_drops[key + "_total"] = total
        return total

    def _run(self):
        job = None
        while True:
            with self._condition:
                if self._closed:
                    return
                if self._job is None:
                    self._condition.wait()
                    continue
                if job is not self._job:
                    job = self._job
                    self._reset_session()
                    self._snapshot = self._idle_snapshot()
            pipe, generation, current, tag, advertised, on_snapshot = job
            try:
                with self._condition:
                    if self._closed:
                        return
                    if self._job is not job:
                        continue
                    alive = current()
                if not alive:
                    # Process exited / session ended: mark the snapshot unavailable
                    # rather than keeping a stale healthy frame. Close the pipe
                    # only when this job still owns it; a replacement session's
                    # handle must not be torn down here.
                    with self._condition:
                        mine = self._job is job
                        if mine:
                            self._job = None
                        self._snapshot = self._idle_snapshot()
                    if mine:
                        self._close_event_pipe()
                    continue
                now = time.monotonic()
                self._ensure_event_pipe(pipe, job)
                self._drain_events(now)
                props = self._reader(pipe)
                snapshot = self._build_snapshot(props, now, job)
                # Ownership + liveness check and the snapshot publish are one
                # atomic critical section: after it passes, no start/interrupt/
                # close can slip in between the check and the write. The build
                # above already ran outside the lock; the lock below only guards
                # the final re-check and the publish.
                with self._condition:
                    if self._closed or self._job is not job:
                        continue
                    if not current():
                        if self._job is job:
                            self._job = None
                        self._snapshot = self._idle_snapshot()
                        continue
                    self._snapshot = snapshot
                # A callback consumer can reject a stale frame by comparing the
                # snapshot's "generation" with the generation it recorded when
                # it subscribed; a mismatch means the snapshot belongs to an
                # earlier session.
                if on_snapshot is not None:
                    try:
                        with self._condition:
                            still_owner = not self._closed and self._job is job
                        if still_owner:
                            on_snapshot(snapshot)
                    except Exception:
                        # Observer callback failure must not affect playback.
                        pass
                if self._emit is not None:
                    try:
                        with self._condition:
                            still_owner = not self._closed and self._job is job
                        if still_owner:
                            self._emit(snapshot)
                    except Exception:
                        pass
                with self._condition:
                    if self._closed:
                        return
                    if self._job is not job:
                        continue
                    self._condition.wait(self._interval)
            except Exception:
                # Any collector failure is isolated; never propagate to the player.
                # Only tear down this job's pipe/snapshot when it still owns the
                # session: if the job was replaced in the meantime, wiping the
                # pipe or snapshot here would damage the new session's state.
                with self._condition:
                    mine = self._job is job
                    if mine:
                        self._job = None
                        self._snapshot = self._idle_snapshot()
                if mine:
                    self._close_event_pipe()
