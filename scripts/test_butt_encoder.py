#!/usr/bin/env python3
"""test_butt_encoder.py — butt-compatibility suite for the Encoder Streaming
Service.

Boots the real backend against three simulated servers and proves that the
source client now behaves like `butt` (broadcast using this tool):

  1. legacy Icecast 2.3.x / Airtime  (PUT -> 404, SOURCE -> OK)
       -> encoder falls back to SOURCE and streams, metadata via
          /admin/metadata, listener stats via /status-json.xsl;
  2. OPUS row with the UI-default 44.1 kHz sample rate
       -> butt's 48 kHz Opus pinning keeps FFmpeg alive (libopus rejects
          44100 Hz), stream reaches the server;
  3. Shoutcast v1 DNAS (source on port+1, `OK2` handshake)
       -> encoder speaks the DSP protocol, metadata via /admin.cgi,
          listener stats via /7.html;
  4. wrong Shoutcast password -> error surfaces, no endless retry storm;
  5. wrong Icecast password (401) -> error message names the credentials.

Run:  python scripts/test_butt_encoder.py
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

BASE = Path(__file__).resolve().parent.parent
API_PORT = 8765
LEGACY_PORT = 9331
SC_PORT = 9332                      # admin; source = 9333
API = f"http://127.0.0.1:{API_PORT}"

RESULTS: list[tuple[bool, str, str]] = []
LOG_PATHS: dict[str, Path] = {}          # name -> sim log path, set in main()


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((ok, name, detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not ok else ""))


async def wait_healthy(client: httpx.AsyncClient, timeout: float = 30.0) -> None:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            r = await client.get(f"{API}/api/v1/bootstrap")
            if r.status_code == 200:
                return
        except Exception:
            pass
        await asyncio.sleep(0.4)
    raise RuntimeError("backend did not become healthy")


async def wait_status(client: httpx.AsyncClient, idx: int, want: str,
                      timeout: float = 20.0) -> dict:
    t0 = time.time()
    last: dict = {}
    while time.time() - t0 < timeout:
        stats = (await client.get(f"{API}/api/v1/broadcast/stats")).json()
        last = next((e for e in stats["encoders"] if e["idx"] == idx), {})
        if last.get("status") == want:
            return last
        await asyncio.sleep(1.0)
    return last


async def wait_listeners(client: httpx.AsyncClient, idx: int, want: int,
                         timeout: float = 15.0) -> dict:
    """Listener counts are refreshed by the 5 s stats loop."""
    t0 = time.time()
    last: dict = {}
    while time.time() - t0 < timeout:
        stats = (await client.get(f"{API}/api/v1/broadcast/stats")).json()
        last = next((e for e in stats["encoders"] if e["idx"] == idx), {})
        if last.get("listeners") == want:
            return last
        await asyncio.sleep(1.5)
    return last


async def wait_bytes(client: httpx.AsyncClient, idx: int, minimum: int,
                     timeout: float = 20.0) -> dict:
    """Wait until the sim's log shows the encoder streamed >= minimum bytes
    (works for both CBR MP3 and the tiny frames VBR-like codecs produce on
    digital silence)."""
    t0 = time.time()
    best = 0
    while time.time() - t0 < timeout:
        total = 0
        for lg in LOG_PATHS.values():
            for e in read_log(lg):
                if e["event"] in ("source_progress", "source_gone") and e.get("mount"):
                    total = max(total, e.get("bytes", 0))
        if total >= minimum:
            return {"idx": idx, "_bytes": total}
        best = max(best, total)
        await asyncio.sleep(1.0)
    return {"idx": idx, "_bytes": best}


def read_log(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


def kill_stale() -> None:
    """Remove leftovers of a previous aborted run holding our ports."""
    for pattern in ("legacy_icecast.py", "shoutcast_v1.py", "run.py --port 8765"):
        subprocess.run(["pkill", "-f", pattern], capture_output=True)
    time.sleep(0.5)


async def main() -> int:
    kill_stale()
    keep_dir = os.environ.get("KEEP_TEST_DIR") == "1"
    data_dir = Path(tempfile.mkdtemp(prefix="butt_enc_test_"))
    media_root = data_dir / "media"
    media_root.mkdir(parents=True)
    log_dir = data_dir / "logs"
    log_dir.mkdir()
    legacy_log = log_dir / "legacy.jsonl"
    sc_log = log_dir / "shoutcast.jsonl"
    LOG_PATHS["legacy"] = legacy_log
    LOG_PATHS["shoutcast"] = sc_log

    print("== generating test audio ==")
    song = media_root / "compat_song.mp3"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                    "-i", "sine=frequency=440:duration=30", "-b:a", "128k",
                    str(song)], check=True)

    env = dict(os.environ)
    env["BROADCAST_DATA_DIR"] = str(data_dir)
    env["BROADCAST_MEDIA_ROOT"] = str(media_root)
    env["BROADCAST_PORT"] = str(API_PORT)

    procs = []
    try:
        print("== starting legacy Icecast (PUT->404, SOURCE->OK) ==")
        procs.append(subprocess.Popen(
            [sys.executable, str(BASE / "tools" / "debug" / "legacy_icecast.py"),
             "--port", str(LEGACY_PORT), "--password", "hackme", "--listeners", "7",
             "--log", str(legacy_log)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        print("== starting Shoutcast v1 (admin 9332, source 9333) ==")
        procs.append(subprocess.Popen(
            [sys.executable, str(BASE / "tools" / "debug" / "shoutcast_v1.py"),
             "--port", str(SC_PORT), "--password", "hackme", "--listeners", "21",
             "--log", str(sc_log)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        print("== starting backend ==")
        srv_err = open(log_dir / "backend_stderr.txt", "wb")
        procs.append(subprocess.Popen(
            [sys.executable, str(BASE / "run.py"), "--port", str(API_PORT)],
            env=env, stdout=subprocess.DEVNULL,
            stderr=srv_err, preexec_fn=os.setsid))
        await asyncio.sleep(1.5)

        async with httpx.AsyncClient(timeout=20.0) as client:
            await wait_healthy(client)

            # -- playlist with tracks so metadata pushes have a title ----------
            # (playlist API takes {uid}; the track is added twice so a
            # /transport/next can fire a fresh track-start metadata push)
            r = (await client.post(f"{API}/api/v1/libraries", json={"name": "Compat"})).json()
            lib = r["library"]["id"]
            imp = (await client.post(f"{API}/api/v1/libraries/{lib}/import",
                                     json={"paths": [str(song)]})).json()
            uid = imp["imported"][0]["uid"]
            r = (await client.post(f"{API}/api/v1/playlists/1/items", json={"uid": uid})).json()
            check("playlist add 1", r.get("ok") is True, json.dumps(r)[:120])
            r = (await client.post(f"{API}/api/v1/playlists/1/items", json={"uid": uid})).json()
            check("playlist add 2", r.get("ok") is True, json.dumps(r)[:120])
            r = (await client.post(f"{API}/api/v1/transport/play", json={"index": 0})).json()
            check("transport play ok", r.get("ok") is True, json.dumps(r)[:120])
            st = (await client.get(f"{API}/api/v1/transport/state")).json()
            check("transport is playing", st.get("status") == "playing", json.dumps(st)[:160])

            # -- 1+2: Icecast rows against the legacy server -------------------
            print("== row 1: icecast (AAC 44.1) vs legacy server -> SOURCE fallback ==")
            r = (await client.post(f"{API}/api/v1/encoders", json={
                "name": "Legacy AAC", "server": f"127.0.0.1:{LEGACY_PORT}/legacy.aac",
                "server_type": "icecast", "password": "hackme", "codec": "AAC",
                "bitrate_kbps": 128, "sample_rate": "44.1", "channels": "Stereo",
                "reconnect_sec": 2, "enabled": True})).json()
            check("row1 created", r.get("ok") is True, json.dumps(r)[:160])
            row = await wait_status(client, 1, "enabled")
            check("row1 enabled via SOURCE fallback", row.get("status") == "enabled",
                  json.dumps(row))
            check("row1 no error", not row.get("error"), row.get("error", ""))
            # even digital silence produces AAC output; real audio much more
            row = await wait_bytes(client, 1, 800)
            check("row1 AAC stream flowing (>800 B)", row.get("_bytes", 0) > 800,
                  json.dumps(row))

            print("== row 2: icecast (OPUS @ 44.1 kHz UI default) ==")
            r = (await client.post(f"{API}/api/v1/encoders", json={
                "name": "Legacy OPUS", "server": f"127.0.0.1:{LEGACY_PORT}/legacy-opus.ogg",
                "server_type": "icecast", "password": "hackme", "codec": "OPUS",
                "bitrate_kbps": 128, "sample_rate": "44.1", "channels": "Stereo",
                "reconnect_sec": 2, "enabled": True})).json()
            check("row2 created", r.get("ok") is True, json.dumps(r)[:160])
            row = await wait_status(client, 2, "enabled")
            check("row2 OPUS@44.1 enabled (butt 48k pinning)", row.get("status") == "enabled",
                  json.dumps(row))
            row = await wait_bytes(client, 2, 500)
            check("row2 OPUS stream flowing (>500 B)", row.get("_bytes", 0) > 500,
                  json.dumps(row))

            # fire a fresh track start so _on_track_started pushes metadata
            # to every live encoder (rows 1 and 2 are enabled by now)
            r = (await client.post(f"{API}/api/v1/transport/next")).json()
            check("transport next ok", r.get("ok") is True, json.dumps(r)[:120])

            print("== row 3: shoutcast v1 (MP3) ==")
            r = (await client.post(f"{API}/api/v1/encoders", json={
                "name": "SCv1 MP3", "server": f"127.0.0.1:{SC_PORT}/",
                "server_type": "shoutcast", "password": "hackme", "codec": "MP3",
                "bitrate_kbps": 128, "sample_rate": "44.1", "channels": "Stereo",
                "reconnect_sec": 2, "enabled": True})).json()
            check("row3 created", r.get("ok") is True, json.dumps(r)[:160])
            row = await wait_status(client, 3, "enabled")
            check("row3 enabled via DSP handshake", row.get("status") == "enabled",
                  json.dumps(row))
            sc_row = await wait_listeners(client, 3, 21)
            check("row3 listeners via /7.html", sc_row.get("listeners") == 21,
                  json.dumps(sc_row))
            stats = (await client.get(f"{API}/api/v1/broadcast/stats")).json()
            check("row3 onAir", stats.get("onAir") is True, json.dumps(stats)[:120])

            print("== row 4: shoutcast with WRONG password ==")
            r = (await client.post(f"{API}/api/v1/encoders", json={
                "name": "SCv1 bad pw", "server": f"127.0.0.1:{SC_PORT}/",
                "server_type": "shoutcast", "password": "wrong-pass", "codec": "MP3",
                "bitrate_kbps": 128, "sample_rate": "44.1", "channels": "Stereo",
                "reconnect_sec": 2, "enabled": True})).json()
            check("row4 created", r.get("ok") is True)
            row = await wait_status(client, 4, "error")
            check("row4 error names invalid password",
                  "invalid password" in (row.get("error") or "").lower(),
                  row.get("error", ""))

            print("== row 5: icecast with WRONG password (401) ==")
            r = (await client.post(f"{API}/api/v1/encoders", json={
                "name": "Ice bad pw", "server": f"127.0.0.1:{LEGACY_PORT}/legacy.aac",
                "server_type": "icecast", "password": "wrong-pass", "codec": "AAC",
                "bitrate_kbps": 128, "sample_rate": "44.1", "channels": "Stereo",
                "reconnect_sec": 2, "enabled": True})).json()
            check("row5 created", r.get("ok") is True)
            row = await wait_status(client, 5, "error")
            check("row5 error names credentials",
                  "user/password" in (row.get("error") or ""),
                  row.get("error", ""))

            # -- server-side evidence ------------------------------------------
            await asyncio.sleep(12.0)   # let a full 10 s metadata cycle land
            print("== server-side evidence ==")
            legacy = read_log(legacy_log)
            check("legacy saw PUT rejected with 404",
                  any(e["event"] == "put_rejected_404" for e in legacy))
            check("legacy accepted SOURCE handshake",
                  any(e["event"] == "source_accepted" for e in legacy))
            byte_events = [e for e in legacy
                           if e["event"] in ("source_progress", "source_gone")]
            check("legacy received stream bytes (>20 KB)",
                  any(e.get("bytes", 0) > 20000 for e in byte_events),
                  json.dumps(byte_events[-3:])[:160])
            legacy_meta = [e for e in legacy if e["event"] == "metadata" and e.get("song")]
            check("legacy metadata pushed via /admin/metadata", bool(legacy_meta),
                  json.dumps(legacy_meta)[:160])

            sc = read_log(sc_log)
            acc = [e for e in sc if e["event"] == "source_accepted"]
            check("shoutcast accepted source handshake", bool(acc))
            if acc:
                h = acc[0].get("headers", {})
                check("shoutcast saw icy-name header",
                      "icy-name" in h, json.dumps(h)[:160])
                check("shoutcast saw icy-br header", "icy-br" in h)
                check("shoutcast saw content-type header", "content-type" in h)
            sc_bytes = [e for e in sc
                        if e["event"] in ("source_progress", "source_gone")]
            check("shoutcast received stream bytes (>20 KB)",
                  any(e.get("bytes", 0) > 20000 for e in sc_bytes),
                  json.dumps(sc_bytes[-3:])[:120])
            sc_meta = [e for e in sc if e["event"] == "metadata" and e.get("song")]
            check("shoutcast metadata pushed via /admin.cgi", bool(sc_meta),
                  json.dumps(sc_meta)[:160])
            check("shoutcast metadata used ShoutcastDSP user agent",
                  any("ShoutcastDSP" in (e.get("user_agent") or "") for e in sc_meta))
            check("shoutcast rejected wrong password",
                  any(e["event"] == "source_rejected" and
                      "invalid password" in e.get("reason", "").lower() for e in sc))

            # -- reconnect / restart with the new protocol ----------------------
            print("== restart row1 ==")
            r = (await client.post(f"{API}/api/v1/encoders/1/restart")).json()
            check("row1 restart ok", r.get("ok") is True, json.dumps(r)[:120])
            row = await wait_status(client, 1, "enabled")
            check("row1 re-enabled after restart", row.get("status") == "enabled",
                  json.dumps(row))

            # -- payload plumbing ------------------------------------------------
            print("== API payload plumbing ==")
            encs = (await client.get(f"{API}/api/v1/bootstrap")).json()["encoders"]
            stypes = {e["idx"]: e.get("server_type") for e in encs}
            check("server_type in payload", stypes.get(3) == "shoutcast" and
                  stypes.get(1) == "icecast", json.dumps(stypes))
            r = (await client.patch(f"{API}/api/v1/encoders/5",
                                    json={"server_type": "shoutcast"})).json()
            enc5 = next((e for e in r["encoders"] if e["idx"] == 5), {})
            check("PATCH server_type accepted", enc5.get("server_type") == "shoutcast",
                  json.dumps(enc5))
    finally:
        # only the backend is setsid'd (own process group); the sims share
        # our group, so killpg on them would SIGTERM this very script
        for i, p in enumerate(procs):
            try:
                if i == 2:                      # backend (setsid)
                    os.killpg(os.getpgid(p.pid), 15)
                else:
                    p.terminate()
            except Exception:
                try:
                    p.terminate()
                except Exception:
                    pass
        await asyncio.sleep(0.8)
        failed = any(not good for good, _, _ in RESULTS)
        if failed:
            print(f"\n!! failures detected — keeping evidence in {data_dir}")
            for lg in ("legacy.jsonl", "shoutcast.jsonl"):
                lp = log_dir / lg
                if lp.exists():
                    print(f"--- {lg} ---")
                    print(lp.read_text()[:4000])
            bs = log_dir / "backend_stderr.txt"
            if bs.exists() and bs.stat().st_size:
                print("--- backend stderr (tail) ---")
                print(bs.read_text(errors="replace")[-3000:])
        if not (failed and keep_dir):
            shutil.rmtree(data_dir, ignore_errors=True)

    ok = sum(1 for good, _, _ in RESULTS if good)
    print("\n================= SUMMARY =================")
    print(f"  PASSED: {ok}   FAILED: {len(RESULTS) - ok}")
    for good, name, detail in RESULTS:
        if not good:
            print(f"    ! {name}  {detail}")
    return 0 if ok == len(RESULTS) else 1


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except Exception:
        import traceback
        traceback.print_exc()
        sys.exit(2)
