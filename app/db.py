"""SQLite persistence layer (thread-safe, WAL mode).

Schema mirrors every in-memory structure in demo_argon4.html:
libraries / file_type_tags / tracks / playlist_items / cart_pads /
encoders / settings / event_log.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from typing import Any, Iterable, Optional

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS libraries (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE,
    slug       TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS file_type_tags (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL UNIQUE,
    identifier      TEXT NOT NULL,
    bg_color        TEXT NOT NULL DEFAULT '#1e293b',
    text_color      TEXT NOT NULL DEFAULT '#e2e8f0',
    text_style      TEXT NOT NULL DEFAULT 'normal',
    icon            TEXT NOT NULL DEFAULT 'music',
    amp_db          REAL NOT NULL DEFAULT 0,
    btitle_mode     TEXT NOT NULL DEFAULT 'track',   -- none | track | custom
    custom_title    TEXT NOT NULL DEFAULT '',
    mix_profile     TEXT,     -- JSON {fade_in_sec,fade_out_sec,mix_point_sec,trigger_mix_at_db,start_fade_out_on_mix,override_prev_mix_point}
    silence_profile TEXT      -- JSON {enabled,tolerance_sec,threshold_db}
);

CREATE TABLE IF NOT EXISTS tracks (
    uid             TEXT PRIMARY KEY,               -- trk_101 ...
    library_id      INTEGER NOT NULL REFERENCES libraries(id) ON DELETE CASCADE,
    file_path       TEXT NOT NULL,
    artist          TEXT NOT NULL DEFAULT '',
    title           TEXT NOT NULL DEFAULT '',
    album           TEXT NOT NULL DEFAULT '',
    year            TEXT NOT NULL DEFAULT '',
    duration_sec    REAL NOT NULL DEFAULT 0,
    file_type_id    INTEGER REFERENCES file_type_tags(id) ON DELETE SET NULL,
    comment         TEXT NOT NULL DEFAULT '',
    enabled         INTEGER NOT NULL DEFAULT 1,
    cue_intro_ratio REAL NOT NULL DEFAULT 0.08,
    cue_hook_ratio  REAL NOT NULL DEFAULT 0.38,
    cue_outro_ratio REAL NOT NULL DEFAULT 0.86,
    waveform_peaks  TEXT,                           -- JSON array ~220 floats 0..1
    -- Crossfade & mix configuration (NULL = inherit from the track type profile)
    fade_in_sec          REAL,   -- incoming track fade-in duration when a mix triggers
    fade_out_sec         REAL,   -- outgoing track fade-out duration during a mix
    mix_point_sec        REAL,   -- seconds from the END of the track where the next track triggers
    trigger_mix_at_db    REAL,   -- dBFS level gate for triggering the mix (NULL = disabled)
    start_fade_out_on_mix INTEGER, -- 1 = outgoing fades immediately at mix, 0 = keeps playing till end
    override_prev_mix_point INTEGER, -- incoming track: 1 = own mix_point beats the previous track's
    -- Batch audio import silence detection (original files stay untouched)
    silence_points    TEXT,     -- JSON [{start,end}] detected silent sections
    analysis_status   TEXT NOT NULL DEFAULT 'pending',  -- pending|done|failed|unavailable
    created_at        TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS playlist_items (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    tab_id    INTEGER NOT NULL DEFAULT 1,
    position  INTEGER NOT NULL,
    track_uid TEXT NOT NULL REFERENCES tracks(uid) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS cart_pads (
    pad_key      TEXT PRIMARY KEY,                  -- '1'..'0' then 'A'..'O'
    track_uid    TEXT REFERENCES tracks(uid) ON DELETE SET NULL,
    title        TEXT NOT NULL DEFAULT '',
    color        TEXT NOT NULL DEFAULT '#2563eb',
    duration_sec REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS encoders (
    idx              INTEGER PRIMARY KEY,
    name             TEXT NOT NULL DEFAULT '',
    enabled          INTEGER NOT NULL DEFAULT 0,
    host             TEXT NOT NULL DEFAULT '',
    port             INTEGER NOT NULL DEFAULT 8000,
    mount            TEXT NOT NULL DEFAULT '/stream',
    tls              INTEGER NOT NULL DEFAULT 0,
    password         TEXT NOT NULL DEFAULT '',
    is_public        INTEGER NOT NULL DEFAULT 0,
    reconnect_sec    INTEGER NOT NULL DEFAULT 5,
    sample_rate      TEXT NOT NULL DEFAULT '44.1',
    codec            TEXT NOT NULL DEFAULT 'MP3',
    bitrate_kbps     INTEGER NOT NULL DEFAULT 128,
    channels         TEXT NOT NULL DEFAULT 'Stereo',
    disable_metadata INTEGER NOT NULL DEFAULT 0,
    server_type      TEXT NOT NULL DEFAULT 'icecast',  -- icecast (PUT/SOURCE, RSAS) | shoutcast (v1 DSP, port+1)
    status           TEXT NOT NULL DEFAULT 'disabled'
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Release 1.0.0: access control ------------------------------------------------
-- The first account is created through the onboarding flow (System role by
-- default when the users table is empty). Accounts provisioned from the CLI
-- (run.py create user ...) carry no password: the person sets it on the login
-- page ("Set a password") using their one-time enrollment code.
CREATE TABLE IF NOT EXISTS users (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    username         TEXT NOT NULL UNIQUE COLLATE NOCASE,
    email            TEXT NOT NULL DEFAULT '',
    password_hash    TEXT,                     -- NULL until first password set
    role             TEXT NOT NULL DEFAULT 'no_access',
    must_set_password INTEGER NOT NULL DEFAULT 0,
    enroll_code_hash TEXT,                     -- scrypt hash of the one-time code
    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
    last_login       TEXT
);

CREATE TABLE IF NOT EXISTS sessions (
    token      TEXT PRIMARY KEY,               -- urlsafe random, stored plain
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_seen  TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event_log (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT NOT NULL,
    level   TEXT NOT NULL DEFAULT 'info',
    message TEXT NOT NULL
);
"""

