"""Pre-play media clarity / quality identification (phase 2, read-only).

Identifies the quality levels a movie resource actually exposes, without
switching lines, transcoding, or fabricating qualities that do not exist.

Evidence levels (conservative, three-way split):
- ``manifest``: declared by the HLS master playlist (RESOLUTION / BANDWIDTH /
  CODECS). A declaration alone is not proof the variant decodes to that size.
- ``probe``: measured by ffprobe on a first segment / the direct media file.
- ``unknown``: neither the playlist nor ffprobe could confirm parameters.

Resolution is classified from the actual width (with the height retained), so
anamorphic / widescreen crops such as 1920×800 are not mislabelled 720P by
their short side. File names and line/remarks labels are never used as the sole
basis for a resolution.

This module has no Qt dependency and no playback commands; network and ffprobe
calls are bounded by timeouts and an optional cancellation event.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from urllib.parse import urljoin

import requests

from ..core.path_resolve import PROJECT_ROOT

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
MANIFEST_BYTES = 64 * 1024
FETCH_TIMEOUT = (3.0, 8.0)
FFPROBE_TIMEOUT = 10.0
MAX_PROBE_VARIANTS = 3  # master variants actually sent to ffprobe per report

# Evidence levels
EVIDENCE_MANIFEST = "manifest"
EVIDENCE_PROBE = "probe"
EVIDENCE_UNKNOWN = "unknown"

# Report statuses
STATUS_OK = "ok"
STATUS_UNAVAILABLE = "unavailable"  # address failed / 404 / unreachable
STATUS_UNKNOWN = "unknown"          # reachable but parameters could not be read

# Option kinds
KIND_VARIANT = "variant"   # one of several alternatives in a master playlist
KIND_SINGLE = "single"     # single-layer HLS or direct media file

_LABEL_ORDER = ["480P", "720P", "1080P", "2K", "4K"]


def _parse_int(value) -> int | None:
    if value is None:
        return None
    try:
        return int(str(value).strip())
    except (ValueError, TypeError):
        return None


def parse_attrs(line: str) -> dict[str, str]:
    """Parse ``#EXT-X-STREAM-INF:`` / ``#EXT-X-MEDIA:`` key=value attributes."""
    attrs: dict[str, str] = {}
    body = line.split(":", 1)[1] if ":" in line else ""
    for match in re.finditer(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', body):
        attrs[match.group(1)] = match.group(2).strip('"')
    return attrs


def parse_hls_master(text: str, base_url: str) -> dict[str, object]:
    """Return video variants and the independent audio groups of a master playlist.

    ``audio_groups`` maps ``GROUP-ID`` → absolutized audio playlist URI. A video
    variant that references an external group (``AUDIO="..."``) keeps its audio
    in a separate playlist; loading the video-only child playlist on its own
    drops the audio track (verified against the public Apple bipbop stream).
    URIs are absolutized against ``base_url``.
    """
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    variants: list[dict[str, object]] = []
    audio_groups: dict[str, str] = {}
    i = 0
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("#EXT-X-MEDIA"):
            attrs = parse_attrs(ln)
            if attrs.get("TYPE") == "AUDIO" and attrs.get("GROUP-ID") and attrs.get("URI"):
                audio_groups[attrs["GROUP-ID"]] = urljoin(base_url, attrs["URI"])
        elif ln.startswith("#EXT-X-STREAM-INF"):
            attrs = parse_attrs(ln)
            uri = lines[i + 1] if i + 1 < len(lines) and not lines[i + 1].startswith("#") else None
            variants.append({
                "bandwidth": _parse_int(attrs.get("BANDWIDTH")),
                "average_bandwidth": _parse_int(attrs.get("AVERAGE-BANDWIDTH")),
                "resolution": attrs.get("RESOLUTION"),
                "codecs": attrs.get("CODECS"),
                "frame_rate": attrs.get("FRAME-RATE"),
                "audio_group": attrs.get("AUDIO"),
                "uri": urljoin(base_url, uri) if uri else None,
            })
        i += 1
    return {"variants": variants, "audio_groups": audio_groups}


def parse_hls_media(text: str) -> dict[str, object]:
    segments = [ln for ln in text.splitlines() if ln and not ln.startswith("#")]
    return {"segment_count": len(segments), "has_endlist": "#EXT-X-ENDLIST" in text}


def classify_resolution(width: int | None, height: int | None) -> tuple[str, str | None]:
    """Classify a display label; retain the real WxH note.

    Width is the primary axis so widescreen crops (e.g. 1920×800) keep their
    true tier. Standard tiers are 480P/720P/1080P/2K/4K. Non-standard sizes
    such as 540P/360P/270P are shown as their actual WxH instead of being
    lumped under 480P. Returns ``(label, note)``; note is ``None`` when the
    label already carries the dimensions or dimensions are missing.
    """
    w, h = _parse_int(width), _parse_int(height)
    if not w or not h or w <= 0 or h <= 0:
        return "未知", None
    if w >= 3400:
        label = "4K"
    elif w >= 2000:
        label = "2K"
    elif w >= 1700:
        label = "1080P"
    elif w >= 1000:
        label = "720P"
    elif 460 <= h <= 500:
        # True 480-line SD (640×480 / 854×480). Other short-side sizes are
        # non-standard and must not be promoted to 480P.
        label = "480P"
    else:
        return f"{w}×{h}", None
    return label, f"{w}×{h}"


def _resolution_pair(resolution: str | None) -> tuple[int | None, int | None]:
    if not resolution:
        return None, None
    match = re.fullmatch(r"\s*(\d+)\s*x\s*(\d+)\s*", resolution)
    if not match:
        return None, None
    return int(match.group(1)), int(match.group(2))


def resolve_ffprobe(configured: str | None = None) -> str:
    """Locate ffprobe: configured path → bundled ffmpeg/ffprobe dirs → PATH."""
    candidates: list[str] = []
    if configured:
        candidates.append(configured)
    candidates += [
        str(PROJECT_ROOT / "third_party" / "ffmpeg" / "ffprobe.exe"),
        str(PROJECT_ROOT / "third_party" / "ffprobe" / "ffprobe.exe"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    found = shutil.which("ffprobe")
    return found or ""


def fetch_manifest(url: str, cancel: threading.Event | None = None) -> dict[str, object]:
    """Bounded manifest text fetch. Returns ``{ok, http, text, url, error}``.

    The streamed response is always closed, including on cancel/error, so a
    fast sequence of probes does not leak sockets.
    """
    response = None
    try:
        response = requests.get(url, headers=UA, timeout=FETCH_TIMEOUT, stream=True)
        head = bytearray()
        for chunk in response.iter_content(2048):
            if cancel is not None and cancel.is_set():
                return {"ok": False, "error": "cancelled"}
            head += chunk
            if len(head) >= MANIFEST_BYTES:
                break
        return {"ok": True, "http": response.status_code,
                "text": head.decode("utf-8-sig", "ignore"), "url": response.url}
    except requests.RequestException as exc:
        return {"ok": False, "error": type(exc).__name__}
    except Exception as exc:  # defensive: any collector failure stays non-fatal
        return {"ok": False, "error": type(exc).__name__}
    finally:
        if response is not None:
            try:
                response.close()
            except Exception:
                pass


def _terminate(proc: subprocess.Popen) -> None:
    """Terminate a probe child and reap it, without leaving a stray ffprobe."""
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=2)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=2)
        except Exception:
            pass


def probe_ffprobe(url: str, ffprobe: str,
                  cancel: threading.Event | None = None) -> dict[str, object]:
    """Read container/stream metadata only; does not download the whole media.

    The child is polled so a cancel (movie/line switch) or timeout terminates
    and reaps it promptly; a fast probe sequence must not accumulate orphan
    ffprobe processes.
    """
    if not ffprobe:
        return {"ok": False, "error": "ffprobe_unavailable"}
    proc: subprocess.Popen | None = None
    try:
        proc = subprocess.Popen(
            [ffprobe, "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", url],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except OSError as exc:
        return {"ok": False, "error": type(exc).__name__}

    deadline = time.monotonic() + FFPROBE_TIMEOUT
    while True:
        if cancel is not None and cancel.is_set():
            _terminate(proc)
            return {"ok": False, "error": "cancelled"}
        if proc.poll() is not None:
            break
        if time.monotonic() > deadline:
            _terminate(proc)
            return {"ok": False, "error": "timeout"}
        time.sleep(0.1)

    out, err = proc.communicate()
    if proc.returncode != 0:
        # Do not surface the input URL or a raw ffprobe diagnostic to the UI.
        return {"ok": False, "error": "probe_failed"}
    try:
        data = json.loads(out or "{}")
    except json.JSONDecodeError:
        return {"ok": False, "error": "bad_json"}
    video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
    audio = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), {})
    fmt = data.get("format", {})
    try:
        duration_s = float(fmt.get("duration")) if fmt.get("duration") else None
    except (ValueError, TypeError):
        duration_s = None
    return {
        "ok": True,
        "duration_s": duration_s,
        "format_bit_rate": fmt.get("bit_rate"),
        "video": {
            "codec": video.get("codec_name"),
            "profile": video.get("profile"),
            "width": video.get("width"),
            "height": video.get("height"),
            "fps": video.get("avg_frame_rate"),
            "bit_rate": video.get("bit_rate"),
        },
        "audio": {
            "codec": audio.get("codec_name"),
            "sample_rate": audio.get("sample_rate"),
            "channels": audio.get("channels"),
            "bit_rate": audio.get("bit_rate"),
        },
    }


