"""Background clarity probe worker (phase 2).

Runs :mod:`app.movie.clarity` probing off the UI thread with bounded timeouts.
Each request carries an incrementing generation; a stale probe that finishes
after the user switched movie/line is discarded and never handed to the
callback. The callback receives the generation so consumers can reject a
frame that belongs to an earlier request.

No playback command, no line switch, no cross-source merging happens here.
"""
from __future__ import annotations

import threading
from typing import Callable

from . import clarity

ResultCallback = Callable[[int, clarity.ClarityReport], None]


class ClarityWorker:
    """Serial-background clarity probe with generation isolation and cancel."""

    def __init__(self, probe_fn: Callable[..., clarity.ClarityReport] | None = None):
        self._probe = probe_fn or clarity.probe_media_url
        self._lock = threading.Lock()
        # Serializes actual probe execution so a fast sequence of movie/line
        # switches never accumulates several in-flight ffprobe/HTTP probes.
        self._run_lock = threading.Lock()
        self._generation = 0
        self._cancel: threading.Event | None = None

    def request(self, url: str, on_result: ResultCallback, *,
                ffprobe_path: str | None = None) -> int:
        """Start a probe for one URL. Returns the request generation."""
        with self._lock:
            self._generation += 1
            generation = self._generation
            if self._cancel is not None:
                self._cancel.set()
            cancel = threading.Event()
            self._cancel = cancel
        thread = threading.Thread(
            target=self._run,
            args=(generation, url, on_result, ffprobe_path, cancel),
            name="movie-clarity-probe", daemon=True)
        thread.start()
        return generation

    def cancel(self) -> None:
        """Invalidate all in-flight probes (movie/line switch or close)."""
        with self._lock:
            self._generation += 1
            if self._cancel is not None:
                self._cancel.set()

    def _run(self, generation: int, url: str, on_result: ResultCallback,
             ffprobe_path: str | None, cancel: threading.Event) -> None:
        try:
            with self._run_lock:
                if cancel.is_set():
                    return
                report = self._probe(url, ffprobe_path=ffprobe_path, cancel=cancel)
        except Exception as exc:  # collector failure must never escape to the UI
            report = clarity.ClarityReport(
                source_url=url, status=clarity.STATUS_UNKNOWN,
                error=type(exc).__name__)
        with self._lock:
            # Stale generation or an explicit cancel: drop the result silently.
            if generation != self._generation or cancel.is_set():
                return
        try:
            on_result(generation, report)
        except Exception:
            # Observer failure must not affect playback or later probes.
            pass
