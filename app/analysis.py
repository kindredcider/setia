"""Batch audio analysis worker — silence detection for imported tracks.

Runs strictly OFF the audio engine path: one daemon worker thread consumes a
queue of track uids and shells out to ffmpeg's `silencedetect` filter.  The
20 ms mixing loop never touches this module, so live playout performance is
unaffected (the analysis runs in its own subprocess + thread; DB writes are
single short UPDATE statements).

Silence profiles, resolved per track type:

* file_type_tags.silence_profile JSON {enabled, tolerance_sec, threshold_db}
* falls back to settings.playback.silence {enabled, toleranceSec, thresholdDb}

Results are stored on the track row (silence_points JSON + analysis_status)
and announced over the realtime bus as `analysis:updated` so every open UI
can refresh its markers without polling.
"""
from __future__ import annotations

import json
import queue
import threading
from pathlib import Path
from typing import Any, Callable, Optional

from . import config, media
from .db import db

# Never store more than this many segments per track (pathological files)
MAX_SEGMENTS = 250


def resolve_silence_profile(track_row, tags_by_id: dict[int, dict],
                            settings: dict) -> dict:
    """Effective silence settings for one track row (type profile > global)."""
    sil = (settings.get("playback", {}) or {}).get("silence", {}) or {}
    out = {
        "enabled": bool(sil.get("enabled", True)),
        "tolerance_sec": float(sil.get("toleranceSec", 2.0) or 2.0),
        "threshold_db": float(sil.get("thresholdDb", -40.0) or -40.0),
    }
    tag = tags_by_id.get(track_row["file_type_id"]) if track_row["file_type_id"] is not None else None
    raw = tag.get("silence_profile") if tag else None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    if isinstance(raw, dict):
        if "enabled" in raw and raw["enabled"] is not None:
            out["enabled"] = bool(raw["enabled"])
        if raw.get("tolerance_sec") is not None:
            out["tolerance_sec"] = float(raw["tolerance_sec"])
        if raw.get("threshold_db") is not None:
            out["threshold_db"] = float(raw["threshold_db"])
    return out


class AnalysisWorker:
    """Single-threaded background queue for silence analysis."""

    def __init__(self) -> None:
        self.q: "queue.Queue[str]" = queue.Queue()
        self.notifier: Optional[Callable[[dict], None]] = None   # set by main.py
        self.resync: Optional[Callable[[], None]] = None         # engine playlist refresh
        self._thread: Optional[threading.Thread] = None
        self._queued: set[str] = set()
        self._lock = threading.Lock()

    def start(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="audio-analysis", daemon=True)
            self._thread.start()

    def set_notifier(self, cb: Callable[[dict], None]) -> None:
        self.notifier = cb

    def set_resync(self, cb: Callable[[], None]) -> None:
        self.resync = cb

    def enqueue(self, uids: list[str]) -> int:
        """Schedule tracks for (re-)analysis; returns how many were queued."""
        n = 0
        for uid in uids:
            with self._lock:
                if uid in self._queued:
                    continue
                self._queued.add(uid)
            self.q.put(uid)
            n += 1
        return n

    def _emit(self, payload: dict) -> None:
        if self.notifier:
            try:
                self.notifier(payload)
            except Exception:
                pass

    def _run(self) -> None:
        while True:
            uid = self.q.get()
            with self._lock:
                self._queued.discard(uid)
            try:
                self._analyze_one(uid)
            except Exception as exc:            # never kill the worker
                try:
                    db.execute("UPDATE tracks SET analysis_status='failed' WHERE uid=?", (uid,))
                    db.log_event(f"Analysis failed for {uid}: {exc}", "warn")
                    self._emit({"uid": uid, "status": "failed", "silenceCount": 0})
                except Exception:
                    pass

    def _analyze_one(self, uid: str) -> None:
        row = db.query_one("SELECT * FROM tracks WHERE uid=?", (uid,))
        if row is None:
            return
        settings = db.get_settings()
        tags_by_id = {r["id"]: dict(r) for r in db.query_all("SELECT * FROM file_type_tags")}
        profile = resolve_silence_profile(row, tags_by_id, settings)

        if not profile["enabled"]:
            db.execute(
                "UPDATE tracks SET silence_points=NULL, analysis_status='unavailable' WHERE uid=?",
                (uid,))
            self._emit({"uid": uid, "status": "unavailable", "silenceCount": 0})
            return

        path = Path(row["file_path"])
        if not path.is_absolute():
            try:
                path = media.safe_resolve(config.MEDIA_ROOT, row["file_path"])
            except media.MediaError:
                path = Path(row["file_path"])
        if not path.exists() or not config.has_ffmpeg():
            db.execute("UPDATE tracks SET analysis_status='unavailable' WHERE uid=?", (uid,))
            self._emit({"uid": uid, "status": "unavailable", "silenceCount": 0})
            return

        try:
            segments = media.detect_silence(path, threshold_db=profile["threshold_db"],
                                            min_duration=0.3)
        except media.MediaError as exc:
            db.execute("UPDATE tracks SET analysis_status='failed' WHERE uid=?", (uid,))
            db.log_event(f"Analysis failed for {row['title']}: {exc}", "warn")
            self._emit({"uid": uid, "status": "failed", "silenceCount": 0})
            return

        segments = segments[:MAX_SEGMENTS]
        db.execute(
            "UPDATE tracks SET silence_points=?, analysis_status='done' WHERE uid=?",
            (json.dumps(segments), uid))
        # the engine keeps an in-memory playlist copy — refresh it so mix
        # triggering sees the new silence points immediately
        if self.resync:
            try:
                self.resync()
            except Exception:
                pass
        qualifying = [s for s in segments
                      if s.get("duration") is not None and s["duration"] >= profile["tolerance_sec"]]
        db.log_event(
            f"Silence analysis: {row['title']} — {len(segments)} silent section(s), "
            f"{len(qualifying)} beyond {profile['tolerance_sec']:.1f}s tolerance", "info")
        self._emit({"uid": uid, "status": "done",
                    "silenceCount": len(segments),
                    "qualifyingCount": len(qualifying)})


# module-level singleton (wired in main.py lifespan)
worker = AnalysisWorker()
