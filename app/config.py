"""Central configuration for the Broadcast Automation backend.

All values can be overridden with environment variables so the same code
runs in the studio, in Docker, or behind a reverse proxy without edits.
"""
import os
import shutil
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# --- Paths -----------------------------------------------------------------
DATA_DIR = Path(os.environ.get("BROADCAST_DATA_DIR", BASE_DIR / "data"))
MEDIA_ROOT = Path(os.environ.get("BROADCAST_MEDIA_ROOT", DATA_DIR / "media"))
DB_PATH = Path(os.environ.get("BROADCAST_DB_PATH", DATA_DIR / "broadcast.sqlite3"))
STATIC_DIR = BASE_DIR / "static"

# --- Server ----------------------------------------------------------------
HOST = os.environ.get("BROADCAST_HOST", "0.0.0.0")
PORT = int(os.environ.get("BROADCAST_PORT", "8000"))

# --- External binaries -----------------------------------------------------
FFMPEG_BIN = os.environ.get("BROADCAST_FFMPEG", "ffmpeg")
FFPROBE_BIN = os.environ.get("BROADCAST_FFPROBE", "ffprobe")

# --- Media ingest security -------------------------------------------------
AUDIO_EXTENSIONS = {
    ".mp3", ".wav", ".flac", ".aac", ".ogg", ".oga", ".m4a", ".opus", ".wma",
}

# --- Master PCM bus constants (matching instruction.txt section 5) ---------
SAMPLE_RATE = 48000
CHANNELS = 2
SAMPLE_WIDTH = 2                     # s16le
FRAME_SAMPLES = 960                  # 20 ms @ 48 kHz
BYTES_PER_FRAME = FRAME_SAMPLES * CHANNELS * SAMPLE_WIDTH  # 3840
FRAME_SEC = FRAME_SAMPLES / SAMPLE_RATE     # 0.02

# --- WebRTC ----------------------------------------------------------------
WEBRTC_STUN_SERVER = os.environ.get("BROADCAST_STUN", "stun:stun.l.google.com:19302")

# --- Auth hook (blueprint checklist item 6, deferred by default) -----------
AUTH_REQUIRED_ENV = os.environ.get("BROADCAST_AUTH_REQUIRED", "").lower() in ("1", "true", "yes")
AUTH_TOKEN_ENV = os.environ.get("BROADCAST_AUTH_TOKEN", "")


def has_ffmpeg() -> bool:
    return shutil.which(FFMPEG_BIN) is not None


def has_ffprobe() -> bool:
    return shutil.which(FFPROBE_BIN) is not None


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    MEDIA_ROOT.mkdir(parents=True, exist_ok=True)