# Default settings store. `demo_argon4.html` panel values are used as defaults
# so the UI looks identical before the operator saves anything.
DEFAULT_SETTINGS: dict[str, dict[str, Any]] = {
    "general": {
        "studioIdentifier": "Primary",
        "operatorRole": "Station Manager",
        "timezone": "Asia/Manila (UTC+08:00)",
        "confirmStopOnAir": True,
        "autoArchiveLogDaily": True,
    },
    "playback": {
        "fading": {
            "fadeOutOnStopSec": 1.0,
            "fadeOutOnNextSec": 1.5,
            "fadeOutOnPauseSec": 0.2,
            "crossfadeCurveShape": "Linear",  # Linear | Parabola Down | Parabola Up
        },
        # Global silence-detection defaults (per track type can override via
        # file_type_tags.silence_profile)
        "silence": {
            "enabled": True,
            "toleranceSec": 2.0,     # min sustained silence before advancing
            "thresholdDb": -40.0,    # level below which audio counts as silent
        },
        "silentOutputWhenIdle": True,   # produce digital silence instead of stopping the bus
        "autoAdvance": True,            # roll to next enabled playlist item on track end
        "browserMonitor": True,
    },
    "cartwall": {
        "cartFadeInSec": 0.1,
        "cartFadeOutSec": 0.5,
        "enableDucking": True,
        "duckPercent": 50,              # playlist volume while a cart plays
    },
    "mic": {
        "gainDb": 0.0,
        "duckPercent": 100,             # 100 = playlist keeps full volume while talking
    },
    "broadcast": {
        "masterEnabled": True,
        "stationInfo": {
            "name": "GSCA Kent Media 99.1 FM",
            "genre": "",
            "description": "24/7 Commercial & Community Playout Broadcast",
            "url": "",
        },
        "telemetry": {
            "encoding": "Auto",
            "titleFormat": "%artist - %title",
            "getStats": True,
            "flashOnAir": True,
            "reconnectOnDisconnect": True,
            "updateEverySec": 10,
            "updateMode": "And on track start",  # And on track start | On track start only | Fixed interval only
            "substituteTitleEnabled": False,
            "substituteTitle": "",
            "dontSendMetadata": False,
        },
    },
    "auth": {
        "required": False,              # blueprint checklist item 6: deferred, flip to enable
        "token": "",
    },
    # Release 1.0.0 duress switch: when enabled, every non-System session is
    # invalidated and the API answers 503 "Under Duress mode".  Only a System
    # user can turn it back off (API or `python run.py duress off`).
    "duress": {
        "enabled": False,
        "since": None,
        "by": None,
    },
}

