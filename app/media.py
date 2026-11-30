"""Media ingest & delivery: ffprobe import, waveform peaks, HTTP range
streaming and the sandboxed server file browser (instruction.txt 3.A/3.B)."""
from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path
from typing import Any, Optional

from . import config

CONTENT_TYPES = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".flac": "audio/flac",
    ".wav": "audio/wav",
    ".wma": "audio/x-ms-wma",
}

RANGE_CHUNK = 64 * 1024


class MediaError(Exception):
    pass


# ---------------------------------------------------------------------------
# Server file browser (path-traversal safe)
# ---------------------------------------------------------------------------
def safe_resolve(root: Path, rel: str) -> Path:
    """Resolve `rel` under `root`, rejecting traversal attempts."""
    rel = (rel or "").strip()
    if rel in ("", ".", "/"):
        return root.resolve()
    candidate = Path(rel).expanduser()
    if candidate.is_absolute():
        # allow absolute paths that simply live inside the root
        resolved = candidate.resolve()
    else:
        resolved = (root / candidate).resolve()
    root_resolved = root.resolve()
    if resolved != root_resolved and root_resolved not in resolved.parents:
        raise MediaError("Path is outside the allowed media root")
    return resolved


def browse(root: Path, rel: str, mode: str) -> dict:
    """mode = 'files' (audio files only) | 'folders' (directories only)."""
    target = safe_resolve(root, rel)
    if not target.exists():
        raise MediaError(f"Path does not exist: {target}")
    if not target.is_dir():
        raise MediaError(f"Not a directory: {target}")

    entries = []
    if mode == "files":
        # directories are listed too so the operator can drill down; audio
        # files get the selectable entries
        for p in sorted(target.iterdir(), key=lambda x: (x.is_file(), x.name.lower())):
            if p.is_dir():
                entries.append({
                    "name": p.name,
                    "path": str(p),
                    "isDir": True,
                    "ext": "",
                    "size": 0,
                })
            elif p.is_file() and p.suffix.lower() in config.AUDIO_EXTENSIONS:
                entries.append({
                    "name": p.name,
                    "path": str(p),
                    "isDir": False,
                    "ext": p.suffix.lower().lstrip("."),
                    "size": p.stat().st_size,
                })
    elif mode == "folders":
        for p in sorted(target.iterdir(), key=lambda x: x.name.lower()):
            if p.is_dir():
                entries.append({
                    "name": p.name,
                    "path": str(p),
                    "isDir": True,
                    "ext": "",
                    "size": 0,
                })
    else:
        raise MediaError("mode must be 'files' or 'folders'")

    return {
        "path": str(target),
        "relativePath": str(target.relative_to(root_resolved(root))) if _within(target, root) else str(target),
        "mode": mode,
        "entries": entries,
    }


def root_resolved(root: Path) -> Path:
    return root.resolve()


def _within(child: Path, root: Path) -> bool:
    try:
        child.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def collect_audio_files(paths: list[str]) -> list[Path]:
    """Expand selected folders into concrete audio files (recursive)."""
    out: list[Path] = []
    for raw in paths:
        p = safe_resolve(config.MEDIA_ROOT, raw)
        if p.is_dir():
            for f in sorted(p.rglob("*")):
                if f.is_file() and f.suffix.lower() in config.AUDIO_EXTENSIONS:
                    out.append(f)
        elif p.is_file() and p.suffix.lower() in config.AUDIO_EXTENSIONS:
            out.append(p)
    # de-dup while preserving order
    seen = set()
    uniq = []
    for p in out:
        if str(p) not in seen:
            seen.add(str(p))
            uniq.append(p)
    return uniq


