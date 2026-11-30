#!/usr/bin/env python3
"""fake_icecast.py — a minimal local Icecast2 stand-in for end-to-end testing
of the Encoder Streaming Service without a real streaming server.

Accepts:
  PUT  /<mount>            source connection (Basic auth `source:<password>`)
  GET  /admin/metadata     logs ?song=... metadata updates
  GET  /status-json.xsl    returns a fake icestats document with listeners
  GET  /<mount>            replays the bytes captured from the source

Usage: python tools/fake_icecast.py [--port 9320] [--password hackme]
                                     [--listeners 1428] [--log FILE]
Captured bytes and metadata updates are appended to --log (JSON lines) so the
e2e test can assert that the encoder actually streamed and pushed titles.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ARGS = None
LOCK = threading.Lock()
STREAMS: dict[str, bytearray] = {}
META_LOG: list[dict] = []


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _log(self, entry: dict) -> None:
        entry["ts"] = time.time()
        with LOCK:
            META_LOG.append(entry)
            if ARGS.log:
                try:
                    with open(ARGS.log, "a") as fh:
                        fh.write(json.dumps(entry) + "\n")
                except OSError:
                    pass
        print(f"[fake-icecast] {json.dumps(entry)}", flush=True)

    def _authorized_source(self) -> bool:
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            user, _, pw = base64.b64decode(header[6:]).decode().partition(":")
        except Exception:
            return False
        return user == "source" and pw == ARGS.password

    def do_PUT(self) -> None:
        if not self._authorized_source():
            self.send_error(401, "Source authentication failed")
            return
        mount = self.path
        # Icecast 2.4 answers the source handshake immediately, then keeps
        # reading the stream until the source disconnects.
        self.send_response(200)
        self.send_header("Server", "FakeIcecast/1.0")
        self.end_headers()
        with LOCK:
            STREAMS.setdefault(mount, bytearray())
        self._log({"event": "source_connected", "mount": mount,
                   "content_type": self.headers.get("Content-Type", ""),
                   "ice_name": self.headers.get("Ice-Name", "")})
        buf = STREAMS[mount]
        seen = 0
        try:
            while True:
                chunk = self.rfile.read1(8192)
                if not chunk:
                    break
                buf.extend(chunk)
                seen += len(chunk)
                if seen >= 65536:
                    self._log({"event": "source_progress", "mount": mount, "bytes": seen})
                    seen = 0
        except (ConnectionResetError, BrokenPipeError):
            pass
        self._log({"event": "source_disconnected", "mount": mount, "bytes": len(buf)})
        try:
            self.wfile.flush()
            self.close_connection = True
        except Exception:
            pass

    def do_GET(self) -> None:
        if self.path.startswith("/admin/metadata"):
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            self._log({"event": "metadata", "mount": q.get("mount", [""])[0],
                       "song": q.get("song", [""])[0]})
            body = (b"<?xml version='1.0'?>\n"
                    b"<iceresponse><message>Metadata update successful</message>"
                    b"<return>1</return></iceresponse>")
            self.send_response(200)
            self.send_header("Content-Type", "text/xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path.startswith("/status-json.xsl"):
            with LOCK:
                sources = [
                    {"mount": mount, "listeners": ARGS.listeners,
                     "title": "Fake Icecast Mount", "bitrate": 128}
                    for mount in STREAMS.keys()
                ]
            doc = {"icestats": {"serverStart": "Mon 01 Jan 2026",
                                "source": sources if sources else []}}
            body = json.dumps(doc).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/xslt+xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        # replay captured stream bytes
        with LOCK:
            data = bytes(STREAMS.get(self.path, b""))
        if not data:
            self.send_error(404, "No live source on this mount")
            return
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args) -> None:  # quiet default logging
        return


def main() -> None:
    global ARGS
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9320)
    parser.add_argument("--password", default="hackme")
    parser.add_argument("--listeners", type=int, default=1428)
    parser.add_argument("--log", default="tools/fake_icecast_events.jsonl")
    ARGS = parser.parse_args()
    os.makedirs(os.path.dirname(ARGS.log) or ".", exist_ok=True)
    if os.path.exists(ARGS.log):
        os.remove(ARGS.log)
    server = ThreadingHTTPServer((ARGS.host, ARGS.port), Handler)
    print(f"[fake-icecast] listening on {ARGS.host}:{ARGS.port} "
          f"(password={ARGS.password!r}, listeners={ARGS.listeners})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
