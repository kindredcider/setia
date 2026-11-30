#!/usr/bin/env python3
"""repro_stall.py — reproduce the "silent death" 409 storm against the real encoder.

Story this simulates (the classic Butt/Icecast #2403 scenario):
  1. encoder connects, streams happily;
  2. the server-side "network path dies silently": the stall server accepts,
     reads a little, then stops reading AND never closes (like a dead peer,
     NAT timeout or a server that lost its uplink);
  3. operator hits Reconnect (restart) -> what happens to the mount?

With the current code the worker is blocked in sendall() with NO socket
timeout, so stop_event cannot interrupt it: join(timeout=3) fails, restart()
spawns a DUPLICATE worker while the zombie connection still holds the mount
-> the new worker receives 409 forever.  This script proves (or disproves)
that for the checked-out code.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time

WS = "/home/z/my-project/share/agent-model/6b0c3c9952d0cb578343489f"
PROJ = f"{WS}/work-backend"
ICE_PORT = 9331
LOG = f"{WS}/tmp/stall_events.jsonl"

os.environ["BROADCAST_DATA_DIR"] = f"{WS}/tmp/stall_data"
os.environ["BROADCAST_MEDIA_ROOT"] = f"{WS}/tmp/stall_data/media"
os.environ["BROADCAST_DB_PATH"] = f"{WS}/tmp/stall_data/broadcast.sqlite3"
sys.path.insert(0, PROJ)

STALL_HEAD = open(f"{WS}/scripts/stall_icecast.py").read() if os.path.exists(f"{WS}/scripts/stall_icecast.py") else None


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


def main() -> int:
    for d in ("tmp/stall_data", "tmp/stall_data/media"):
        os.makedirs(f"{WS}/{d}", exist_ok=True)
    for f in ("broadcast.sqlite3", "broadcast.sqlite3-wal", "broadcast.sqlite3-shm"):
        p = f"{WS}/tmp/stall_data/{f}"
        if os.path.exists(p):
            os.remove(p)

    ice = subprocess.Popen(
        [sys.executable, f"{WS}/scripts/stall_icecast.py",
         "--port", str(ICE_PORT), "--password", "hackme", "--log", LOG],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1.0)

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
        (1, "Stall Encoder", 1, "127.0.0.1", ICE_PORT, "/live", 0, "hackme",
         0, 2, "44.1", "MP3", 128, "Stereo", 0, "disabled"),
    )
    mgr.reload()

    def watch():
        last = None
        t_end = time.time() + 40
        while time.time() < t_end:
            for idx, w in mgr.workers.items():
                line = (idx, w.status, w.last_error)
                if last != line:
                    print(f"  [{time.strftime('%H:%M:%S')}] worker#{idx}: {line}", flush=True)
                    last = line
            time.sleep(0.2)

    threading.Thread(target=watch, daemon=True).start()

    print("\n== connect + stream 3 s ==", flush=True)
    time.sleep(3.0)
    print("\n== server dies silently (accepts, then stalls forever) ==", flush=True)
    # the stall server stops reading after `stall_after_bytes`; it never closes
    evs = ice_events()
    for e in evs:
        if e["event"] == "stall_now":
            print(f"  server stalled at t={e['ts']:.1f}")
    time.sleep(10.0)

    print("\n== operator hits Reconnect (restart) ==", flush=True)
    t0 = time.time()
    res = mgr.restart(1)
    print(f"  restart() returned in {time.time()-t0:.1f}s -> {res}", flush=True)
    time.sleep(12.0)

    evs = ice_events()
    acc = [e for e in evs if e["event"] == "source_accepted"]
    rej = [e for e in evs if e["event"] == "source_rejected_409"]
    reqs = [e for e in evs if e["event"] == "source_request" and "Ice-Name" in e.get("headers", {})]
    print("\n==== SUMMARY ====")
    print(f"backend PUT requests      : {len(reqs)}")
    print(f"accepted                  : {len(acc)}")
    print(f"409 rejected              : {len(rej)}")
    stamps = sorted([e["ts"] for e in reqs])
    print(f"PUT timeline deltas       : {[round(b-a,1) for a,b in zip(stamps, stamps[1:])]}")
    ws = mgr.workers
    print(f"workers registered        : {list(ws.keys())}")
    for idx, w in ws.items():
        print(f"  worker#{idx}: {w.status} / {w.last_error} / alive={w.is_alive()}")
    mgr.shutdown()
    engine.shutdown()
    ice.terminate()
    return 0


if __name__ == "__main__":
    sys.exit(main())
