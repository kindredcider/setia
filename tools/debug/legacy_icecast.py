#!/usr/bin/env python3
"""legacy_icecast.py — an Icecast 2.3.x / Airtime-style source server.

Simulates the servers that do NOT implement the Icecast 2.4 `PUT` method:
every `PUT /mount` is answered with `HTTP/1.1 404 File not found` (exactly
what Airtime answers, and why butt falls back to the `SOURCE` method), while
`SOURCE /mount HTTP/1.0` authenticates (Basic `source:<password>`) and
accepts the stream.

Used by scripts/test_butt_encoder.py to prove the encoder's PUT -> SOURCE
fallback works against old servers.

Usage:
  python tools/debug/legacy_icecast.py [--port 9331] [--password hackme]
                                       [--log FILE]
"""
from __future__ import annotations

import argparse
import base64
import json
import threading
import time
from socketserver import ThreadingTCPServer
from http.server import BaseHTTPRequestHandler

ARGS = None
LOCK = threading.Lock()
BODY_BYTES: dict[str, int] = {}
META_LOG: list[dict] = []


def log(entry: dict) -> None:
    entry["ts"] = round(time.time(), 3)
    with LOCK:
        META_LOG.append(entry)
        if ARGS.log:
            try:
                with open(ARGS.log, "a") as fh:
                    fh.write(json.dumps(entry) + "\n")
            except OSError:
                pass
    print(f"[legacy] {json.dumps(entry)}", flush=True)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def _auth_ok(self) -> bool:
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            user, _, pw = base64.b64decode(header[6:]).decode().partition(":")
        except Exception:
            return False
        return user == "source" and pw == ARGS.password

    def _send_simple(self, code: int, text: str, body: bytes = b"",
                     ctype: str = "text/plain") -> None:
        try:
            self.send_response(code)
            self.send_header("Server", "Icecast 2.3.2 (legacy sim)")
            self.send_header("Content-Type", ctype)
            if body:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)
            self.close_connection = code >= 400 or not body
        except Exception:
            pass

    # ---- source path: PUT is unknown on this server ------------------------
    def do_PUT(self):
        log({"event": "put_rejected_404", "mount": self.path,
             "request": self.requestline})
        self._send_simple(404, "File not found", b"The file you requested could not be found")

    # ---- the method legacy Icecast actually understands ---------------------
    def do_SOURCE(self):
        mount = self.path
        hdrs = {k: v for k, v in self.headers.items()}
        log({"event": "source_request", "mount": mount,
             "request": self.requestline, "headers": hdrs})
        if not self._auth_ok():
            log({"event": "source_rejected_401", "mount": mount})
            self._send_simple(401, "Authentication Required", b"Authentication Required")
            return
        log({"event": "source_accepted", "mount": mount,
             "content_type": hdrs.get("Content-Type", ""),
             "audio_info": hdrs.get("Ice-audio-info", hdrs.get("ice-audio-info", ""))})
        with LOCK:
            BODY_BYTES[mount] = 0
        self._send_simple(200, "OK")
        log({"event": "read_loop_start", "mount": mount})
        total = 0
        seen = 0
        probes = 0
        self.connection.settimeout(5)
        try:
            while True:
                chunk = self.rfile.read1(8192)
                probes += 1
                if probes <= 12:
                    log({"event": "read_probe", "mount": mount,
                         "got": len(chunk) if chunk else 0, "total": total})
                if not chunk:
                    break
                total += len(chunk)
                seen += len(chunk)
                if seen >= 32768:
                    log({"event": "source_progress", "mount": mount, "bytes": total})
                    seen = 0
        except (ConnectionResetError, BrokenPipeError, TimeoutError) as exc:
            log({"event": "read_exc", "mount": mount, "err": str(exc), "total": total})
        except Exception as exc:
            log({"event": "read_exc2", "mount": mount, "err": repr(exc), "total": total})
        with LOCK:
            BODY_BYTES[mount] = total
        log({"event": "source_gone", "mount": mount, "bytes": total})

    # ---- admin + stats ------------------------------------------------------
    def do_GET(self):
        if self.path.startswith("/admin/metadata"):
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            log({"event": "metadata", "mount": q.get("mount", [""])[0],
                 "song": q.get("song", [""])[0]})
            body = (b"<?xml version='1.0'?>\n"
                    b"<iceresponse><message>Metadata update successful</message>"
                    b"<return>1</return></iceresponse>")
            self._send_simple(200, "OK", body, "text/xml")
            return
        if self.path.startswith("/status-json.xsl"):
            with LOCK:
                sources = [{"mount": m, "listeners": ARGS.listeners,
                            "title": "Legacy Mount"} for m in BODY_BYTES]
            doc = {"icestats": {"source": sources}}
            self._send_simple(200, "OK", json.dumps(doc).encode(),
                              "application/xslt+xml")
            return
        self._send_simple(404, "Not Found", b"Not Found")


def main() -> None:
    global ARGS
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=9331)
    p.add_argument("--password", default="hackme")
    p.add_argument("--listeners", type=int, default=7)
    p.add_argument("--log", default="")
    ARGS = p.parse_args()
    if ARGS.log:
        import os
        os.makedirs(os.path.dirname(ARGS.log) or ".", exist_ok=True)
        if os.path.exists(ARGS.log):
            os.remove(ARGS.log)
    ThreadingTCPServer.allow_reuse_address = True
    ThreadingTCPServer.daemon_threads = True
    server = ThreadingTCPServer((ARGS.host, ARGS.port), Handler)
    print(f"[legacy] listening on {ARGS.host}:{ARGS.port} "
          f"(password={ARGS.password!r}, PUT->404, SOURCE->OK)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
