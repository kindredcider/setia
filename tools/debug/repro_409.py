#!/usr/bin/env python3
"""repro_409.py — drive the project's REAL EncoderManager against strict_icecast.

Scenario:
  phase 1: an external zombie source occupies the mount for 6 s  -> the worker
           must report "Icecast rejected source (409)" and retry calmly
  phase 2: zombie disconnects (mount freed)                      -> worker must
           take over and stream (status enabled)
  phase 3: manager.restart() mid-stream                          -> detect
           duplicate concurrent source connections (self-inflicted 409)

Every status transition + every strict-server event is printed, then analysed.
"""
from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import sys
import threading
import time

WS = "/home/z/my-project/share/agent-model/6b0c3c9952d0cb578343489f"
PROJ = f"{WS}/work-backend"
ICE_PORT = 9321
LOG = f"{WS}/tmp/strict_events.jsonl"

os.environ["BROADCAST_DATA_DIR"] = f"{WS}/tmp/repro_data"
os.environ["BROADCAST_MEDIA_ROOT"] = f"{WS}/tmp/repro_data/media"
os.environ["BROADCAST_DB_PATH"] = f"{WS}/tmp/repro_data/broadcast.sqlite3"
sys.path.insert(0, PROJ)


def start_ice():
    proc = subprocess.Popen(
        [sys.executable, f"{WS}/scripts/strict_icecast.py",
         "--port", str(ICE_PORT), "--password", "hackme", "--log", LOG],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1.0)
    return proc


def ice_events() -> list[dict]:
    if not os.path.exists(LOG):
        return []
    out = []
    with open(LOG) as fh:
        for line in fh:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


def status_watcher(mgr, stop):
    last = None
    while not stop.is_set():
        for idx, w in mgr.workers.items():
            line = (idx, w.status, w.last_error)
            if last != line:
                print(f"  [{time.strftime('%H:%M:%S')}] worker#{idx}: {line}", flush=True)
                last = line
        time.sleep(0.2)


def main() -> int:
    for d in ("tmp/repro_data", "tmp/repro_data/media"):
        os.makedirs(f"{WS}/{d}", exist_ok=True)
    for f in ("broadcast.sqlite3", "broadcast.sqlite3-wal", "broadcast.sqlite3-shm"):
        p = f"{WS}/tmp/repro_data/{f}"
        if os.path.exists(p):
            os.remove(p)

    ice = start_ice()

    from app.db import Database
    from app.engine import MasterAudioEngine
    from app.encoders import EncoderManager

    db = Database()
    engine = MasterAudioEngine(db)          # idle bus feeds digital silence
    mgr = EncoderManager(db, engine)

    db.execute(
        "INSERT INTO encoders(idx, name, enabled, host, port, mount, tls, password, "
        "is_public, reconnect_sec, sample_rate, codec, bitrate_kbps, channels, "
        "disable_metadata, status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (1, "Repro Encoder", 1, "127.0.0.1", ICE_PORT, "/live", 0, "hackme",
         0, 2, "44.1", "MP3", 128, "Stereo", 0, "disabled"),
    )
    mgr.reload()

    stop = threading.Event()
    threading.Thread(target=status_watcher, args=(mgr, stop), daemon=True).start()

    print("\n== PHASE 1: zombie source occupies /live for 6 s ==", flush=True)
    zombie = socket.create_connection(("127.0.0.1", ICE_PORT))
    zombie.sendall(
        b"PUT /live HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Basic "
        + base64.b64encode(b"source:hackme") +
        b"\r\nContent-Type: audio/mpeg\r\n\r\n")
    time.sleep(6.0)

    print("\n== PHASE 2: zombie disconnects (mount freed) ==", flush=True)
    zombie.close()
    time.sleep(9.0)

    print("\n== PHASE 3: restart() mid-stream (dup-connection check) ==", flush=True)
    mgr.restart(1)
    time.sleep(9.0)

    evs = ice_events()
    src_reqs = [e for e in evs if e["event"] == "source_request"]
    acc = [e for e in evs if e["event"] == "source_accepted"]
    rej = [e for e in evs if e["event"] == "source_rejected_409"]
    print("\n==== SUMMARY ====")
    print(f"total source PUT requests             : {len(src_reqs)}")
    print(f"accepted                              : {len(acc)}")
    print(f"409 rejected                          : {len(rej)}")
    stamps = sorted([e["ts"] for e in src_reqs])
    overlaps = [round(b - a, 2) for a, b in zip(stamps, stamps[1:]) if b - a < 1.0]
    print(f"PUTs <1s apart (possible dup connects): {overlaps}")
    w = mgr.workers.get(1)
    print(f"final worker status                   : {w.status if w else 'gone'} / err={w.last_error if w else ''}")
    stats = mgr.stats_snapshot()
    print(f"stats snapshot                        : { {k: stats[k] for k in ('onAir','listeners','stream')} }")

    stop.set()
    mgr.shutdown()
    engine.shutdown()
    ice.terminate()
    return 0


if __name__ == "__main__":
    sys.exit(main())
