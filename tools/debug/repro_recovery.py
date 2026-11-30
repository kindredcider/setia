#!/usr/bin/env python3
"""repro_recovery.py — full recovery proof against realistic Icecast semantics.

Topology:  EncoderWorker ⇄ silent-drop proxy ⇄ strict_icecast (mount
reservation 409 + <source-timeout>, like real Icecast 2.4).

Story:
  phase 1  encoder connects through the proxy and streams (ON AIR)
  phase 2  the proxy silently stops forwarding upstream = the network path
           dies without any FIN/RST (Wi-Fi drop / NAT timeout)
  phase 3  watch the encoder recover: it must abort the dead link, the server
           must release the mount, the next reconnect must succeed (enabled)

Run: python repro_recovery.py
"""
from __future__ import annotations

import json
import os
import select
import socket
import subprocess
import sys
import threading
import time

WS = "/home/z/my-project/share/agent-model/6b0c3c9952d0cb578343489f"
PROJ = f"{WS}/work-backend"
ICE_PORT = 9321
PROXY_PORT = 9351
LOG = f"{WS}/tmp/recovery_events.jsonl"

os.environ["BROADCAST_DATA_DIR"] = f"{WS}/tmp/recovery_data"
os.environ["BROADCAST_MEDIA_ROOT"] = f"{WS}/tmp/recovery_data/media"
os.environ["BROADCAST_DB_PATH"] = f"{WS}/tmp/recovery_data/broadcast.sqlite3"
sys.path.insert(0, PROJ)

state = {"drop": False, "dropped_at": None}


_HELD: list[socket.socket] = []   # keeps dead-path sockets alive (GC must not close them)


def proxy_loop(client: socket.socket, born_at: float) -> None:
    """Forward client->server until the drop flag flips, then silently stop
    forwarding AND stop reading (window -> 0, like a real dead uplink).
    Only connections that existed before the drop are affected; new
    connections forwarded normally (the path 'healed' for them)."""
    server = socket.create_connection(("127.0.0.1", ICE_PORT))
    # small rcvbuf so the encoder's stall surfaces in seconds, not minutes
    client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8192)
    try:
        while True:
            dead = (state["dropped_at"] is not None
                    and born_at < state["dropped_at"])
            watch = [] if dead else [client]
            watch.append(server)          # downstream always monitored
            r, _, _ = select.select(watch, [], [], 0.5)
            for s in r:
                data = s.recv(65536)
                if not data:
                    return                 # EOF/RST on this side
                if s is client:
                    # upstream: after the silent drop this never happens
                    # (we stopped reading -> window 0 -> client sendall stalls)
                    server.sendall(data)
                else:
                    # downstream: Icecast's handshake response comes back here
                    client.sendall(data)
    except OSError:
        pass
    finally:
        try:
            server.close()
        except Exception:
            pass
        if dead:
            # hold the client-side socket open and unread forever: this is
            # the "dead path" that never ACKs again (and never sends FIN)
            _HELD.append(client)
        else:
            try:
                client.close()
            except Exception:
                pass


def main() -> int:
    for d in ("tmp/recovery_data", "tmp/recovery_data/media"):
        os.makedirs(f"{WS}/{d}", exist_ok=True)
    for f in ("broadcast.sqlite3", "broadcast.sqlite3-wal", "broadcast.sqlite3-shm"):
        p = f"{WS}/tmp/recovery_data/{f}"
        if os.path.exists(p):
            os.remove(p)
    if os.path.exists(LOG):
        os.remove(LOG)

    ice = subprocess.Popen(
        [sys.executable, f"{WS}/scripts/strict_icecast.py",
         "--port", str(ICE_PORT), "--password", "hackme",
         "--source-timeout", "6", "--log", LOG],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1.0)

    acc = socket.socket()
    acc.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    acc.bind(("127.0.0.1", PROXY_PORT))
    acc.listen(16)

    def accept_loop():
        while True:
            c, _ = acc.accept()
            threading.Thread(target=proxy_loop, args=(c, time.time()), daemon=True).start()

    threading.Thread(target=accept_loop, daemon=True).start()

    from app.db import Database
    from app.engine import MasterAudioEngine
    from app.encoders import EncoderManager

    db = Database()
    engine = MasterAudioEngine(db)
    mgr = EncoderManager(db, engine)

    db.execute(
        "INSERT INTO encoders(idx, name, enabled, host, port, mount, tls, password, "
        "is_public, reconnect_sec, sample_rate, codec, bitrate_kbps, channels, "
        "disable_metadata, status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (1, "Recovery Encoder", 1, "127.0.0.1", PROXY_PORT, "/live", 0, "hackme",
         0, 2, "44.1", "MP3", 128, "Stereo", 0, "disabled"),
    )
    mgr.reload()

    def watch(stop):
        last = None
        while not stop.is_set():
            for idx, w in mgr.workers.items():
                line = (idx, w.status, w.last_error[:60])
                if last != line:
                    print(f"  [{time.strftime('%H:%M:%S')}] worker#{idx}: {line}", flush=True)
                    last = line
            time.sleep(0.2)

    stop = threading.Event()
    threading.Thread(target=watch, args=(stop,), daemon=True).start()

    print("\n== PHASE 1: connect + stream through proxy ==", flush=True)
    time.sleep(4.0)

    print("\n== PHASE 2: network path dies silently (proxy stops forwarding) ==", flush=True)
    t_drop = time.time()
    state["drop"] = True
    state["dropped_at"] = t_drop
    time.sleep(40.0)

    evs = []
    with open(LOG) as fh:
        for line in fh:
            try:
                evs.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    acc_src = [e["ts"] for e in evs if e["event"] == "source_accepted"]
    rej = [e for e in evs if e["event"] == "source_rejected_409"]
    rel = [e for e in evs if e["event"] == "source_gone_released"]
    recovered = [t for t in acc_src if state["dropped_at"] and t > state["dropped_at"]]

    w = mgr.workers.get(1)
    print("\n==== SUMMARY ====")
    print(f"409s seen                       : {len(rej)}")
    print(f"mount released after path death : {len(rel)} time(s)")
    if recovered:
        print(f"RECOVERED: accepted reconnect {recovered[0]-state['dropped_at']:.1f}s after path death")
    else:
        print("NOT RECOVERED: no accepted source after path death")
    print(f"final worker status             : {w.status if w else 'gone'} / {w.last_error[:80] if w else ''}")
    ok = bool(recovered) and w and w.status == "enabled"
    print(f"VERDICT: {'PASS' if ok else 'FAIL'}")
    stop.set()
    mgr.shutdown()
    engine.shutdown()
    ice.terminate()
    acc.close()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
