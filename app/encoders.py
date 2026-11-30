"""Encoder Streaming Service (instruction.txt section 7) — butt-compatible.

The source-client protocol mirrors `butt` (broadcast using this tool), the
battle-tested reference client for Icecast / Shoutcast / RSAS servers:

    MasterEngine PCM 48k s16le  ->  FFmpeg encode  ->  raw source stream

* Icecast / RSAS rows (`server_type='icecast'`): try `PUT <mount> HTTP/1.1`
  first (Icecast >= 2.4.0, RSAS), then fall back to `SOURCE <mount> HTTP/1.0`
  exactly like butt's ic_connect() — this is what keeps Icecast 2.3.x,
  Airtime/LibreTime and other PUT-less servers working;
* Shoutcast v1 rows (`server_type='shoutcast'`): butt's sc_connect()
  handshake — source socket on port+1, `<password>\\r\\n`, icy-* headers,
  expect `OK`, metadata via /admin.cgi?mode=updinfo;
* codec map: MP3 / AAC / AAC+ (libfdk_aac with graceful fallback) /
  OGG (libvorbis) / OPUS (libopus) / FLAC; OPUS always (re)encodes at
  48 kHz like butt, because libopus only accepts 8/12/16/24/48 kHz and the
  UI default 44.1 kHz would abort the encoder;
* the stream body is sent raw (butt never chunks, and some Icecast 2.4.x
  builds and proxies mishandle chunked source bodies);
* the handshake response is read BEFORE any audio is sent (butt/liquidsoap
  behaviour) so rejects surface as status errors, not dead sockets;
* TLS via Python's ssl module (FFmpeg's icecast:// only speaks plain HTTP);
* auto-reconnect with the per-row `reconnect_sec` interval;
* metadata pushing honouring the per-type btitle rules, the substitute title
  and "don't send metadata" (Icecast: /admin/metadata, Shoutcast: /admin.cgi);
* statistics polling every 5 s for the ON AIR pill (Icecast/RSAS:
  /status-json.xsl, Shoutcast v1: /7.html).
"""
from __future__ import annotations

import base64
import json
import os
import re
import socket as _socket
import ssl as _ssl
import struct
import subprocess
import threading
import time
import urllib.parse
from typing import Any, Optional

import httpx

from . import config
from .db import Database
from .engine import MasterAudioEngine

STATS_INTERVAL = 5.0

# Source-connection timeouts.  Without these a silently-dead network path
# leaves the old connection parked on the Icecast mount forever and every
# reconnect is answered with HTTP 409 "Mountpoint in use" (xiph icecast-server
# issue #2403 is exactly this failure mode).
SOURCE_CONNECT_TIMEOUT = 10.0     # TCP connect + source handshake response
SOURCE_STALL_TIMEOUT = 15.0       # any send/recv that stalls longer = dead link
SOURCE_SNDBUF = 262144            # cap kernel buffering (stalls must surface fast)
KEEPALIVE_IDLE = 10               # secs idle before the first keepalive probe
KEEPALIVE_INTVL = 5               # secs between probes
KEEPALIVE_CNT = 3                 # failed probes before the link is declared dead

VALID_CODECS = {"MP3", "AAC", "AAC+", "OGG", "OPUS", "FLAC"}

# Server types (butt's cfg.h: SHOUTCAST=0, ICECAST=1). 'icecast' covers
# Icecast 1.x/2.x, RSAS and every other HTTP source server (PUT with SOURCE
# fallback); 'shoutcast' is the Shoutcast v1 DSP protocol on port+1.
SERVER_TYPES = ("icecast", "shoutcast")
USER_AGENT = "BroadcastAutomation/1.0"             # stream source connections
USER_AGENT_SHOUTCAST_ADMIN = "ShoutcastDSP (Mozilla Compatible)"  # /admin.cgi
OPUS_RATE = 48000               # butt streams Opus at 48 kHz unconditionally


class CodecSupport:
    """Probe the host FFmpeg once so AAC+ can fall back cleanly."""

    def __init__(self) -> None:
        self.encoders: set[str] = set()
        if config.has_ffmpeg():
            try:
                raw = subprocess.run(
                    [config.FFMPEG_BIN, "-hide_banner", "-encoders"],
                    capture_output=True, timeout=20,
                ).stdout.decode("utf-8", "replace")
                for line in raw.splitlines():
                    m = re.match(r"\s*[AV]\.\S+\s+(\S+)", line)
                    if m:
                        self.encoders.add(m.group(1))
            except Exception:
                pass

    def has(self, name: str) -> bool:
        return name in self.encoders


def parse_server_field(server: str) -> tuple[str, int, str]:
    """'host', 'host:port', 'host:port/mount', 'host/mount' -> (host, port, mount)."""
    s = (server or "").strip()
    if not s:
        return "", 8000, "/stream"
    if "://" in s:
        s = re.sub(r"^[a-z]+://", "", s, flags=re.I)
    mount = "/stream"
    if "/" in s:
        s, _, mount = s.partition("/")
        mount = "/" + mount
    port = 8000
    if ":" in s:
        host, _, port_s = s.partition(":")
        try:
            port = int(port_s)
        except ValueError:
            port = 8000
    else:
        host = s
    return host, port, mount