CART_PAD_KEYS = ["1", "2", "3", "4", "5", "6", "7", "8", "9", "0",
                 "A", "B", "C", "D", "E", "F", "G", "H", "I", "J",
                 "K", "L", "M", "N", "O"]


class Database:
    """One shared connection guarded by an RLock (engine thread + FastAPI workers)."""

    def __init__(self, path: Optional[config.DB_PATH.__class__] = None) -> None:
        config.ensure_dirs()
        self.path = str(path or config.DB_PATH)
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.commit()
            self._seed_defaults()

    def _migrate(self) -> None:
        """Lightweight column migration for databases created before
        Release 1.0.0 (crossfade/mix + silence analysis fields) and for the
        butt-compatible encoder update (server_type)."""
        migrations = {
            "tracks": [
                "fade_in_sec REAL", "fade_out_sec REAL", "mix_point_sec REAL",
                "trigger_mix_at_db REAL", "start_fade_out_on_mix INTEGER",
                "override_prev_mix_point INTEGER", "silence_points TEXT",
                "analysis_status TEXT NOT NULL DEFAULT 'pending'",
            ],
            "file_type_tags": ["mix_profile TEXT", "silence_profile TEXT"],
            "encoders": ["server_type TEXT NOT NULL DEFAULT 'icecast'"],
        }
        for table, cols in migrations.items():
            existing = {r[1] for r in self._conn.execute(f"PRAGMA table_info({table})")}
            for col in cols:
                name = col.split()[0]
                if name not in existing:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {col}")

    # -- low level ----------------------------------------------------------
    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            self._conn.commit()
            return cur

    def query_all(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchall()

    def query_one(self, sql: str, params: Iterable[Any] = ()) -> Optional[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchone()

    def _seed_defaults(self) -> None:
        # settings defaults (auth merged from env so the hook can be pre-armed)
        for key, value in DEFAULT_SETTINGS.items():
            row = self.query_one("SELECT value FROM settings WHERE key=?", (key,))
            if row is None:
                payload = dict(value)
                if key == "auth":
                    payload["required"] = payload.get("required") or config.AUTH_REQUIRED_ENV
                    payload["token"] = payload.get("token") or config.AUTH_TOKEN_ENV
                self.execute("INSERT INTO settings(key,value) VALUES(?,?)", (key, json.dumps(payload)))
        # 25 cart pads exist from the start (empty pads, matching the UI grid)
        for pad in CART_PAD_KEYS:
            self.execute("INSERT OR IGNORE INTO cart_pads(pad_key) VALUES(?)", (pad,))

    # -- settings -----------------------------------------------------------
    def get_settings(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for row in self.query_all("SELECT key, value FROM settings"):
            out[row["key"]] = json.loads(row["value"])
        return out

    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self.query_one("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(row["value"]) if row else default

    def put_setting(self, key: str, value: Any) -> None:
        self.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
        )

    # -- event log ----------------------------------------------------------
    def log_event(self, message: str, level: str = "info") -> None:
        from datetime import datetime
        ts = datetime.now().strftime("%H:%M:%S")
        self.execute("INSERT INTO event_log(ts,level,message) VALUES(?,?,?)", (ts, level, message))
        self.execute("DELETE FROM event_log WHERE id NOT IN (SELECT id FROM event_log ORDER BY id DESC LIMIT 500)")

    def recent_events(self, limit: int = 50) -> list[sqlite3.Row]:
        return self.query_all("SELECT * FROM event_log ORDER BY id DESC LIMIT ?", (limit,))

    # -- helpers ------------------------------------------------------------
    def next_track_uid(self) -> str:
        """trk_101 style uids, monotonic across the lifetime of the DB."""
        row = self.query_one(
            "SELECT uid FROM tracks WHERE uid GLOB 'trk_[0-9]*' "
            "ORDER BY CAST(substr(uid, 5) AS INTEGER) DESC LIMIT 1"
        )
        if row is None:
            return "trk_101"
        return f"trk_{int(row['uid'][4:]) + 1}"

    def next_encoder_idx(self) -> int:
        row = self.query_one("SELECT MAX(idx) AS m FROM encoders")
        return (row["m"] or 0) + 1

    def close(self) -> None:
        with self._lock:
            self._conn.commit()
            self._conn.close()


# Module-level singleton used by api/main/engine modules.
db = Database()