@dataclass(frozen=True)
class QualityOption:
    """One quality level that actually exists for this resource.

    When several playlist variants share the same resolution, they are
    collapsed into one option; ``bandwidths`` keeps all declared bitrates for
    the advanced view and ``alt_count`` counts the merged extras.
    """
    label: str
    width: int | None = None
    height: int | None = None
    bandwidth_bps: int | None = None
    codecs: str | None = None
    uri: str | None = None
    evidence: str = EVIDENCE_UNKNOWN
    kind: str = KIND_SINGLE
    note: str | None = None
    bandwidths: tuple[int, ...] = ()
    alt_count: int = 0
    # Child playlist used only for ffprobe dimension measurement; the playable
    # address is ``uri``. For variants whose audio lives in an independent HLS
    # group, ``variant_uri`` is the video-only child and ``uri`` falls back to
    # the master so the audio group association is not lost.
    variant_uri: str | None = None
    audio_external: bool = False
    # False when the variant cannot be reliably opened on its own without
    # dropping the audio track; such options are not offered as a standalone
    # selectable quality.
    reliable: bool = True

    def matches_dimensions(self, width: int | None, height: int | None) -> bool:
        """Loose match against measured playback dimensions (D-stage check)."""
        if not width or not height:
            return False
        return self.width == width and self.height == height