# ---------------------------------------------------------------------------
# ffprobe metadata + waveform peaks
# ---------------------------------------------------------------------------
def probe_file(path: Path) -> dict:
    """Return {duration_sec, tags} using ffprobe (instruction.txt 3.A)."""
    cmd = [
        config.FFPROBE_BIN, "-v", "quiet", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    try:
        raw = subprocess.run(cmd, capture_output=True, timeout=60)
        data = json.loads(raw.stdout.decode("utf-8", "replace") or "{}")
    except Exception as exc:
        raise MediaError(f"ffprobe failed for {path.name}: {exc}") from exc

    fmt = data.get("format", {})
    duration = 0.0
    try:
        duration = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        for s in data.get("streams", []):
            try:
                duration = float(s.get("duration") or 0.0)
                if duration > 0:
                    break
            except (TypeError, ValueError):
                continue

    tags = fmt.get("tags", {}) or {}
    # ID3 tags can hide inside stream tags too
    for s in data.get("streams", []):
        for k, v in (s.get("tags") or {}).items():
            tags.setdefault(k, v)

    def tag(*names: str) -> str:
        for n in names:
            for tk, tv in tags.items():
                if tk.lower() == n.lower():
                    return str(tv)
        return ""

    return {
        "duration_sec": round(duration, 3),
        "artist": tag("artist", "performer", "album_artist"),
        "title": tag("title"),
        "album": tag("album"),
        "year": tag("date", "year", "TDRC")[:4],
        "comment": tag("comment", "description"),
    }


def compute_peaks(path: Path, buckets: int = 220) -> list[float]:
    """Decode to mono 8 kHz and build a ~220-bucket 0..1 peak envelope."""
    cmd = [
        config.FFMPEG_BIN, "-v", "quiet",
        "-i", str(path),
        "-vn", "-ac", "1", "-ar", "8000",
        "-f", "s16le", "pipe:1",
    ]
    try:
        raw = subprocess.run(cmd, capture_output=True, timeout=180)
        data = raw.stdout
    except Exception:
        return [0.0] * buckets
    total = len(data) // 2
    if total == 0:
        return [0.0] * buckets
    peaks: list[float] = []
    import array
    samples = array.array("h")
    samples.frombytes(data[: total * 2])
    step = len(samples) / buckets
    for b in range(buckets):
        start = int(b * step)
        end = max(start + 1, int((b + 1) * step))
        chunk = samples[start:end]
        peak = 0
        for s in chunk:
            v = abs(int(s))
            if v > peak:
                peak = v
        peaks.append(round(min(1.0, peak / 32768.0), 4))
    # normalise so the loudest bucket reaches ~1.0 (keeps waveforms readable)
    mx = max(peaks) or 0.0
    if 0 < mx < 0.9:
        peaks = [round(min(1.0, p / mx), 4) for p in peaks]
    return peaks


def detect_silence(path: Path, threshold_db: float = -40.0,
                   min_duration: float = 0.3) -> list[dict]:
    """Detect silent sections with the ffmpeg `silencedetect` audio filter.

    Returns [{"start": float, "end": float, "duration": float}, ...] sorted by
    start.  The ORIGINAL file is never modified — analysis only reads it.
    Raises MediaError when the ffmpeg pass fails outright.
    """
    noise = f"{float(threshold_db):.1f}dB"
    dur_arg = f"{max(0.05, float(min_duration)):.2f}"
    cmd = [
        config.FFMPEG_BIN, "-hide_banner", "-nostats",
        "-i", str(path),
        "-af", f"silencedetect=noise={noise}:d={dur_arg}",
        "-f", "null", "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=300)
    except Exception as exc:
        raise MediaError(f"silence analysis failed for {path.name}: {exc}") from exc

    stderr = proc.stderr.decode("utf-8", "replace")
    if proc.returncode != 0 and "silence_start" not in stderr:
        raise MediaError(f"silence analysis failed for {path.name}: ffmpeg exit {proc.returncode}")

    segments: list[dict] = []
    pending_start: Optional[float] = None

    def _num(token: str) -> Optional[float]:
        try:
            return float(token.split(":", 1)[1].strip().rstrip("|").split()[0])
        except (ValueError, IndexError):
            return None

    for line in stderr.splitlines():
        if "silence_start:" in line:
            v = _num(line[line.index("silence_start:"):])
            if v is not None:
                pending_start = v
        elif "silence_end:" in line and pending_start is not None:
            rest = line[line.index("silence_end:"):]
            end = _num(rest)
            duration = None
            if "silence_duration:" in rest:
                duration = _num(rest[rest.index("silence_duration:"):])
            if end is not None:
                if duration is None:
                    duration = max(0.0, end - pending_start)
                segments.append({"start": round(pending_start, 3),
                                 "end": round(end, 3),
                                 "duration": round(duration, 3)})
            pending_start = None
    # EOF inside a silence run: ffmpeg prints silence_start without an end
    if pending_start is not None:
        segments.append({"start": round(pending_start, 3), "end": None, "duration": None})
    return segments


# ---------------------------------------------------------------------------
# HTTP range streaming (Track Tool scrubbing — instruction.txt 3.B)
# ---------------------------------------------------------------------------
def parse_range(header: Optional[str], size: int) -> Optional[tuple[int, int]]:
    """Parse 'bytes=start-end' -> inclusive (start, end) or None."""
    if not header or not header.strip().lower().startswith("bytes="):
        return None
    spec = header.split("=", 1)[1].strip()
    start_s, _, end_s = spec.partition("-")
    try:
        if start_s == "":                       # bytes=-500 -> suffix range
            suffix = int(end_s)
            if suffix <= 0:
                raise ValueError
            start = max(0, size - suffix)
            end = size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else size - 1
    except ValueError:
        raise MediaError("Malformed Range header")
    if start >= size or start < 0:
        raise MediaError("Range start out of bounds")
    end = min(end, size - 1)
    if end < start:
        raise MediaError("Range end before start")
    return start, end


def iter_file(path: Path, start: int, end: int):
    """Yield the byte range [start, end] in chunks."""
    with path.open("rb") as fh:
        fh.seek(start)
        remaining = end - start + 1
        while remaining > 0:
            chunk = fh.read(min(RANGE_CHUNK, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk
