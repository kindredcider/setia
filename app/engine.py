"""Master Audio Engine — the 48 kHz / stereo / s16le mixing bus.

Blueprint (instruction.txt section 5) translated to Python:

* one 20 ms tick loop (960 samples/ch = 3840 bytes) paced with a monotonic
  clock, matching Opus/WebRTC frame sizes and the 20 Hz VU meter;
* Deck A / Deck B FFmpeg decoders feeding a per-deck ring buffer, mixed
  with per-file-type dB amp, crossfade curves (Linear / Parabola Down /
  Parabola Up), cart-wall ducking and optional mic talk-over ducking;
* 25 cart pads decoded on demand, summed into the same bus;
* stereo RMS VU measurement every tick;
* fan-out to every consumer (encoder worker queues, WebRTC frame taps);
* graceful degradation: without an FFmpeg binary (or a failing file) the
  deck switches to simulation mode so timers/VU/playhead keep running.
"""
from __future__ import annotations

import array
import json
import math
import queue
import subprocess
import sys
import threading
import time
from collections import deque
from typing import Any, Callable, Optional

from . import config
from .db import Database

# audioop was removed in Python 3.13 — fall back to a pure-python mixer.
try:
    import audioop  # type: ignore
    _HAVE_AUDIOOP = True
except ImportError:  # pragma: no cover
    _HAVE_AUDIOOP = False

SR = config.SAMPLE_RATE
FRAME_BYTES = config.BYTES_PER_FRAME
FRAME_SEC = config.FRAME_SEC

_CLAMP_LO, _CLAMP_HI = -32768, 32767


def _linear_from_db(db: float) -> float:
    """amp (dB) -> linear multiplier, per instruction.txt section 5 note."""
    return math.pow(10.0, (db or 0.0) / 20.0)


def crossfade_gains(progress: float, shape: str) -> tuple[float, float]:
    """Returns (out_gain, in_gain) for progress 0..1, matching the
    Settings -> Playback -> Fading -> Crossfade curve shape selector."""
    p = min(1.0, max(0.0, progress))
    if shape == "Parabola Down":
        return (1.0 - p) ** 2, p ** 2
    if shape == "Parabola Up":
        return 1.0 - p ** 2, 1.0 - (1.0 - p) ** 2
    return 1.0 - p, p  # Linear


def _mix_frames(sources: list[tuple[bytes, float]]) -> bytes:
    """Sum PCM frames with per-source gains, saturating to int16."""
    if not sources:
        return bytes(FRAME_BYTES)
    if _HAVE_AUDIOOP:
        acc: Optional[bytes] = None
        for data, gain in sources:
            scaled = data if gain == 1.0 else audioop.mul(data, 2, gain)
            acc = scaled if acc is None else audioop.add(acc, scaled, 2)
        return acc or bytes(FRAME_BYTES)
    # Pure-python fallback (works on any interpreter)
    mix = array.array("h", bytes(FRAME_BYTES))
    for data, gain in sources:
        a = array.array("h")
        a.frombytes(data)
        for i, s in enumerate(a):
            v = mix[i] + int(s * gain)
            if v > _CLAMP_HI:
                v = _CLAMP_HI
            elif v < _CLAMP_LO:
                v = _CLAMP_LO
            mix[i] = v
    if sys.byteorder == "big":
        mix.byteswap()
    return mix.tobytes()


def _measure_vu(buf: bytes) -> tuple[float, float]:
    """Stereo RMS -> dBFS (floor -60), as consumed by the 2x24 LED meter."""
    a = array.array("h")
    a.frombytes(buf)
    half = len(a) // 2
    if half == 0:
        return -60.0, -60.0
    sum_l = 0.0
    sum_r = 0.0
    for i in range(half):
        l = a[i * 2] / 32768.0
        r = a[i * 2 + 1] / 32768.0
        sum_l += l * l
        sum_r += r * r
    rms_l = math.sqrt(sum_l / half) or 1e-6
    rms_r = math.sqrt(sum_r / half) or 1e-6
    left = max(-60.0, 20.0 * math.log10(rms_l))
    right = max(-60.0, 20.0 * math.log10(rms_r))
    return left, right


class DeckState:
    """One decoder channel (playlist deck A/B or a cart pad)."""

    def __init__(self, kind: str = "deck", pad_key: str = "") -> None:
        self.kind = kind              # 'deck' | 'cart'
        self.pad_key = pad_key
        self.track: Optional[dict] = None
        self.proc: Optional[subprocess.Popen] = None
        self.buf = bytearray()
        self.lock = threading.Lock()
        self.decoder_done = False
        self.simulated = False        # True -> advance time without real audio
        self.elapsed = 0.0            # seconds of audio consumed
        self.playing = False          # consuming frames right now?
        self.exhausted = False        # decoder EOF and buffer drained
        self.pending_action: Optional[tuple[str, float]] = None  # ('stop'|'pause', sec_left)
        self.action_total = 0.0
        self.fade_in_left = 0.0       # cart wall fade-in
        self.amp_linear = 1.0
        self.drops = 0
        # Release 1.0.0 mix triggering (active playlist deck only)
        self.sil_run = 0.0            # seconds the deck level stayed below the silence threshold
        self.lvl_run = 0.0            # seconds below the per-track `Trigger Mix At` gate
        self.last_level_db: Optional[float] = None

    # ---- buffer plumbing ----------------------------------------------------
    def append(self, chunk: bytes) -> None:
        with self.lock:
            self.buf.extend(chunk)

    def take_frame(self) -> Optional[bytes]:
        """Pop one 3840-byte frame. None = underrun/EOF, '' sentinel unused."""
        with self.lock:
            if len(self.buf) >= FRAME_BYTES:
                frame = bytes(self.buf[:FRAME_BYTES])
                del self.buf[:FRAME_BYTES]
                return frame
            return None

    def buffered_frames(self) -> int:
        with self.lock:
            return len(self.buf) // FRAME_BYTES

    def close(self) -> None:
        if self.proc is not None:
            try:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
            except Exception:
                pass
            self.proc = None
        with self.lock:
            self.buf.clear()
        self.decoder_done = True
        self.exhausted = True
        self.playing = False
        self.pending_action = None


class EngineOutput:
    """Bounded, non-blocking frame sink feeding one encoder FFmpeg stdin."""

    def __init__(self, name: str, sink: Callable[[bytes], None],
                 on_error: Callable[[str, Exception], None]) -> None:
        self.name = name
        self.sink = sink
        self.on_error = on_error
        self.q: "queue.Queue[Optional[bytes]]" = queue.Queue(maxsize=50)
        self.dropped = 0
        self.closed = threading.Event()
        self.thread = threading.Thread(target=self._run, name=f"out-{name}", daemon=True)
        self.thread.start()

    def push(self, frame: bytes) -> None:
        if self.closed.is_set():
            return
        try:
            self.q.put_nowait(frame)
        except queue.Full:
            try:
                self.q.get_nowait()      # drop oldest, keep the bus real-time
                self.dropped += 1
                self.q.put_nowait(frame)
            except Exception:
                pass

    def _run(self) -> None:
        while not self.closed.is_set():
            try:
                frame = self.q.get(timeout=0.25)
            except queue.Empty:
                continue
            if frame is None:
                return
            try:
                self.sink(frame)
            except Exception as exc:       # encoder died -> notify owner
                self.on_error(self.name, exc)
                return

    def close(self) -> None:
        self.closed.set()
        try:
            self.q.put_nowait(None)
        except Exception:
            pass


class FrameTap:
    """Latest-frame slot for a WebRTC monitor consumer (non-blocking)."""

    def __init__(self) -> None:
        self._dq: deque[bytes] = deque(maxlen=5)

    def push(self, frame: bytes) -> None:
        self._dq.append(frame)

    def latest(self) -> Optional[bytes]:
        return self._dq[-1] if self._dq else None