@dataclass
class ClarityReport:
    source_url: str
    status: str = STATUS_UNKNOWN
    reason: str | None = None
    options: list[QualityOption] = field(default_factory=list)
    probe_done: bool = False
    error: str | None = None

    @property
    def is_single_quality(self) -> bool:
        return len(self.options) <= 1

    def primary_option(self) -> QualityOption | None:
        if not self.options:
            return None
        def rank(opt: QualityOption) -> tuple[int, int, int]:
            tier = _LABEL_ORDER.index(opt.label) if opt.label in _LABEL_ORDER else -1
            return (tier, opt.width or 0, opt.bandwidth_bps or 0)
        return sorted(self.options, key=rank, reverse=True)[0]


def _option_from_manifest_variant(variant: dict[str, object],
                                  audio_groups: dict[str, str],
                                  master_url: str) -> QualityOption:
    w, h = _resolution_pair(str(variant.get("resolution") or ""))
    label, note = classify_resolution(w, h)
    bandwidth = variant.get("bandwidth") or variant.get("average_bandwidth")
    child_uri = variant.get("uri")
    group = variant.get("audio_group")
    external = bool(group and group in audio_groups)
    if external:
        # Audio lives in an independent group; the child playlist is video-only.
        # Play the master so mpv keeps the audio association, and do not offer
        # this child as a reliably selectable standalone quality.
        return QualityOption(
            label=label, width=w, height=h,
            bandwidth_bps=bandwidth, codecs=variant.get("codecs"),
            uri=master_url, evidence=EVIDENCE_MANIFEST,
            kind=KIND_VARIANT, note=note,
            variant_uri=child_uri, audio_external=True, reliable=False)
    return QualityOption(
        label=label, width=w, height=h,
        bandwidth_bps=bandwidth, codecs=variant.get("codecs"),
        uri=child_uri, evidence=EVIDENCE_MANIFEST,
        kind=KIND_VARIANT, note=note, variant_uri=child_uri, reliable=True)


