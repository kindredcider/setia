#!/usr/bin/env python3
"""shoutcast_v1.py — a Shoutcast v1 (DNAS 1.9.x) stand-in for source clients.

Implements the classic DSP protocol that butt's shoutcast.cpp speaks:

  * source clients connect on port+1 (the configured port is the admin port);
  * the first line is the bare source password, wrong password answers
    `invalid password` and the socket closes (butt prints the same);
  * icy-* headers follow, terminated by an empty line;
  * the server answers `OK2` and keeps reading the raw stream body;
  * metadata updates arrive as GET /admin.cgi?pass=...&mode=updinfo&song=...
    on the admin port (the classic ShoutcastDSP user agent);
  * listener stats come from GET /7.html on the admin port
    (`<body>current,status,peak,max,unique,bitrate,song</body>`).

Usage:
  python tools/debug/shoutcast_v1.py [--port 9332] [--password hackme]
                                     [--listeners 21] [--log FILE]
(the source port is always port+1)
"""
from __future__ import annotations

import argparse
import json
import socket
import threading
import time
from urllib.parse import urlparse, parse_qs

ARGS = None
LOCK = threading.Lock()
STATE = {"bytes": 0, "headers": {}, "connected": False}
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
    print(f"[sc-v1] {json.dumps(entry)}", flush=True)


def _recv_line(conn: socket.socket) -> str:
    buf = b""
    while not buf.endswith(b"\n"):
        part = conn.recv(1)
        if not part:
            break
        buf += part
    return buf.decode("utf-8", "replace").rstrip("\r\n")


def _recv_headers(conn: socket.socket) -> dict[str, str]:
    hdrs: dict[str, str] = {}
    while True:
        line = _recv_line(conn)
        if not line:
            break
        if ":" in line:
            k, _, v = line.partition(":")
            hdrs[k.strip().lower()] = v.strip()
    return hdrs


def source_worker(conn: socket.socket) -> None:
    try:
        conn.settimeout(10)
        password = _recv_line(conn)
        if password != ARGS.password:
            log({"event": "source_rejected", "reason": "invalid password"})
            conn.sendall(b"invalid password\r\n")
            return
        hdrs = _recv_headers(conn)
        log({"event": "source_accepted", "headers": hdrs})
        with LOCK:
            STATE["headers"] = hdrs
            STATE["connected"] = True
            STATE["bytes"] = 0
        conn.sendall(b"OK2\r\n")       # real DNAS 1.9.x answers OK2
        conn.settimeout(15)
        total = 0
        seen = 0
        try:
            while True:
                chunk = conn.recv(8192)
                if not chunk:
                    break
                total += len(chunk)
                seen += len(chunk)
                if seen >= 32768:
                    log({"event": "source_progress", "bytes": total})
                    seen = 0
        except (ConnectionResetError, BrokenPipeError, socket.timeout, TimeoutError):
            pass
        with LOCK:
            STATE["bytes"] = total
            STATE["connected"] = False
        log({"event": "source_gone", "bytes": total})
    except Exception as exc:
        log({"event": "source_error", "error": str(exc)})
    finally:
        try:
            conn.close()
        except Exception:
            pass


def source_listener(host: str, port: int) -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, port))
    srv.listen(4)
    print(f"[sc-v1] source port listening on {host}:{port}", flush=True)
    while True:
        conn, _addr = srv.accept()
        threading.Thread(target=source_worker, args=(conn,), daemon=True).start()


def admin_worker(conn: socket.socket) -> None:
    try:
        conn.settimeout(5)
        req = b""
        while b"\r\n\r\n" not in req:
            part = conn.recv(4096)
            if not part:
                return
            req += part
        head = req.partition(b"\r\n")[0].decode("utf-8", "replace")
        path = head.split(" ")[1] if " " in head else "/"
        q = parse_qs(urlparse(path).query)
        ua = ""
        for line in req.split(b"\r\n")[1:]:
            if line.lower().startswith(b"user-agent:"):
                ua = line.partition(b":")[2].decode("utf-8", "replace").strip()
        if urlparse(path).path.startswith("/admin.cgi"):
            if q.get("pass", [""])[0] != ARGS.password:
                conn.sendall(b"HTTP/1.0 401 Unauthorized\r\n\r\n")
                return
            if q.get("mode", [""])[0] == "updinfo":
                song = q.get("song", [""])[0]
                log({"event": "metadata", "song": song, "user_agent": ua})
            conn.sendall(b"HTTP/1.0 200 OK\r\n"
                         b"Content-Type: text/html\r\n\r\n"
                         b"<html><body>OK</body></html>")
            return
        if urlparse(path).path.startswith("/7.html"):
            with LOCK:
                current = ARGS.listeners if STATE["connected"] else 0
                status = 1 if STATE["connected"] else 0
                song = "Current Song"
                for e in reversed(META_LOG):
                    if e.get("song"):
                        song = e["song"]
                        break
            body = f"<body>{current},{status},{ARGS.peak},{ARGS.max},{current},{ARGS.bitrate},{song}</body>".encode()
            conn.sendall(b"HTTP/1.0 200 OK\r\n"
                         b"Content-Type: text/plain\r\n\r\n")
            conn.sendall(body)
            return
        conn.sendall(b"HTTP/1.0 404 Not Found\r\n\r\n")
    except Exception as exc:
        log({"event": "admin_error", "error": str(exc)})
    finally:
        try:
            conn.close()
        except Exception:
            pass


def admin_listener(host: str, port: int) -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, port))
    srv.listen(4)
    print(f"[sc-v1] admin port listening on {host}:{port}", flush=True)
    while True:
        conn, _addr = srv.accept()
        threading.Thread(target=admin_worker, args=(conn,), daemon=True).start()


def main() -> None:
    global ARGS
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=9332,
                   help="admin port; source clients connect on port+1")
    p.add_argument("--password", default="hackme")
    p.add_argument("--listeners", type=int, default=21)
    p.add_argument("--peak", type=int, default=88)
    p.add_argument("--max", type=int, default=200)
    p.add_argument("--bitrate", type=int, default=128)
    p.add_argument("--log", default="")
    ARGS = p.parse_args()
    if ARGS.log:
        import os
        os.makedirs(os.path.dirname(ARGS.log) or ".", exist_ok=True)
        if os.path.exists(ARGS.log):
            os.remove(ARGS.log)
    threading.Thread(target=admin_listener, args=(ARGS.host, ARGS.port), daemon=True).start()
    source_listener(ARGS.host, ARGS.port + 1)


if __name__ == "__main__":
    main()