class MasterAudioEngine:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.lock = threading.RLock()

        self.decks: dict[str, DeckState] = {"A": DeckState("deck", "A"),
                                            "B": DeckState("deck", "B")}
        self.carts: dict[str, DeckState] = {}
        self.active_key = "A"
        self.fade: Optional[dict] = None          # {out_key, total_frames, frames_done, shape}

        self.playlist: list[dict] = []            # [{uid, enabled, track:{...}}]
        self.active_index = -1
        self.status = "stopped"                   # stopped | playing | paused
        self.master_volume = 1.0

        # per-track-type crossfade/mix + silence profiles (camelCase JSON keys)
        self.type_profiles: dict[int, dict] = {}
        self.sync_type_profiles()

        self.mic_buf = bytearray()
        self.mic_lock = threading.Lock()
        self.mic_last_seen = 0.0

        self.outputs: dict[str, EngineOutput] = {}
        self.taps: dict[str, FrameTap] = {}

        self.cart_pads: dict[str, Optional[dict]] = {}
        self.settings = self.db.get_settings()
        self.simulation = not config.has_ffmpeg()
        self.meter = {"vuLeftDb": -60.0, "vuRightDb": -60.0}

        self.event_queue: "queue.Queue[dict]" = queue.Queue(maxsize=1000)
        self.metadata_listeners: list[Callable[[dict], None]] = []

        self._running = True
        self._thread = threading.Thread(target=self._loop, name="audio-engine", daemon=True)
        self._thread.start()

    # =====================================================================
    # Public transport API (called from FastAPI handlers)
    # =====================================================================
    def play(self, index: Optional[int] = None) -> dict:
        with self.lock:
            if not self.playlist:
                return {"ok": False, "error": "Playlist is empty", "state": self.snapshot()}
            if self.status == "paused" and index is None:
                d = self.decks[self.active_key]
                d.playing = True
                d.pending_action = None
                self.status = "playing"
                self._emit_state("Resumed playout")
                return {"ok": True, "state": self.snapshot()}

            if index is None:
                index = self.active_index if self.active_index >= 0 else self._first_enabled()
            if index is None:
                return {"ok": False, "error": "No enabled tracks to play", "state": self.snapshot()}
            if index < 0 or index >= len(self.playlist):
                return {"ok": False, "error": "Index out of range", "state": self.snapshot()}
            if not self.playlist[index].get("enabled", True):
                return {"ok": False, "error": "Track is disabled", "state": self.snapshot()}

            self._start_track(index)
            return {"ok": True, "state": self.snapshot()}

    def pause(self) -> dict:
        with self.lock:
            if self.status != "playing":
                return {"ok": True, "state": self.snapshot()}
            d = self.decks[self.active_key]
            sec = self._fade_setting("fadeOutOnPauseSec", 0.2)
            if sec > 0:
                d.pending_action = ("pause", sec)
                d.action_total = sec
            else:
                d.playing = False
                self.status = "paused"
            self._emit_state("Playout paused")
            return {"ok": True, "state": self.snapshot()}

    def stop(self) -> dict:
        with self.lock:
            if self.status == "stopped":
                return {"ok": True, "state": self.snapshot()}
            sec = self._fade_setting("fadeOutOnStopSec", 1.0)
            d = self.decks[self.active_key]
            other = self.decks["B" if self.active_key == "A" else "A"]
            if sec > 0 and (d.playing or other.playing):
                d.pending_action = ("stop", sec)
                d.action_total = sec
                if other.playing:
                    other.pending_action = ("stop", sec)
                    other.action_total = sec
                self.status = "stopping"
            else:
                self._unload_deck("A")
                self._unload_deck("B")
                self.fade = None
                self.status = "stopped"
            self._emit_state("Playout stopped")
            return {"ok": True, "state": self.snapshot()}

    def next(self) -> dict:
        with self.lock:
            target = self._next_enabled(self.active_index)
            if target is None:
                return {"ok": False, "error": "No next track", "state": self.snapshot()}
            return self.play(target)

    def prev(self) -> dict:
        with self.lock:
            target = self._prev_enabled(self.active_index)
            if target is None:
                return {"ok": False, "error": "No previous track", "state": self.snapshot()}
            return self.play(target)

    def set_volume(self, volume: float) -> dict:
        with self.lock:
            self.master_volume = min(1.0, max(0.0, float(volume)))
            return {"ok": True, "volume": self.master_volume}

    # ---- carts ------------------------------------------------------------
    def trigger_cart(self, pad_key: str, track: dict) -> dict:
        with self.lock:
            old = self.carts.get(pad_key)
            if old is not None:
                self._unload_cart(pad_key)
            deck = DeckState("cart", pad_key)
            deck.track = track
            deck.amp_linear = _linear_from_db(track.get("amp_db", 0.0))
            deck.fade_in_left = self._cart_setting("cartFadeInSec", 0.1)
            started = self._spawn_decoder(deck, 0.0)
            if not started:
                deck.simulated = True
                deck.playing = True
            else:
                deck.playing = True
            self.carts[pad_key] = deck
            self._emit_event(f"Cart pad {pad_key} triggered: {track.get('title', '')}", "info")
            return {"ok": True, "padKey": pad_key, "active": True}

    def stop_cart(self, pad_key: str) -> dict:
        with self.lock:
            if pad_key not in self.carts:
                return {"ok": False, "error": "Cart not active", "padKey": pad_key}
            sec = self._cart_setting("cartFadeOutSec", 0.5)
            deck = self.carts[pad_key]
            if sec > 0:
                deck.pending_action = ("cartstop", sec)
                deck.action_total = sec
            else:
                self._unload_cart(pad_key)
            self._emit_event(f"Cart pad {pad_key} stopped", "info")
            return {"ok": True, "padKey": pad_key}

    def stop_all_carts(self) -> dict:
        with self.lock:
            for key in list(self.carts.keys()):
                self.stop_cart(key)
            return {"ok": True}

    # ---- plumbing for other services ---------------------------------------
    def add_output(self, name: str, sink: Callable[[bytes], None],
                   on_error: Callable[[str, Exception], None]) -> EngineOutput:
        out = EngineOutput(name, sink, on_error)
        self.outputs[name] = out
        return out

    def remove_output(self, name: str) -> None:
        out = self.outputs.pop(name, None)
        if out:
            out.close()

    def add_tap(self, name: str) -> FrameTap:
        tap = FrameTap()
        self.taps[name] = tap
        return tap

    def remove_tap(self, name: str) -> None:
        self.taps.pop(name, None)

    def push_mic(self, data: bytes) -> None:
        with self.mic_lock:
            self.mic_buf.extend(data)
            # ring-buffer cap: 1 second of audio (192000 bytes)
            if len(self.mic_buf) > SR * 4:
                del self.mic_buf[: len(self.mic_buf) - SR * 4]
        self.mic_last_seen = time.time()

    def set_metadata_listener(self, cb: Callable[[dict], None]) -> None:
        self.metadata_listeners.append(cb)

    def pop_event(self) -> Optional[dict]:
        try:
            return self.event_queue.get_nowait()
        except queue.Empty:
            return None

    # =====================================================================
    # Sync methods (called by the API layer after DB mutations)
    # =====================================================================
    def sync_playlist(self, items: list[dict]) -> None:
        with self.lock:
            self.playlist = items
            if self.active_index >= len(items):
                self.active_index = len(items) - 1

    def sync_carts(self, pads: dict[str, Optional[dict]]) -> None:
        with self.lock:
            self.cart_pads = pads

    def sync_settings(self, settings: dict) -> None:
        with self.lock:
            self.settings = settings

    def sync_type_profiles(self) -> None:
        """Cache file_type_tags.mix_profile / silence_profile for mix resolution."""
        profs: dict[int, dict] = {}
        for row in self.db.query_all("SELECT id, mix_profile, silence_profile FROM file_type_tags"):
            entry: dict[str, Any] = {}
            for col in ("mix_profile", "silence_profile"):
                raw = row[col]
                if raw:
                    try:
                        parsed = json.loads(raw)
                        if isinstance(parsed, dict):
                            entry.update(parsed)
                    except ValueError:
                        pass
            profs[row["id"]] = entry
        with self.lock:
            self.type_profiles = profs

    def sync_track_fields(self, uid: str, fields: dict) -> None:
        """Live-update a playing deck when a track's metadata/type changes."""
        with self.lock:
            for deck in list(self.decks.values()) + list(self.carts.values()):
                if deck.track and deck.track.get("uid") == uid:
                    if "amp_db" in fields:
                        deck.track["amp_db"] = fields["amp_db"]
                        deck.amp_linear = _linear_from_db(fields["amp_db"])
                    for k in ("title", "artist", "file_type_id", "fade_in_sec", "fade_out_sec",
                              "mix_point_sec", "trigger_mix_at_db", "start_fade_out_on_mix",
                              "override_prev_mix_point", "silence_points"):
                        if k in fields:
                            deck.track[k] = fields[k]
                    deck.sil_run = 0.0
                    deck.lvl_run = 0.0

    def active_uids(self) -> list[str]:
        """Track uids currently loaded on any deck or cart (batch-edit protection)."""
        with self.lock:
            out: list[str] = []
            for deck in list(self.decks.values()) + list(self.carts.values()):
                if deck.track and deck.track.get("uid"):
                    out.append(deck.track["uid"])
            return out

    # =====================================================================
    # Snapshot for telemetry / REST
    # =====================================================================
    def snapshot(self) -> dict:
        with self.lock:
            d = self.decks[self.active_key]
            current = dict(d.track) if d.track else None
            nxt = None
            after = None
            nidx = self._next_enabled(self.active_index)
            if nidx is not None:
                nxt = self.playlist[nidx]["track"]
                aidx = self._next_enabled(nidx)
                if aidx is not None:
                    after = self.playlist[aidx]["track"]
            duration = (current or {}).get("duration_sec", 0.0) or 0.0
            elapsed = d.elapsed if current else 0.0
            remaining = max(0.0, duration - elapsed) if current else 0.0

            # remaining program time from the current playhead to playlist end
            total_left = remaining
            i = self._next_enabled(self.active_index)
            while i is not None:
                total_left += self.playlist[i]["track"].get("duration_sec", 0.0)
                i = self._next_enabled(i)

            st = self.status
            if st == "stopping":
                st = "playing"
            return {
                "status": st,
                "deck": self.active_key,
                "activeIndex": self.active_index,
                "crossfading": self.fade is not None,
                "current": current,
                "next": nxt,
                "nextIndex": nidx,
                "elapsedSec": round(elapsed, 3),
                "durationSec": round(duration, 3),
                "remainingSec": round(remaining, 3),
                "playingTimeLeftSec": round(total_left, 3),
                "activeCarts": sorted(self.carts.keys()),
                "masterVolume": self.master_volume,
                "simulation": self.simulation,
                # crossfade & mix visualisation payloads (markers on the deck waves)
                "currentMix": self._mix_info_for(current, nxt),
                "nextMix": self._mix_info_for(nxt, after),
            }

    def get_meter(self) -> dict:
        with self.lock:
            d = self.decks[self.active_key]
            buffered_sec = d.buffered_frames() * FRAME_SEC
            duration = (d.track or {}).get("duration_sec") or 0.0
            pct = min(1.0, d.elapsed / duration) if duration > 0 else 0.0
            return {
                "vuLeftDb": self.meter["vuLeftDb"],
                "vuRightDb": self.meter["vuRightDb"],
                "elapsedSec": round(d.elapsed, 3),
                "playheadPct": round(pct, 4),
                "bufferPct": round(min(100.0, buffered_sec / 1.0 * 100.0), 1),
                "status": "playing" if self.status == "stopping" else self.status,
                "activeCarts": sorted(self.carts.keys()),
            }

    # =====================================================================
    # Internals
    # =====================================================================
    @staticmethod
    def _to_float(value: Any, default: float) -> float:
        """Numeric coercion that HONOURS an explicit 0 (unlike `value or default`,
        which silently replaced user-configured zeros with the default)."""
        try:
            return float(value)
        except (TypeError, ValueError):
            return float(default)

    def _fade_setting(self, name: str, default: float) -> float:
        raw = (self.settings.get("playback", {}).get("fading", {}) or {}).get(name, default)
        return self._to_float(raw, default)

    def _fade_shape(self) -> str:
        shape = (self.settings.get("playback", {}).get("fading", {}) or {}).get("crossfadeCurveShape", "Linear")
        return str(shape) if shape else "Linear"

    def _cart_setting(self, name: str, default: float) -> float:
        cw = self.settings.get("cartwall", {}) or {}
        return self._to_float(cw.get(name, default), default)

    # ------------------------------------------------------------------
    # Release 1.0.0 — per-track / per-type crossfade & mix resolution
    # ------------------------------------------------------------------
    def _track_mix_value(self, track: Optional[dict], snake: str, camel: str) -> Any:
        """Track column first, then its file-type profile, else None (= inherit)."""
        if track and track.get(snake) is not None:
            return track.get(snake)
        prof = self.type_profiles.get((track or {}).get("file_type_id")) or {}
        return prof.get(camel)

    def _silence_profile(self, track: Optional[dict]) -> dict:
        """Effective silence-detection settings (type profile > global default)."""
        sil = (self.settings.get("playback", {}) or {}).get("silence", {}) or {}
        out = {
            "enabled": bool(sil.get("enabled", True)),
            "tolerance_sec": self._to_float(sil.get("toleranceSec", 2.0), 2.0),
            "threshold_db": self._to_float(sil.get("thresholdDb", -40.0), -40.0),
        }
        prof = self.type_profiles.get((track or {}).get("file_type_id")) or {}
        if prof.get("enabled") is not None:
            out["enabled"] = bool(prof["enabled"])
        if prof.get("toleranceSec") is not None:
            out["tolerance_sec"] = self._to_float(prof["toleranceSec"], out["tolerance_sec"])
        if prof.get("thresholdDb") is not None:
            out["threshold_db"] = self._to_float(prof["thresholdDb"], out["threshold_db"])
        return out

    def _effective_mix_point(self, out_track: Optional[dict], in_track: Optional[dict]) -> float:
        """Seconds from the END of the outgoing track where the mix triggers.

        The incoming track may override the outgoing track's mix point
        (overridePrevMixPoint); with no explicit configuration anywhere the
        default is the longest fade involved, at least the global
        'fade out on next' setting (legacy behaviour preserved).
        """
        g = self._fade_setting("fadeOutOnNextSec", 1.5)
        mp = self._track_mix_value(out_track, "mix_point_sec", "mixPointSec")
        if in_track:
            ov = self._track_mix_value(in_track, "override_prev_mix_point", "overridePrevMixPoint")
            if ov is not None and int(ov) == 1:
                inc_mp = self._track_mix_value(in_track, "mix_point_sec", "mixPointSec")
                if inc_mp is not None:
                    mp = inc_mp
        if mp is not None and self._to_float(mp, 0.0) > 0:
            return self._to_float(mp, g)
        vals = [g]
        fo = self._track_mix_value(out_track, "fade_out_sec", "fadeOutSec")
        if fo is not None:
            vals.append(self._to_float(fo, g))
        if in_track:
            fi = self._track_mix_value(in_track, "fade_in_sec", "fadeInSec")
            if fi is not None:
                vals.append(self._to_float(fi, g))
        return max(vals)

    def _resolved_fade(self, track: Optional[dict], snake: str, camel: str, default: float) -> float:
        v = self._track_mix_value(track, snake, camel)
        return self._to_float(v, default) if v is not None else float(default)

    def _silence_trigger_due(self, track: Optional[dict], elapsed: float,
                             sil: dict, dur: float) -> bool:
        """True when the playhead has reached an analysed silence mix point."""
        pts = (track or {}).get("silence_points")
        if not pts:
            return False
        if isinstance(pts, str):
            try:
                pts = json.loads(pts)
            except ValueError:
                return False
        tol = sil["tolerance_sec"]
        for seg in pts:
            if not isinstance(seg, dict):
                continue
            start = seg.get("start")
            if start is None:
                continue
            length = seg.get("duration")
            if length is None:
                end = seg.get("end")
                length = (end - start) if end is not None else max(0.0, dur - start)
            if length + 1e-6 < tol:
                continue
            trigger_at = start + tol
            if dur > 0:
                trigger_at = min(trigger_at, dur)
            if elapsed + 1e-6 >= trigger_at:
                return True
        return False

    def _mix_info_for(self, out_track: Optional[dict], in_track: Optional[dict]) -> Optional[dict]:
        """Resolved crossfade/mix payload for the deck visualisation markers."""
        if not out_track:
            return None
        g = self._fade_setting("fadeOutOnNextSec", 1.5)
        sil = self._silence_profile(out_track)
        mp = self._effective_mix_point(out_track, in_track)
        fi = self._resolved_fade(in_track, "fade_in_sec", "fadeInSec", g) if in_track else g
        fo = self._resolved_fade(out_track, "fade_out_sec", "fadeOutSec", g)
        tmix = self._track_mix_value(out_track, "trigger_mix_at_db", "triggerMixAtDb")
        dur = self._to_float(out_track.get("duration_sec"), 0.0)

        points = []
        if sil["enabled"]:
            raw = out_track.get("silence_points") or []
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except ValueError:
                    raw = []
            for seg in raw:
                if not isinstance(seg, dict) or seg.get("start") is None:
                    continue
                length = seg.get("duration")
                if length is None:
                    end = seg.get("end")
                    length = (end - seg["start"]) if end is not None else max(0.0, dur - seg["start"])
                if length + 1e-6 < sil["tolerance_sec"]:
                    continue
                trigger_at = seg["start"] + sil["tolerance_sec"]
                if dur > 0:
                    trigger_at = min(trigger_at, dur)
                points.append({"start": round(seg["start"], 3),
                               "triggerAt": round(trigger_at, 3),
                               "duration": round(length, 3)})
                if len(points) >= 50:
                    break
        return {
            "mixPointSec": round(mp, 3),
            "fadeInSec": round(fi, 3),
            "fadeOutSec": round(fo, 3),
            "triggerMixAtDb": float(tmix) if tmix is not None else None,
            "silenceEnabled": sil["enabled"],
            "silenceToleranceSec": round(sil["tolerance_sec"], 3),
            "silenceThresholdDb": round(sil["threshold_db"], 1),
            "silencePoints": points,
        }

    @staticmethod
    def _frame_rms_db(buf: bytes) -> float:
        """RMS dBFS of one s16le stereo frame (used by level/silence gates)."""
        a = array.array("h")
        usable = len(buf) - (len(buf) % 2)
        a.frombytes(buf[:usable])
        if not a:
            return -120.0
        acc = 0.0
        for s in a:
            f = s / 32768.0
            acc += f * f
        rms = math.sqrt(acc / len(a)) or 1e-6
        return max(-120.0, 20.0 * math.log10(rms))

    def _first_enabled(self) -> Optional[int]:
        for i, item in enumerate(self.playlist):
            if item.get("enabled", True):
                return i
        return None

    def _next_enabled(self, index: int) -> Optional[int]:
        for i in range(index + 1, len(self.playlist)):
            if self.playlist[i].get("enabled", True):
                return i
        return None

    def _prev_enabled(self, index: int) -> Optional[int]:
        for i in range(index - 1, -1, -1):
            if self.playlist[i].get("enabled", True):
                return i
        return None

    def _emit_event(self, message: str, level: str = "info") -> None:
        self.db.log_event(message, level)
        try:
            self.event_queue.put_nowait({"type": "eventlog:append", "data": {"message": message, "level": level}})
        except queue.Full:
            pass

    def _emit_state(self, message: str) -> None:
        self._emit_event(message, "info")
        self._broadcast_state()

    def _broadcast_state(self) -> None:
        """Push a playout:state snapshot without logging an event."""
        try:
            self.event_queue.put_nowait({"type": "playout:state", "data": self.snapshot()})
        except queue.Full:
            pass

    def _notify_track_started(self, track: dict) -> None:
        payload = dict(track)
        for cb in list(self.metadata_listeners):
            try:
                cb(payload)
            except Exception:
                pass

    def _start_track(self, index: int, mix: Optional[dict] = None) -> None:
        """Route the playlist cursor to `index`, crossfading if required.

        mix=None -> legacy behaviour (global `fadeOutOnNextSec` on both decks).
        mix={fade_in, fade_out, start_fade_out, shape, reason} -> Release 1.0.0
        per-track mix: decoupled fade-in (incoming) / fade-out (outgoing)
        durations, and the option to leave the outgoing track un-faded until
        it ends naturally.
        """
        item = self.playlist[index]
        track = item["track"]
        out_key = self.active_key
        out_deck = self.decks[out_key]
        outgoing_alive = out_deck.playing and not out_deck.exhausted

        if mix is None:
            fade_sec = self._fade_setting("fadeOutOnNextSec", 1.5)
            mix = ({"fade_in": fade_sec, "fade_out": fade_sec, "start_fade_out": True,
                    "shape": self._fade_shape(), "reason": "manual"}
                   if outgoing_alive and fade_sec > 0 else None)

        crossed = False
        if outgoing_alive and mix:
            in_key = "B" if out_key == "A" else "A"
            in_deck = self.decks[in_key]
            self._unload_deck(in_key)
            in_deck.track = dict(track)
            in_deck.amp_linear = _linear_from_db(track.get("amp_db", 0.0))
            in_deck.sil_run = 0.0
            in_deck.lvl_run = 0.0
            started = self._spawn_decoder(in_deck, 0.0)
            in_deck.simulated = not started
            in_deck.playing = True
            in_deck.exhausted = False
            fade_in = max(0.0, self._to_float(mix.get("fade_in"), 0.0))
            fade_out = max(0.0, self._to_float(mix.get("fade_out"), 0.0))
            in_frames = int(round(fade_in / FRAME_SEC))
            # start_fade_out=False -> the outgoing track keeps full volume and
            # simply ends naturally under the new track
            out_frames = int(round(fade_out / FRAME_SEC)) if mix.get("start_fade_out", True) else 0
            total_frames = max(in_frames, out_frames)
            if total_frames > 0:
                self.fade = {"out_key": out_key, "total_frames": total_frames,
                             "frames_done": 0, "shape": mix.get("shape", "Linear"),
                             "in_frames": in_frames, "out_frames": out_frames}
            else:
                self.fade = None
            self.active_key = in_key
            crossed = True
        if not crossed:
            self._unload_deck("A")
            self._unload_deck("B")
            self.fade = None
            self.active_key = "A"
            d = self.decks["A"]
            d.track = dict(track)
            d.amp_linear = _linear_from_db(track.get("amp_db", 0.0))
            d.sil_run = 0.0
            d.lvl_run = 0.0
            started = self._spawn_decoder(d, 0.0)
            d.simulated = not started
            d.playing = True
            d.exhausted = False

        self.active_index = index
        self.status = "playing"
        title = f"{track.get('artist', '')} - {track.get('title', '')}".strip(" -") or track.get("uid", "")
        reason = (mix or {}).get("reason") if mix else None
        label = f" ({reason} mix)" if reason and reason != "manual" else ""
        if self.simulation:
            self._emit_event(f"ON AIR (simulated): {title}{label}", "warn")
        else:
            self._emit_event(f"ON AIR: {title}{label}", "info")
        self._notify_track_started(dict(track))
        # tell every UI client the cursor/decks moved (auto-advance has no REST
        # response to piggyback on, so the WS push is the only notice)
        self._broadcast_state()

    def _begin_mix(self, nxt_idx: int, reason: str) -> None:
        """Trigger the next track NOW with both tracks' configured fades."""
        with self.lock:
            cur_item = self.playlist[self.active_index]
            nxt_item = self.playlist[nxt_idx]
            g = self._fade_setting("fadeOutOnNextSec", 1.5)
            fade_in = self._resolved_fade(nxt_item["track"], "fade_in_sec", "fadeInSec", g)
            fade_out = self._resolved_fade(cur_item["track"], "fade_out_sec", "fadeOutSec", g)
            sfo = self._track_mix_value(cur_item["track"], "start_fade_out_on_mix", "startFadeOutOnMix")
            start_fade_out = True if sfo is None else bool(int(sfo))
            self._start_track(nxt_idx, mix={
                "fade_in": fade_in,
                "fade_out": fade_out,
                "start_fade_out": start_fade_out,
                "shape": self._fade_shape(),
                "reason": reason,
            })

    def _spawn_decoder(self, deck: DeckState, start_sec: float) -> bool:
        """Spawn an FFmpeg s16le/48k/stereo decoder; False -> simulation mode."""
        if self.simulation or not deck.track:
            return False
        path = deck.track.get("file_path", "")
        try:
            if not path or not os_path_exists(path):
                return False
            cmd = [
                config.FFMPEG_BIN, "-loglevel", "error",
                "-ss", f"{max(0.0, start_sec):.3f}",
                "-i", path,
                "-vn",
                "-f", "s16le",
                "-acodec", "pcm_s16le",
                "-ar", str(SR),
                "-ac", "2",
                "pipe:1",
            ]
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
            deck.proc = proc
            deck.decoder_done = False
            threading.Thread(target=self._reader, args=(deck,), daemon=True).start()
            return True
        except Exception:
            return False

    def _reader(self, deck: DeckState) -> None:
        proc = deck.proc
        assert proc and proc.stdout
        try:
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                deck.append(chunk)
        except Exception:
            pass
        deck.decoder_done = True

    def _unload_deck(self, key: str) -> None:
        d = self.decks[key]
        d.close()
        d.track = None
        d.elapsed = 0.0
        d.exhausted = False
        d.decoder_done = False
        d.simulated = False

    def _unload_cart(self, pad_key: str) -> None:
        d = self.carts.pop(pad_key, None)
        if d:
            d.close()

    # ------------------------------------------------------------------
    # The 20 ms tick loop
    # ------------------------------------------------------------------
    def _loop(self) -> None:
        interval = FRAME_SEC
        next_tick = time.perf_counter() + interval
        while self._running:
            try:
                self._tick()
            except Exception as exc:  # never let the bus die
                try:
                    self.db.log_event(f"Engine tick error: {exc}", "error")
                except Exception:
                    pass
            now = time.perf_counter()
            delay = next_tick - now
            if delay > 0:
                time.sleep(delay)
            elif delay < -0.5:  # resync after a long stall (e.g. laptop sleep)
                next_tick = time.perf_counter()
            next_tick += interval

    def _tick(self) -> None:
        sources: list[tuple[bytes, float]] = []

        with self.lock:
            duck = 1.0
            if self.carts and (self.settings.get("cartwall", {}) or {}).get("enableDucking", True):
                duck = self._to_float((self.settings.get("cartwall", {}) or {}).get("duckPercent", 50), 50) / 100.0
            mic_duck_pct = self._to_float((self.settings.get("mic", {}) or {}).get("duckPercent", 100), 100)
            mic_active = (time.time() - self.mic_last_seen) < 0.5 and mic_duck_pct < 100
            deck_duck = duck * (mic_duck_pct / 100.0 if mic_active else 1.0)

            fade = self.fade
            og = ig = None
            if fade:
                fade["frames_done"] += 1
                in_frames = max(0, int(fade.get("in_frames", fade["total_frames"])))
                out_frames = max(0, int(fade.get("out_frames", fade["total_frames"])))
                if in_frames > 0:
                    ig = crossfade_gains(min(1.0, fade["frames_done"] / in_frames), fade["shape"])[1]
                if out_frames > 0:
                    og = crossfade_gains(min(1.0, fade["frames_done"] / out_frames), fade["shape"])[0]
                if fade["frames_done"] >= max(1, fade["total_frames"]):
                    if out_frames > 0:
                        self._unload_deck(fade["out_key"])
                    # out_frames == 0 -> the outgoing track keeps playing until
                    # its natural end (start_fade_out_on_mix = off)
                    self.fade = None
                    fade = None
                    self._broadcast_state()   # crossfading flag flips back to false

            for key, deck in self.decks.items():
                if not deck.playing or deck.track is None:
                    continue
                gain = deck.amp_linear * self.master_volume * deck_duck

                # ramp down while a stop/pause fade is pending
                if deck.pending_action:
                    action, left = deck.pending_action
                    total = deck.action_total or 0.001
                    progress = 1.0 - (left / total) if total > 0 else 1.0
                    gain *= max(0.0, 1.0 - progress)
                    left -= FRAME_SEC
                    if left <= 0:
                        if action == "stop":
                            self._unload_deck(key)
                            if self.status in ("stopping", "playing"):
                                self.status = "stopped"
                        elif action == "pause":
                            deck.playing = False
                            if self.status == "playing":
                                self.status = "paused"
                        deck.pending_action = None
                        continue
                    deck.pending_action = (action, left)

                if fade:
                    if key == fade["out_key"]:
                        if og is not None:
                            gain *= og
                    elif key == self.active_key:
                        if ig is not None:
                            gain *= ig

                # simulation mode: advance the timer without real audio
                if deck.simulated:
                    deck.elapsed += FRAME_SEC
                    dur = deck.track.get("duration_sec") or 0.0
                    if dur > 0 and deck.elapsed >= dur:
                        deck.exhausted = True
                        if deck is self.decks[self.active_key] and self.status == "playing":
                            self._handle_track_end()
                            return
                        self._unload_deck(key)     # old outgoing deck finished naturally
                        continue
                    continue

                frame = deck.take_frame()
                if frame is None:
                    if deck.decoder_done and deck.buffered_frames() == 0:
                        deck.exhausted = True
                        if deck is self.decks[self.active_key] and self.status == "playing":
                            self._handle_track_end()
                            return
                        if deck is not self.decks[self.active_key]:
                            self._unload_deck(key)   # old outgoing deck finished naturally
                    continue  # underrun: wait for the decoder to catch up
                deck.elapsed += FRAME_SEC

                # live level gates (Release 1.0.0): active deck only, real
                # audio only, and only while no mix/fade is in progress
                if (deck is self.decks[self.active_key] and self.fade is None
                        and self.status == "playing" and not deck.pending_action):
                    sil = self._silence_profile(deck.track)
                    tmix = self._track_mix_value(deck.track, "trigger_mix_at_db", "triggerMixAtDb")
                    if sil["enabled"] or tmix is not None:
                        lvl = self._frame_rms_db(frame)
                        deck.last_level_db = lvl
                        if sil["enabled"]:
                            if lvl <= sil["threshold_db"]:
                                deck.sil_run += FRAME_SEC
                            else:
                                deck.sil_run = 0.0
                        if tmix is not None:
                            if lvl <= float(tmix):
                                deck.lvl_run += FRAME_SEC
                            else:
                                deck.lvl_run = 0.0
                    else:
                        deck.sil_run = 0.0
                        deck.lvl_run = 0.0

                sources.append((frame, gain))

            # Crossfade & mix automation (Release 1.0.0): advance to the next
            # track at the configured mix point, at an analysed silence point,
            # when live audio goes silent for the tolerance, or when the level
            # drops under the track's 'Trigger Mix At' dB gate — always fading
            # the next track in on its own deck while the current one fades
            # out (or rides under it) per the user's crossfade rules.
            if self.fade is None and self.status == "playing" and (
                    self.settings.get("playback", {}) or {}).get("autoAdvance", True):
                self._maybe_trigger_mix(self.decks[self.active_key])

            # carts
            for pad_key, cart in list(self.carts.items()):
                if not cart.playing or cart.track is None:
                    continue
                gain = cart.amp_linear * self.master_volume
                if cart.fade_in_left > 0:
                    cart.fade_in_left = max(0.0, cart.fade_in_left - FRAME_SEC)
                    gain *= max(0.0, 1.0 - cart.fade_in_left / max(0.001, self._cart_setting("cartFadeInSec", 0.1)))
                if cart.pending_action:
                    action, left = cart.pending_action
                    total = cart.action_total or 0.001
                    progress = 1.0 - (left / total) if total > 0 else 1.0
                    gain *= max(0.0, 1.0 - progress)
                    left -= FRAME_SEC
                    if left <= 0:
                        if action == "cartstop":
                            self._unload_cart(pad_key)
                            continue
                        cart.pending_action = None
                    else:
                        cart.pending_action = (action, left)

                if cart.simulated:
                    cart.elapsed += FRAME_SEC
                    dur = cart.track.get("duration_sec") or 0.0
                    if dur > 0 and cart.elapsed >= dur:
                        self._unload_cart(pad_key)
                        self._emit_event(f"Cart pad {pad_key} finished", "info")
                    continue

                frame = cart.take_frame()
                if frame is None:
                    if cart.decoder_done and cart.buffered_frames() == 0:
                        self._unload_cart(pad_key)
                        self._emit_event(f"Cart pad {pad_key} finished", "info")
                    continue
                sources.append((frame, gain))

            # mic (summed at unity after program gain; mic gain from settings)
            mic_gain = _linear_from_db(self._to_float((self.settings.get("mic", {}) or {}).get("gainDb", 0.0), 0.0))
            with self.mic_lock:
                available = min(FRAME_BYTES, len(self.mic_buf))
                if available > 0:
                    mic_frame = bytes(self.mic_buf[:available])
                    del self.mic_buf[:available]
                    if available < FRAME_BYTES:
                        mic_frame += bytes(FRAME_BYTES - available)
                    sources.append((mic_frame, mic_gain))

            if not sources:
                idle = self.status in ("stopped", "paused")
                if idle and not (self.settings.get("playback", {}) or {}).get("silentOutputWhenIdle", True):
                    frame = None          # mute the bus entirely while idle
                else:
                    frame = bytes(FRAME_BYTES)  # digital zero-fill silence
            else:
                frame = _mix_frames(sources)

            if frame is not None:
                # simulated decks still show a plausible meter envelope
                if self.simulation and self.status == "playing":
                    frame = self._synthetic_frame()
                self._push_frame(frame)
                if self.simulation and self.status == "playing":
                    vu = self._synthetic_vu()
                else:
                    vu = _measure_vu(frame)
                self.meter = {"vuLeftDb": round(vu[0], 1), "vuRightDb": round(vu[1], 1)}
            else:
                self.meter = {"vuLeftDb": -60.0, "vuRightDb": -60.0}

    def _maybe_trigger_mix(self, d: DeckState) -> None:
        """Called once per tick while playing & idle-fade: decides whether the
        next track should start on the other deck right now."""
        if d.playing is False or d.pending_action or d.track is None:
            return
        nxt_idx = self._next_enabled(self.active_index)
        if nxt_idx is None:
            return
        cur = d.track
        sil = self._silence_profile(cur)
        dur = self._to_float(cur.get("duration_sec"), 0.0)

        # 1. analysed silence points (deterministic; works in simulation too)
        if sil["enabled"] and self._silence_trigger_due(cur, d.elapsed, sil, dur):
            self._begin_mix(nxt_idx, "silence")
            return

        # 2. live detection paths need real audio frames
        if not d.simulated:
            if sil["enabled"] and d.sil_run >= sil["tolerance_sec"]:
                self._begin_mix(nxt_idx, "live-silence")
                return
            tmix = self._track_mix_value(cur, "trigger_mix_at_db", "triggerMixAtDb")
            if tmix is not None and d.lvl_run >= 0.5:
                self._begin_mix(nxt_idx, "level")
                return

        # 3. time-based mix point (seconds from the end of the track)
        if dur > 0:
            remaining = dur - d.elapsed
            mp = self._effective_mix_point(cur, self.playlist[nxt_idx]["track"])
            if 0 < remaining <= mp:
                self._begin_mix(nxt_idx, "mix point")

    def _handle_track_end(self) -> None:
        d = self.decks[self.active_key]
        title = (d.track or {}).get("title", "")
        self._emit_event(f"Track finished: {title}", "info")
        d.close()
        d.track = None
        d.elapsed = 0.0
        d.exhausted = False
        if (self.settings.get("playback", {}) or {}).get("autoAdvance", True):
            nxt = self._next_enabled(self.active_index)
            if nxt is not None:
                self._start_track(nxt)
                return
        self.status = "stopped"
        self._emit_state("Playout ended (no more enabled tracks)")

    def _push_frame(self, frame: bytes) -> None:
        for tap in self.taps.values():
            tap.push(frame)
        for out in self.outputs.values():
            out.push(frame)

    def _synthetic_frame(self) -> bytes:
        """Gentle stereo tone so simulated decks have consistent timing."""
        t = time.time()
        a = array.array("h", bytes(FRAME_BYTES))
        for i in range(config.FRAME_SAMPLES):
            env = 0.5 * (1.0 + math.sin(2 * math.pi * (t % 4) / 4.0))
            v = int(6000 * env * math.sin(2 * math.pi * 440 * (t + i / SR)))
            a[i * 2] = v
            a[i * 2 + 1] = v
        return a.tobytes()

    def _synthetic_vu(self) -> tuple[float, float]:
        t = time.time()
        base = -20.0 + 7.0 * math.sin(2 * math.pi * (t % 3) / 3.0)
        return base, base - 0.6

    def shutdown(self) -> None:
        self._running = False
        try:
            self._thread.join(timeout=1.0)
        except Exception:
            pass
        for key in ("A", "B"):
            self._unload_deck(key)
        for pad in list(self.carts.keys()):
            self._unload_cart(pad)
        for out in list(self.outputs.values()):
            out.close()
        self.outputs.clear()


def os_path_exists(path: str) -> bool:
    from pathlib import Path
    try:
        return Path(path).exists()
    except OSError:
        return False
