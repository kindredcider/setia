#!/usr/bin/env python3
"""strict_icecast.py — an Icecast 2.4-faithful source-side server for debugging.

Mimics the parts of real Icecast2 that fake_icecast.py does NOT:
  * mount reservation: only ONE source client per mount at a time; any
    concurrent second source gets `HTTP/1.1 409 Conflict` + "Mountpoint in use"
    exactly like real Icecast's source_reserve() failure path;
  * the mount is released as soon as the source socket disconnects;
  * verbatim logging of every source request line + headers + body stats.

Usage:
  python strict_icecast.py [--port 9321] [--password hackme] [--log FILE]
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
BUSY: dict[str, float] = {}          # mount -> ts when reserved
META_LOG: list[dict] = []
BODY_BYTES: dict[str, int] = {}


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
    print(f"[strict] {json.dumps(entry)}", flush=True)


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

    def _send_simple(self, code: int, text: str, body: bytes = b"", ctype: str = "text/plain") -> None:
        try:
            self.send_response(code)
            self.send_header("Server", "Icecast 2.4.4 (strict sim)")
            self.send_header("Content-Type", ctype)
            if body:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)
            self.close_connection = code >= 400 or not body
        except Exception:
            pass

    # ---- source path (real Icecast semantics) -----------------------------
    def do_PUT(self):
        mount = self.path
        hdrs = {k: v for k, v in self.headers.items()}
        log({"event": "source_request", "mount": mount,
             "request": self.requestline, "headers": hdrs})
        if not self._auth_ok():
            body = b"Authentication Required"
            log({"event": "source_rejected_401", "mount": mount})
            self._send_simple(401, "Authentication Required", body)
            return
        with LOCK:
            free = mount not in BUSY
            if free:
                BUSY[mount] = time.time()
        if not free:
            body = b"Mountpoint in use"
            log({"event": "source_rejected_409", "mount": mount,
                 "held_for_sec": round(time.time() - BUSY.get(mount, 0), 1)})
            self._send_simple(409, "Mountpoint in use", body)
            return
        log({"event": "source_accepted", "mount": mount,
             "content_type": hdrs.get("Content-Type", ""),
             "chunked": hdrs.get("Transfer-Encoding", "")})
        # Icecast answers the handshake, then keeps reading until EOF.  Real
        # Icecast also drops a source that sends nothing for <source-timeout>
        # seconds (default 10) and releases the mount.
        self._send_simple(200, "OK")
        self.connection.settimeout(ARGS.source_timeout)
        total = 0
        try:
            while True:
                chunk = self.rfile.read1(8192)
                if not chunk:
                    break
                total += len(chunk)
        except (ConnectionResetError, BrokenPipeError, TimeoutError):
            pass
        with LOCK:
            BUSY.pop(mount, None)
        log({"event": "source_gone_released", "mount": mount, "bytes": total,
             "reason": "source-timeout" if total and total < 8192 else "eof"})

    # ---- admin + stats -----------------------------------------------------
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
                            "title": "Strict Mount"} for m in BUSY]
            doc = {"icestats": {"source": sources}}
            body = json.dumps(doc).encode()
            self._send_simple(200, "OK", body, "application/xslt+xml")
            return
        self._send_simple(404, "Not Found", b"Not Found")

    def do_SOURCE(self):
        self.do_PUT()


def main() -> None:
    global ARGS
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=9321)
    p.add_argument("--password", default="hackme")
    p.add_argument("--listeners", type=int, default=17)
    p.add_argument("--source-timeout", type=int, default=10,
                   help="drop a source that sends no data for N secs (Icecast <source-timeout>)")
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
    print(f"[strict] listening on {ARGS.host}:{ARGS.port} "
          f"(password={ARGS.password!r})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