def server_type_of(row: dict) -> str:
    """Normalized server type of an encoder row ('icecast' | 'shoutcast')."""
    t = (row.get("server_type") or "icecast").lower()
    return t if t in SERVER_TYPES else "icecast"


def sample_rate_hz(sample_rate: str) -> int:
    """'44.1' -> 44100, '11025' -> 11025 (instruction.txt section 7.1)."""
    try:
        val = float(sample_rate)
    except (TypeError, ValueError):
        return 44100
    if val < 1000:
        return int(round(val * 1000))
    return int(val)


def _enable_keepalive(sock: _socket.socket) -> None:
    """TCP keepalive so both ends notice a dead path in ~25 s instead of never.

    Icecast holds the mount for its source until the connection dies.  A
    silently-dead link (Wi-Fi drop, NAT timeout, ISP blip) produces no FIN,
    so without probes the server-side zombie keeps returning 409 to every
    reconnect attempt."""
    try:
        sock.setsockopt(_socket.SOL_SOCKET, _socket.SO_KEEPALIVE, 1)
        if hasattr(_socket, "TCP_KEEPIDLE"):
            sock.setsockopt(_socket.IPPROTO_TCP, _socket.TCP_KEEPIDLE, KEEPALIVE_IDLE)
        if hasattr(_socket, "TCP_KEEPINTVL"):
            sock.setsockopt(_socket.IPPROTO_TCP, _socket.TCP_KEEPINTVL, KEEPALIVE_INTVL)
        if hasattr(_socket, "TCP_KEEPCNT"):
            sock.setsockopt(_socket.IPPROTO_TCP, _socket.TCP_KEEPCNT, KEEPALIVE_CNT)
    except OSError:
        pass