def _collapse_variants(options: list[QualityOption]) -> list[QualityOption]:
    """Merge same-resolution variants into one option; keep bitrates for detail.

    The ordinary user sees one entry per resolution; extra bitrate/codec
    variants remain available through ``bandwidths`` / ``alt_count``.
    """
    groups: "OrderedDict[tuple[str, int | None, int | None], list[QualityOption]]" = OrderedDict()
    for opt in options:
        groups.setdefault((opt.label, opt.width, opt.height), []).append(opt)
    collapsed: list[QualityOption] = []
    for group in groups.values():
        # A probed (measured) variant leads the group; then the highest
        # declared bitrate.
        group.sort(key=lambda o: (o.evidence == EVIDENCE_PROBE,
                                  o.bandwidth_bps or 0), reverse=True)
        primary = group[0]
        bandwidths = tuple(sorted({b for o in group if (b := o.bandwidth_bps)},
                                  reverse=True))
        codecs = ";".join(sorted({o.codecs for o in group if o.codecs})) or None
        notes = list(dict.fromkeys(o.note for o in group if o.note))
        collapsed.append(replace(primary, bandwidths=bandwidths, codecs=codecs,
                                 note="；".join(notes) if notes else None,
                                 alt_count=len(group) - 1))
    collapsed.sort(
        key=lambda o: (_LABEL_ORDER.index(o.label) if o.label in _LABEL_ORDER else -1,
                       o.width or 0, o.bandwidth_bps or 0),
        reverse=True)
    return collapsed


def _split_reliable_and_fallback(options: list[QualityOption],
                                 master_url: str) -> list[QualityOption]:
    """Keep reliably standalone variants; merge external-audio variants into one
    master fallback.

    Variants whose audio lives in an independent HLS group cannot be opened from
    their video-only child playlist without dropping the track, so they are not
    offered as separate locked qualities. They collapse into a single
    "source auto-select" entry that plays the master and keeps the audio group.
    """
    reliable = [o for o in options if o.reliable]
    external = [o for o in options if not o.reliable]
    if not external:
        return options
    bandwidths = tuple(sorted({b for o in external if (b := o.bandwidth_bps)},
                              reverse=True))
    fallback = QualityOption(
        label="源自动选择", uri=master_url, evidence=EVIDENCE_MANIFEST,
        kind=KIND_VARIANT, note="音频在独立音轨组，由源组合播放",
        bandwidths=bandwidths, alt_count=len(external) - 1,
        audio_external=True, reliable=False)
    return reliable + [fallback] if reliable else [fallback]


def _merge_probe_into_option(option: QualityOption, probe: dict[str, object]) -> QualityOption:
    video = probe.get("video") or {}
    w, h = _parse_int(video.get("width")), _parse_int(video.get("height"))
    label, note = classify_resolution(w, h)
    declared = f"{option.width}×{option.height}" if option.width and option.height else None
    mismatch = (declared and w and h and (w != option.width or h != option.height))
    note_parts = [p for p in (note, f"清单 {declared}" if mismatch else None) if p]
    return QualityOption(
        label=label, width=w, height=h,
        bandwidth_bps=option.bandwidth_bps, codecs=video.get("codec") or option.codecs,
        uri=option.uri, evidence=EVIDENCE_PROBE, kind=option.kind,
        note="；".join(note_parts) if note_parts else None,
        variant_uri=option.variant_uri, audio_external=option.audio_external,
        reliable=option.reliable)


def _direct_option_from_probe(probe: dict[str, object], uri: str | None) -> QualityOption:
    video = probe.get("video") or {}
    w, h = _parse_int(video.get("width")), _parse_int(video.get("height"))
    label, note = classify_resolution(w, h)
    return QualityOption(
        label=label, width=w, height=h,
        bandwidth_bps=probe.get("format_bit_rate") or video.get("bit_rate"),
        codecs=video.get("codec"), uri=uri, evidence=EVIDENCE_PROBE,
        kind=KIND_SINGLE, note=note)


