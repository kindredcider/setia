#!/usr/bin/env python3
"""stall_icecast.py — an Icecast-like source server that can die SILENTLY.

Accepts the first source on the mount, reads up to --stall-after bytes, then
STOPS reading and never closes the socket (mimics a dead uplink / NAT hole /
half-open connection).  Any further source on the same mount gets exactly what
real Icecast sends while the dead source is still "connected":

    HTTP/1.1 409 Conflict  (body: Mountpoint in use)

Run: python stall_icecast.py [--port 9331] [--stall-after 65536]
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import socket
import threading
import time

ARGS = None
LOCK = threading.Lock()
LOG = None


def log(entry: dict) -> None:
    entry["ts"] = time.time()
    if LOG:
        try:
            with open(LOG, "a") as fh:
                fh.write(json.dumps(entry) + "\n")
        except OSError:
            pass
    print(f"[stall] {json.dumps(entry)}", flush=True)


def handle(conn: socket.socket, addr) -> None:
    conn.settimeout(5)
    try:
        buf = b""
        while b"\r\n\r\n" not in buf:
            part = conn.recv(4096)
            if not part:
                return
            buf += part
        head = buf.decode("latin1", "replace")
        line0 = head.split("\r\n")[0]
        headers = {}
        for h in head.split("\r\n")[1:]:
            if ":" in h:
                k, _, v = h.partition(":")
                headers[k.strip()] = v.strip()
        mount = line0.split()[1] if len(line0.split()) > 1 else "/"
        log({"event": "source_request", "mount": mount, "request": line0, "headers": headers})

        auth = headers.get("Authorization", "")
        ok = False
        if auth.startswith("Basic "):
            try:
                u, _, p = base64.b64decode(auth[6:]).decode().partition(":")
                ok = u == "source" and p == ARGS.password
            except Exception:
                ok = False
        if not ok:
            conn.sendall(b"HTTP/1.1 401 Authentication Required\r\nContent-Length: 0\r\n\r\n")
            return

        with LOCK:
            busy = STALL["busy"] is not None
            if not busy:
                STALL["busy"] = conn
        if busy:
            body = b"Mountpoint in use"
            log({"event": "source_rejected_409", "mount": mount})
            conn.sendall(b"HTTP/1.1 409 Conflict\r\n"
                         b"Content-Type: text/plain\r\n"
                         + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
            conn.close()
            return

        log({"event": "source_accepted", "mount": mount})
        conn.sendall(b"HTTP/1.1 200 OK\r\nServer: StallIcecast/1.0\r\n\r\n")
        conn.settimeout(None)
        total = 0
        try:
            while total < ARGS.stall_after:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                total += len(chunk)
        except Exception:
            pass
        log({"event": "stall_now", "mount": mount, "bytes_seen": total})
        # "uplink died": stop reading app data (window stays 0), but keep
        # watching for the peer vanishing — real Icecast notices a dead
        # source via EOF/RST on the socket and then releases the mount.
        import select
        while True:
            r, _, _ = select.select([conn], [], [], 5)
            if r:
                try:
                    peek = conn.recv(4096, socket.MSG_PEEK)   # no drain
                except OSError:
                    break
                if not peek:
                    break                                     # FIN -> source gone
            time.sleep(0.2)
        log({"event": "source_gone_released", "mount": mount})
        with LOCK:
            if STALL["busy"] is conn:
                STALL["busy"] = None
    except Exception as exc:
        log({"event": "handler_error", "error": repr(exc)})
    finally:
        try:
            conn.close()
        except Exception:
            pass


STALL = {"busy": None}


def main() -> None:
    global ARGS, LOG
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=9331)
    p.add_argument("--password", default="hackme")
    p.add_argument("--stall-after", type=int, default=65536)
    p.add_argument("--log", default="")
    ARGS = p.parse_args()
    LOG = ARGS.log
    if LOG:
        os.makedirs(os.path.dirname(LOG) or ".", exist_ok=True)
        if os.path.exists(LOG):
            os.remove(LOG)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((ARGS.host, ARGS.port))
    srv.listen(16)
    print(f"[stall] listening on {ARGS.host}:{ARGS.port}", flush=True)
    while True:
        conn, addr = srv.accept()
        threading.Thread(target=handle, args=(conn, addr), daemon=True).start()


if __name__ == "__main__":
    main()