def _abort_socket(sock: Optional[_socket.socket]) -> None:
    """Tear the source connection down with a hard RST.

    Icecast releases the mount the moment it sees the reset.  A graceful
    close with a stalled peer can leave the server-side connection lingering
    for minutes, during which every reconnect gets 409."""
    if sock is None:
        return
    try:
        sock.setsockopt(_socket.SOL_SOCKET, _socket.SO_LINGER,
                        struct.pack("ii", 1, 0))     # linger on, timeout 0 -> RST
    except OSError:
        pass
    try:
        sock.shutdown(_socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


def build_encoder_args(enc: dict, support: CodecSupport) -> dict:
    """Return ffmpeg args + content type for one encoder row.

    OPUS is pinned to 48 kHz exactly like butt does
    (icecast.cpp: `strcmp(cfg.audio.codec, "opus") == 0 ? 48000 :
    cfg.audio.samplerate`): libopus supports only 8/12/16/24/48 kHz, so the
    UI-default 44.1 kHz would make FFmpeg abort with "Specified sample rate
    44100 is not supported by the libopus encoder" and kill the stream.
    """
    hz = sample_rate_hz(enc.get("sample_rate", "44.1"))
    channels = "1" if (enc.get("channels") == "Mono") else "2"
    codec = enc.get("codec", "MP3").upper()
    bitrate = int(enc.get("bitrate_kbps") or 128)

    if codec == "MP3":
        flags = ["-c:a", "libmp3lame", "-b:a", f"{bitrate}k", "-f", "mp3"]
        ctype = "audio/mpeg"
    elif codec == "AAC":
        flags = ["-c:a", "aac", "-b:a", f"{bitrate}k", "-f", "adts"]
        ctype = "audio/aac"
    elif codec == "AAC+":
        if support.has("libfdk_aac"):
            flags = ["-c:a", "libfdk_aac", "-profile:a", "aac_he", "-b:a", f"{bitrate}k", "-f", "adts"]
            ctype = "audio/aacp"
        else:  # graceful fallback: plain AAC when the build lacks libfdk
            flags = ["-c:a", "aac", "-b:a", f"{bitrate}k", "-f", "adts"]
            ctype = "audio/aac"
    elif codec == "OGG":
        flags = ["-c:a", "libvorbis", "-b:a", f"{bitrate}k", "-f", "ogg"]
        ctype = "application/ogg"     # Icecast's traditional vorbis type
    elif codec == "OPUS":
        hz = OPUS_RATE                # butt: Opus always (re)encodes at 48 kHz
        flags = ["-c:a", "libopus", "-b:a", f"{bitrate}k", "-f", "ogg"]
        ctype = "audio/ogg"           # Icecast 2.4 convention for Opus
    elif codec == "FLAC":
        flags = ["-c:a", "flac", "-f", "ogg"]
        ctype = "audio/ogg"
    else:
        flags = ["-c:a", "libmp3lame", "-b:a", f"{bitrate}k", "-f", "mp3"]
        ctype = "audio/mpeg"

    return {"hz": hz, "channels": channels, "flags": flags, "content_type": ctype,
            "codec": codec, "bitrate": bitrate}


def resolve_broadcast_title(track: Optional[dict], settings: dict,
                            tag_by_id: dict[int, dict]) -> Optional[str]:
    """Metadata resolution chain from instruction.txt section 7.3."""
    tel = (settings.get("broadcast", {}) or {}).get("telemetry", {}) or {}
    if tel.get("dontSendMetadata"):
        return None
    if tel.get("substituteTitleEnabled") and (tel.get("substituteTitle") or "").strip():
        return tel["substituteTitle"].strip()
    if not track:
        return None
    tag = tag_by_id.get(track.get("file_type_id"))
    mode = (tag or {}).get("btitle_mode", "track")
    if mode == "none":
        return None
    if mode == "custom" and (tag or {}).get("custom_title", "").strip():
        return tag["custom_title"].strip()
    template = tel.get("titleFormat", "%artist - %title") or "%artist - %title"
    title = template.replace("%artist", track.get("artist", "")).replace("%title", track.get("title", ""))
    return title.strip(" -") or None


class EncoderWorker(threading.Thread):
    def __init__(self, manager: "EncoderManager", enc: dict) -> None:
        super().__init__(name=f"encoder-{enc['idx']}", daemon=True)
        self.manager = manager
        self.enc = enc
        self.stop_event = threading.Event()
        self.status = "connecting"
        self.last_error = ""
        self.listeners: Optional[int] = None
        self.current_title = ""
        self._meta_lock = threading.Lock()
        self._gen = 0            # cycle generation: stale async callbacks are ignored
        self._active_gen: Optional[int] = None   # generation of the live cycle
        self._sock: Optional[_socket.socket] = None   # live socket of the active cycle

    # -- lifecycle ----------------------------------------------------------
    def update_row(self, enc: dict) -> None:
        self.enc = enc

    def stop_worker(self) -> None:
        self.stop_event.set()

    def abort_cycle_socket(self) -> None:
        """Hard-abort the live connection: used by disconnect()/disable so a
        pump blocked inside sendall() (stalled network) still tears down
        immediately instead of waiting out the stall timeout."""
        sock = self._sock
        if sock is not None:
            _abort_socket(sock)

    def push_metadata(self, title: str, force: bool = True) -> None:
        if not title:
            return
        if not force and (self.enc.get("disable_metadata") or not self.enc.get("enabled")):
            return
        with self._meta_lock:
            self.current_title = title

    # -- internals ----------------------------------------------------------
    def _set_status(self, status: str, error: str = "") -> None:
        self.status = status
        self.last_error = error
        try:
            self.manager.db.execute("UPDATE encoders SET status=? WHERE idx=?", (status, self.enc["idx"]))
        except Exception:
            pass
        self.manager.notify_status()

    def _ffmpeg_cmd(self, args: dict) -> list[str]:
        return [
            config.FFMPEG_BIN, "-loglevel", "error",
            "-f", "s16le", "-ar", str(config.SAMPLE_RATE), "-ac", "2",
            "-i", "pipe:0",
            "-ar", str(args["hz"]), "-ac", args["channels"],
            *args["flags"],
            "pipe:1",
        ]

    def run(self) -> None:
        while not self.stop_event.is_set():
            row = self.manager.get_row(self.enc["idx"])
            if row is None or not row.get("enabled") or not self.manager.master_enabled():
                self._set_status("standby" if (row and row.get("enabled")) else "disabled")
            else:
                try:
                    self._cycle(row)
                except Exception as exc:
                    self._set_status("error", str(exc))
                # Release 1.0.0: a cycle that ended because the encoder was
                # disabled mid-stream (or the master switch went off) must not
                # linger in the stale "enabled" status for the whole
                # reconnect_sec backoff — re-evaluate now and skip the sleep.
                row = self.manager.get_row(self.enc["idx"])
                if row is None or not row.get("enabled") or not self.manager.master_enabled():
                    self._set_status("standby" if (row and row.get("enabled")) else "disabled")
                    continue
            # sleep reconnect_sec (interruptible)
            wait = max(1, int(row.get("reconnect_sec", 5) if row else 5))
            self.stop_event.wait(wait)

    def _cycle(self, enc: dict) -> None:
        if not config.has_ffmpeg():
            self._set_status("error", "FFmpeg binary not available on host")
            return
        self._gen += 1
        gen = self._gen
        self._active_gen = gen
        args = build_encoder_args(enc, self.manager.support)
        ff = subprocess.Popen(
            self._ffmpeg_cmd(args),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self._set_status("connecting")

        sink_name = f"enc{enc['idx']}"
        output = self.manager.engine.add_output(
            sink_name, sink=ff.stdin.write,
            on_error=lambda name, exc: self._mark_pipe_error(exc, gen),
        )

        sock = None
        try:
            if server_type_of(enc) == "shoutcast":
                sock = self._connect_shoutcast(enc, args)
            else:
                sock = self._connect_icecast(enc, args)
            self._sock = sock                # exposed for abort_cycle_socket()
            self._set_status("enabled")   # source accepted, streaming live
            self._pump_encoded(sock, ff)
        except Exception as exc:
            if self.stop_event.is_set() or not self.enc.get("enabled") \
                    or not self.manager.master_enabled_cached():
                # intentional teardown (disable / master off / shutdown) —
                # the abort exception is expected, never surface it as an error
                self._set_status("disabled" if not self.enc.get("enabled") else "standby")
            else:
                self._set_status("error", str(exc))
        finally:
            # deactivate this cycle BEFORE tearing FFmpeg down: the stuck
            # stdin-writer callback must not overwrite the final status
            self._active_gen = None
            self._sock = None
            self.manager.engine.remove_output(sink_name)
            try:
                ff.terminate()
                ff.wait(timeout=2)
            except Exception:
                try:
                    ff.kill()
                except Exception:
                    pass
            if sock is not None:
                # hard RST: the server must free the mount NOW, not after a
                # TCP timeout, otherwise the next reconnects keep getting 409
                _abort_socket(sock)

    # -- source-client protocol (ported from butt icecast.cpp/shoutcast.cpp) -
    def _dial(self, host: str, port: int, tls: bool) -> _socket.socket:
        """TCP(+TLS) connect with butt's robustness requirements: bounded
        connect timeout, capped kernel send buffer, TCP keepalive and a
        lifetime stall timeout so a silently-dead network path can never
        wedge the worker (see ENCODER_409_FIX.md)."""
        raw = _socket.create_connection((host, port), timeout=SOURCE_CONNECT_TIMEOUT)
        try:
            # cap the kernel send buffer: the OS default (up to 4 MB) hides a
            # dead path for minutes of "ON AIR" streaming into the void, and
            # the zombie keeps the server mount reserved (-> 409 on every
            # reconnect).  256 KB surfaces a stall within seconds.
            try:
                raw.setsockopt(_socket.SOL_SOCKET, _socket.SO_SNDBUF, SOURCE_SNDBUF)
            except OSError:
                pass
            _enable_keepalive(raw)
            raw.settimeout(SOURCE_CONNECT_TIMEOUT)   # handshake phase
            if tls:
                if os.environ.get("BROADCAST_TLS_VERIFY", "0") in ("", "0", "false", "False"):
                    ctx = _ssl._create_unverified_context()
                else:
                    ctx = _ssl.create_default_context()
                raw = ctx.wrap_socket(raw, server_hostname=host)
            return raw
        except Exception:
            _abort_socket(raw)
            raise

    @staticmethod
    def _host_header(host: str, port: int) -> str:
        # butt (boyska's patch): omit the port for the http default so the
        # request survives proxies/load balancers that rewrite ports
        return f"Host: {host}" if port == 80 else f"Host: {host}:{port}"

    def _icecast_headers(self, enc: dict, args: dict, station: dict) -> list[str]:
        """Header block shared by the PUT and SOURCE methods (butt's exact
        set, in butt's order).  No Transfer-Encoding: butt streams the body
        raw and some Icecast 2.4.x builds/proxies mishandle chunked source
        bodies; Icecast treats the source body as an endless stream."""
        auth = base64.b64encode(
            f"source:{enc.get('password', '')}".encode()).decode()
        headers = [
            f"Authorization: Basic {auth}",
            self._host_header(enc["host"], int(enc["port"])),
            f"User-Agent: {USER_AGENT}",
            f"Content-Type: {args['content_type']}",
            # butt always announces the station, defaulting to "no name"
            f"ice-name: {(station.get('name') or '').strip() or 'no name'}",
            f"ice-public: {'1' if enc.get('is_public') else '0'}",
        ]
        # butt's send_icy_header() skips empty values
        for key, field in (("ice-url", "url"), ("ice-genre", "genre"),
                           ("ice-description", "description")):
            val = (station.get(field) or "").strip()
            if val:
                headers.append(f"{key}: {val}")
        # butt's ice-audio-info format (what Icecast/YP actually parse)
        headers.append(
            "ice-audio-info: "
            f"ice-bitrate={args['bitrate']};"
            f"ice-channels={args['channels']};"
            f"ice-samplerate={args['hz']}")
        return headers

    def _connect_icecast(self, enc: dict, args: dict) -> _socket.socket:
        """butt ic_connect(): try `PUT <mount> HTTP/1.1` first (Icecast
        >= 2.4.0 and RSAS understand it), then fall back to
        `SOURCE <mount> HTTP/1.0` for Icecast 2.3.x, Airtime/LibreTime and
        other PUT-less servers.  The handshake response is read BEFORE any
        audio is streamed so rejects surface as status errors immediately.

        Error mapping follows butt: 401 -> credentials, 403/409 -> mount
        busy, 404/400/405/501 on PUT -> retry with SOURCE, everything else
        -> report the server's answer."""
        host, port = enc["host"], int(enc["port"])
        mount = enc.get("mount") or "/stream"
        if not mount.startswith("/"):
            mount = "/" + mount
        station = ((self.manager.settings().get("broadcast", {}) or {})
                   .get("stationInfo", {}) or {})
        headers = self._icecast_headers(enc, args, station)
        sock = None
        for attempt, method in enumerate(("PUT", "SOURCE")):
            sock = self._dial(host, port, bool(enc.get("tls")))
            version = "HTTP/1.1" if method == "PUT" else "HTTP/1.0"
            request = f"{method} {mount} {version}\r\n" + \
                "\r\n".join(headers) + "\r\n\r\n"
            try:
                sock.sendall(request.encode())
                code, reason = self._read_response_head(sock)
            except Exception:
                # no handshake answer to the PUT -> older server? try SOURCE
                _abort_socket(sock)
                sock = None
                if attempt == 0:
                    continue
                raise RuntimeError("Server closed during source handshake") from None
            if code in (200, 201):
                sock.settimeout(SOURCE_STALL_TIMEOUT)   # streaming phase
                return sock
            _abort_socket(sock)
            sock = None
            detail = f"{code} {reason}".strip()
            if code == 401:
                raise RuntimeError(
                    f"Icecast rejected source ({detail}) — invalid source user/password")
            if code in (403, 409):
                raise RuntimeError(
                    f"Icecast rejected source ({detail}) — mount already in use")
            if attempt == 0 and code in (404, 400, 405, 501):
                continue          # PUT not understood -> butt's SOURCE fallback
            raise RuntimeError(f"Icecast rejected source ({detail})")
        raise RuntimeError("Icecast rejected source (no handshake response)")

    def _connect_shoutcast(self, enc: dict, args: dict) -> _socket.socket:
        """butt sc_connect(): Shoutcast v1 DSP handshake.  Source clients
        connect on port+1 (the configured port is the admin port), send a
        bare `<password>\\r\\n` line, announce with icy-* headers and must
        receive `OK` before streaming.  The mount is ignored (v1 servers
        carry a single stream)."""
        host, port = enc["host"], int(enc["port"])
        station = ((self.manager.settings().get("broadcast", {}) or {})
                   .get("stationInfo", {}) or {})
        # butt's shoutcast.cpp content-type map: mp3 -> audio/mpeg,
        # aac -> audio/aac, everything else -> audio/ogg
        ctype = ("audio/mpeg" if args["codec"] == "MP3"
                 else "audio/aac" if args["codec"] in ("AAC", "AAC+")
                 else "audio/ogg")
        sock = self._dial(host, port + 1, bool(enc.get("tls")))
        try:
            lines = [
                enc.get("password", ""),          # bare password line
                self._host_header(host, port),    # butt: Host = admin port
                f"icy-name: {(station.get('name') or '').strip() or 'No Name'}",
                f"icy-pub: {'1' if enc.get('is_public') else '0'}",
            ]
            for key, field in (("icy-genre", "genre"), ("icy-url", "url")):
                val = (station.get(field) or "").strip()
                if val:
                    lines.append(f"{key}: {val}")
            lines.append(f"icy-br: {args['bitrate']}")
            lines.append(f"content-type:{ctype}")
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
            resp = sock.recv(256)
            if not resp:
                raise RuntimeError("Shoutcast server closed during source handshake")
            text = resp.decode("utf-8", "replace").strip()
            if not text.startswith("OK"):
                if "invalid password" in text.lower():
                    raise RuntimeError("Shoutcast rejected source — invalid password")
                raise RuntimeError(f"Shoutcast rejected source ({text[:80]})")
            sock.settimeout(SOURCE_STALL_TIMEOUT)   # streaming phase
            return sock
        except Exception:
            _abort_socket(sock)
            raise

    @staticmethod
    def _read_response_head(sock) -> tuple[int, str]:
        """Read the HTTP response head of the source handshake (butt parses
        the status line the same way).  Bounded by the socket timeout set in
        _dial so a server that accepts but never answers cannot hang us."""
        head = b""
        while b"\r\n\r\n" not in head and len(head) < 65536:
            part = sock.recv(4096)
            if not part:
                raise RuntimeError("Server closed during source handshake")
            head += part
        status_line = head.partition(b"\r\n")[0].decode("utf-8", "replace")
        parts = status_line.split()
        code = 0
        if len(parts) >= 2:
            try:
                code = int(parts[1])
            except ValueError:
                code = 0
        return code, " ".join(parts[2:])

    def _pump_encoded(self, sock, ff: subprocess.Popen) -> None:
        """Read encoded bytes from FFmpeg stdout and send them raw (butt's
        ic_send/sc_send have no framing; the body runs until disconnect).

        Release 1.0.0: the loop re-evaluates the enablement flags every chunk,
        so disabling an encoder (or the master broadcast switch) while it is
        connected stops the stream within one 20 ms frame — the socket is
        aborted and FFmpeg torn down in the _cycle finally-block."""
        last_progress = 0.0
        while not self.stop_event.is_set():
            if not self.enc.get("enabled") or not self.manager.master_enabled_cached():
                break                       # disabled mid-stream -> disconnect now
            chunk = ff.stdout.read1(4096)
            if not chunk:
                break
            sock.sendall(chunk)
            if time.time() - last_progress > 5.0:
                last_progress = time.time()
                self.manager.notify_status()

    def _mark_pipe_error(self, exc: Exception, gen: Optional[int] = None) -> None:
        # a stale EngineOutput from a previous (or already finished) cycle
        # must not overwrite the status of the live one (race while FFmpeg
        # is torn down on reconnect)
        if gen is None or gen != self._active_gen:
            return
        if self.stop_event.is_set():
            return
        self._set_status("error", f"Encoder pipe error: {exc}")


class EncoderManager:
    def __init__(self, db: Database, engine: MasterAudioEngine) -> None:
        self.db = db
        self.engine = engine
        self.support = CodecSupport()
        self.workers: dict[int, EncoderWorker] = {}
        self.stats: dict[int, dict] = {}
        self.overall = {"onAir": False, "listeners": 0, "peakListeners": 0, "stream": ""}
        self._listeners_seen = False
        self._cb_status: Optional[callable] = None  # type: ignore[assignment]
        self._stop = threading.Event()
        # serialize reload/restart/stop: two overlapping lifecycle calls must
        # never spawn two workers for one row (they would fight over the same
        # Icecast mount and the loser reports 409 forever)
        self._lifecycle_lock = threading.RLock()
        engine.set_metadata_listener(self._on_track_started)
        self.reload()
        threading.Thread(target=self._stats_loop, name="encoder-stats", daemon=True).start()

    # -- helpers ------------------------------------------------------------
    def settings(self) -> dict:
        return self.db.get_settings()

    def master_enabled(self) -> bool:
        return bool((self.settings().get("broadcast", {}) or {}).get("masterEnabled", True))

    def master_enabled_cached(self) -> bool:
        """1 s cached view of the master switch — the pump loop calls this
        every 20 ms per encoder, a full settings JSON parse there would be
        wasteful.  One second is still "immediately" for a human."""
        now = time.time()
        if now - getattr(self, "_master_ts", 0.0) > 1.0:
            self._master_ts = now
            self._master_cache = self.master_enabled()
        return getattr(self, "_master_cache", True)

    def get_row(self, idx: int) -> Optional[dict]:
        row = self.db.query_one("SELECT * FROM encoders WHERE idx=?", (idx,))
        return dict(row) if row else None

    def set_status_callback(self, cb) -> None:
        self._cb_status = cb

    def notify_status(self) -> None:
        if self._cb_status:
            try:
                self._cb_status()
            except Exception:
                pass

    # -- worker lifecycle ---------------------------------------------------
    def reload(self) -> None:
        with self._lifecycle_lock:
            rows = {r["idx"]: dict(r) for r in self.db.query_all("SELECT * FROM encoders")}
            for idx in list(self.workers.keys()):
                if idx not in rows:
                    self._stop_worker(idx)
            for idx, row in rows.items():
                w = self.workers.get(idx)
                if w is None:
                    w = EncoderWorker(self, row)
                    self.workers[idx] = w
                    w.start()
                else:
                    w.update_row(row)
                    # Release 1.0.0: a row disabled through the API flips to
                    # "disabled" for the panel right here — the live cycle
                    # still tears the socket/FFmpeg down in the background
                    # (the pump aborts within one frame).
                    if not row.get("enabled") and w.status != "disabled":
                        w.status = "disabled"
                        w.last_error = ""
            if rows:
                self.db.execute(
                    "UPDATE encoders SET status='disabled' WHERE enabled=0 AND status NOT IN ('disabled')"
                )

    def restart(self, idx: int) -> dict:
        with self._lifecycle_lock:
            w = self.workers.get(idx)
            if w is None:
                row = self.get_row(idx)
                if row is None:
                    return {"ok": False, "error": "Encoder not found"}
                w = EncoderWorker(self, row)
                self.workers[idx] = w
                w.start()
            else:
                # bounce the thread for a clean reconnect
                w.stop_worker()
                w.join(timeout=15)
                if w.is_alive():
                    # never run two workers against the same mount: the old
                    # connection still holds it and the new one would only
                    # ever receive 409 "Mountpoint in use"
                    return {"ok": False,
                            "error": "Previous connection is still shutting down; try again in a few seconds"}
                self.workers.pop(idx, None)
                row = self.get_row(idx)
                if row:
                    w = EncoderWorker(self, row)
                    self.workers[idx] = w
                    w.start()
            return {"ok": True, "idx": idx}

    def _stop_worker(self, idx: int) -> None:
        with self._lifecycle_lock:
            w = self.workers.pop(idx, None)
            if w:
                w.stop_worker()
            self.db.execute("UPDATE encoders SET status='disabled' WHERE idx=?", (idx,))

    # -- connect / disconnect (Release 1.0.0 enablement buttons) -------------
    def connect(self, idx: int) -> dict:
        """Enable + start streaming NOW (fresh worker cycle)."""
        with self._lifecycle_lock:
            row = self.get_row(idx)
            if row is None:
                return {"ok": False, "error": "Encoder not found"}
            self.db.execute("UPDATE encoders SET enabled=1 WHERE idx=?", (idx,))
            return self.restart(idx)

    def disconnect(self, idx: int) -> dict:
        """Disable + stop streaming immediately.  The pump loop sees the
        cleared enable flag within one frame; a pump wedged in sendall() is
        broken out by aborting the live socket right here."""
        with self._lifecycle_lock:
            row = self.get_row(idx)
            if row is None:
                return {"ok": False, "error": "Encoder not found"}
            self.db.execute("UPDATE encoders SET enabled=0 WHERE idx=?", (idx,))
            w = self.workers.get(idx)
            if w is not None:
                w.update_row(self.get_row(idx))   # pump re-reads self.enc
                w.abort_cycle_socket()            # break a blocked sendall NOW
                # flip the in-memory status right away so the panel never
                # shows a stale "enabled" while the cycle is still tearing
                # the FFmpeg pipe down; the worker re-checks after teardown
                w.status = "disabled"
                w.last_error = ""
            self.db.execute("UPDATE encoders SET status='disabled' WHERE idx=?", (idx,))
            self.notify_status()
            return {"ok": True, "idx": idx, "status": "disabled"}

    def shutdown(self) -> None:
        self._stop.set()
        with self._lifecycle_lock:
            for idx in list(self.workers.keys()):
                self._stop_worker(idx)

    # -- metadata -----------------------------------------------------------
    def _on_track_started(self, track: dict) -> None:
        settings = self.settings()
        tag_rows = self.db.query_all("SELECT * FROM file_type_tags")
        tag_by_id = {r["id"]: dict(r) for r in tag_rows}
        title = resolve_broadcast_title(track, settings, tag_by_id)
        tel = (settings.get("broadcast", {}) or {}).get("telemetry", {}) or {}
        mode = tel.get("updateMode", "And on track start")
        if title is None or mode == "Fixed interval only":
            return
        for w in self.workers.values():
            w.push_metadata(title, force=True)
        self._push_metadata_all(title)

    def _push_metadata_all(self, title: str) -> None:
        """Song update per server type, mirroring butt:
        * Icecast/RSAS: ic_update_song() -> GET /admin/metadata
          ?mode=updinfo&mount=<mount>&song=<title> with Basic auth;
        * Shoutcast v1: sc_update_song() -> GET /admin.cgi
          ?pass=<password>&mode=updinfo&song=<title> on the admin port.
        Both percent-encode the title (butt replaces space/%20 and &/%26;
        full encoding is a safe superset)."""
        verify = os.environ.get("BROADCAST_TLS_VERIFY", "0") not in ("", "0", "false", "False")
        song = urllib.parse.quote(title, safe="")
        for idx, w in list(self.workers.items()):
            row = self.get_row(idx)
            if not row or not row.get("enabled") or row.get("disable_metadata"):
                continue
            if w.status not in ("enabled", "connecting"):
                continue
            scheme = "https" if row.get("tls") else "http"
            try:
                if server_type_of(row) == "shoutcast":
                    url = (f"{scheme}://{row['host']}:{row['port']}/admin.cgi"
                           f"?pass={urllib.parse.quote(row.get('password', ''), safe='')}"
                           f"&mode=updinfo&song={song}&url=")
                    headers = {"User-Agent": USER_AGENT_SHOUTCAST_ADMIN}
                else:
                    auth = base64.b64encode(
                        f"source:{row.get('password', '')}".encode()).decode()
                    mount = urllib.parse.quote(row.get("mount") or "/stream", safe="/")
                    url = (f"{scheme}://{row['host']}:{row['port']}"
                           f"/admin/metadata?mode=updinfo&mount={mount}&song={song}")
                    headers = {"Authorization": f"Basic {auth}"}
                httpx.get(url, headers=headers, timeout=6.0, verify=verify)
            except Exception:
                pass

    def periodic_metadata_tick(self) -> None:
        """Called by the stats loop; honours updateEverySec / updateMode."""
        settings = self.settings()
        tel = (settings.get("broadcast", {}) or {}).get("telemetry", {}) or {}
        if tel.get("updateMode") == "On track start only" or tel.get("dontSendMetadata"):
            return
        every = int(tel.get("updateEverySec") or 0)
        if every <= 0:
            return
        now = time.time()
        if now - getattr(self, "_last_meta_push", 0.0) < every:
            return
        self._last_meta_push = now
        active = self.engine.snapshot().get("current")
        if not active:
            return
        tag_rows = self.db.query_all("SELECT * FROM file_type_tags")
        tag_by_id = {r["id"]: dict(r) for r in tag_rows}
        title = resolve_broadcast_title(active, settings, tag_by_id)
        if title:
            self._push_metadata_all(title)

    # -- statistics ---------------------------------------------------------
    def _stats_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_stats()
            except Exception:
                pass
            self._stop.wait(STATS_INTERVAL)

    def poll_stats(self) -> None:
        rows = [dict(r) for r in self.db.query_all("SELECT * FROM encoders WHERE enabled=1")]
        tel = ((self.settings().get("broadcast", {}) or {}).get("telemetry", {}) or {})
        get_stats = bool(tel.get("getStats", True))
        listeners_total = 0
        server_cache: dict[tuple, Optional[dict]] = {}
        for row in rows:
            w = self.workers.get(row["idx"])
            if get_stats and w and w.status in ("enabled", "connecting"):
                if server_type_of(row) == "shoutcast":
                    # Shoutcast v1 has no /status-json.xsl; butt-era servers
                    # answer the classic /7.html CSV
                    w.listeners = self._fetch_shoutcast_listeners(row)
                else:
                    key = (row["host"], row["port"], bool(row["tls"]))
                    if key not in server_cache:
                        server_cache[key] = self._fetch_status(row)
                    w.listeners = self._listeners_for_mount(
                        server_cache[key], row.get("mount") or "/stream")
                listeners_total += w.listeners or 0
            elif w:
                w.listeners = None
        # overall state for the ON AIR pill
        streaming = [w for w in self.workers.values() if w.status == "enabled"]
        self.overall["onAir"] = bool(streaming) and self.master_enabled()
        if listeners_total:
            self.overall["listeners"] = listeners_total
            self.overall["peakListeners"] = max(self.overall["peakListeners"], listeners_total)
        elif not self._listeners_seen and listeners_total == 0:
            self.overall["listeners"] = 0
        self._listeners_seen = self._listeners_seen or listeners_total > 0
        enc_by_codec = {w.enc["idx"]: w.enc for w in self.workers.values()}
        active = [e for e in enc_by_codec.values() if self.workers[e["idx"]].status == "enabled"]
        if active:
            e = active[0]
            self.overall["stream"] = f"{e['bitrate_kbps']}kbps {e['codec']}"
        self.periodic_metadata_tick()

    def _fetch_status(self, row: dict) -> Optional[dict]:
        scheme = "https" if row.get("tls") else "http"
        url = f"{scheme}://{row['host']}:{row['port']}/status-json.xsl"
        try:
            verify = os.environ.get("BROADCAST_TLS_VERIFY", "0") not in ("", "0", "false", "False")
            resp = httpx.get(url, timeout=5.0, verify=verify)
            if resp.status_code != 200:
                return None
            return resp.json()
        except Exception:
            return None

    @staticmethod
    def _fetch_shoutcast_listeners(row: dict) -> Optional[int]:
        """Shoutcast v1 listener poll: GET /7.html answers
        `<body>current,status,peak,max,unique,bitrate,songtitle</body>`
        (status 1 = the stream is up)."""
        scheme = "https" if row.get("tls") else "http"
        url = f"{scheme}://{row['host']}:{row['port']}/7.html"
        try:
            verify = os.environ.get("BROADCAST_TLS_VERIFY", "0") not in ("", "0", "false", "False")
            resp = httpx.get(url, headers={"User-Agent": USER_AGENT_SHOUTCAST_ADMIN},
                             timeout=5.0, verify=verify)
            if resp.status_code != 200:
                return None
            text = resp.text
            if "<body>" in text and "</body>" in text:
                text = text.split("<body>", 1)[1].split("</body>", 1)[0]
            fields = [f.strip() for f in text.split(",")]
            if len(fields) < 2:
                return None
            if fields[1] != "1":     # stream offline on the server side
                return 0
            return int(fields[0])
        except (ValueError, IndexError):
            return None
        except Exception:
            return None

    def _listeners_for_mount(self, data: Optional[dict], mount: str) -> Optional[int]:
        if not data:
            return None
        sources = (data.get("icestats") or {}).get("source")
        if not sources:
            return None
        if isinstance(sources, dict):
            sources = [sources]
        total = 0
        found = False
        for src in sources:
            if not isinstance(src, dict):
                continue
            if src.get("mount") == mount:
                found = True
                try:
                    total += int(src.get("listeners") or 0)
                except (TypeError, ValueError):
                    pass
        return total if found else None

    def stats_snapshot(self) -> dict:
        encoders = []
        for idx, w in list(self.workers.items()):
            row = self.get_row(idx)
            encoders.append({
                "idx": idx,
                "status": w.status,
                "error": w.last_error,
                "listeners": w.listeners,
                "codec": row.get("codec") if row else "",
                "bitrate": row.get("bitrate_kbps") if row else 0,
                "host": row.get("host") if row else "",
                "mount": (row.get("mount") if row else "") or "/stream",
            })
        rows_all = [dict(r) for r in self.db.query_all("SELECT idx, status FROM encoders")]
        known = {e["idx"] for e in encoders}
        for r in rows_all:
            if r["idx"] not in known:
                encoders.append({"idx": r["idx"], "status": r["status"], "error": "",
                                 "listeners": None, "codec": "", "bitrate": 0, "host": "", "mount": ""})
        return {
            "onAir": self.overall["onAir"],
            "masterEnabled": self.master_enabled(),
            "listeners": self.overall["listeners"],
            "peakListeners": self.overall["peakListeners"],
            "stream": self.overall["stream"],
            "encoders": sorted(encoders, key=lambda e: e["idx"]),
            "ts": time.time(),
        }