def probe_media_url(url: str, *, ffprobe_path: str | None = None,
                    cancel: threading.Event | None = None,
                    probe_variants: int = MAX_PROBE_VARIANTS) -> ClarityReport:
    """Identify available qualities for one media URL.

    Does not merge candidates across sources; one report corresponds to the
    single address passed in.
    """
    report = ClarityReport(source_url=url)
    if not url:
        report.status = STATUS_UNAVAILABLE
        report.reason = "empty_url"
        return report

    ffprobe = resolve_ffprobe(ffprobe_path)
    local = os.path.isfile(url) or url.startswith("file://")
    lowered = url.lower()

    # Direct local file or non-HLS direct link: probe the container directly.
    if local or ".m3u8" not in lowered:
        probe = probe_ffprobe(url, ffprobe, cancel)
        if probe.get("ok"):
            report.probe_done = True
            report.options = [_direct_option_from_probe(probe, url)]
            report.status = STATUS_OK
        else:
            report.error = probe.get("error")
            report.status = STATUS_UNKNOWN
            report.options = [QualityOption(label="未知", uri=url,
                                            evidence=EVIDENCE_UNKNOWN)]
        return report

    # HLS: fetch the master / media playlist first.
    manifest = fetch_manifest(url, cancel)
    http_status = manifest.get("http")
    if not manifest["ok"] or http_status not in (200, 206):
        report.status = STATUS_UNAVAILABLE
        report.error = manifest.get("error") or f"http_{http_status}"
        return report
    text = str(manifest["text"])
    final_url = str(manifest.get("url") or url)

    # Some origins answer a missing path with 200 + an HTML error page rather
    # than a 404; a real HLS playlist always starts with #EXTM3U.
    if "#EXTM3U" not in text:
        report.status = STATUS_UNAVAILABLE
        report.error = "not_a_playlist"
        return report

    if "#EXT-X-STREAM-INF" in text:
        parsed = parse_hls_master(text, final_url)
        variants = parsed["variants"]
        audio_groups = parsed["audio_groups"]
        if not variants:
            report.status = STATUS_UNKNOWN
            report.options = [QualityOption(label="未知", uri=url,
                                            evidence=EVIDENCE_UNKNOWN)]
            return report
        options = [_option_from_manifest_variant(v, audio_groups, final_url)
                   for v in variants]
        # Probe a bounded, de-duplicated subset to confirm real dimensions.
        # Probe the video child playlist (variant_uri), not the master fallback.
        seen: set[tuple[int | None, int | None]] = set()
        picked: list[QualityOption] = []
        for opt in options:
            key = (opt.width, opt.height)
            if opt.variant_uri and key not in seen:
                seen.add(key)
                picked.append(opt)
        for opt in picked[:max(0, probe_variants)]:
            if cancel is not None and cancel.is_set():
                break
            probe = probe_ffprobe(opt.variant_uri, ffprobe, cancel)
            if probe.get("ok"):
                report.probe_done = True
                idx = options.index(opt)
                options[idx] = _merge_probe_into_option(opt, probe)
        # Collapse same-resolution variants: one entry per tier in the UI,
        # extra bitrates kept in bandwidths/alt_count for the detail view.
        collapsed = _collapse_variants(options)
        report.options = _split_reliable_and_fallback(collapsed, final_url)
        report.status = STATUS_OK
        return report

    # Single-layer media playlist: probe the playlist address directly.
    summary = parse_hls_media(text)
    probe = probe_ffprobe(url, ffprobe, cancel)
    if probe.get("ok"):
        report.probe_done = True
        report.options = [_direct_option_from_probe(probe, url)]
        report.status = STATUS_OK
    else:
        # No measurable dimensions; keep a single unknown option that still
        # allows a normal playback attempt.
        report.error = probe.get("error")
        report.options = [QualityOption(label="未知", uri=url,
                                        evidence=EVIDENCE_UNKNOWN,
                                        note=f"分段 {summary['segment_count']}")]
        report.status = STATUS_UNKNOWN
    return report
