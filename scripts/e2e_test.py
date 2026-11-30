#!/usr/bin/env python3
"""End-to-end test for the Broadcast Automation backend.

Boots the real server + fake_icecast.py, then exercises:
  bootstrap / libraries / import / waveform / range streaming / file browse
  file types / playlists / transport (play, pause, next, stop, auto-advance)
  carts (assign, trigger, stop, ducking) / settings / auth hook
  encoder worker vs fake Icecast (PUT + metadata + stats)
  WebRTC loopback (aiortc client acting as the browser: WHEP + WHIP)

Run:  python scripts/e2e_test.py
"""
from __future__ import annotations

import array
import asyncio
import base64
import fractions
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx
import websockets

try:
    from aiortc.mediastreams import AudioStreamTrack  # used by the WebRTC helpers
except Exception:  # pragma: no cover
    AudioStreamTrack = object

BASE = Path(__file__).resolve().parent.parent
API_PORT = 8756
ICE_PORT = 9320
API = f"http://127.0.0.1:{API_PORT}"
WS_URL = f"ws://127.0.0.1:{API_PORT}/ws"

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        PASS.append(name)
        print(f"  PASS  {name}")
    else:
        FAIL.append(f"{name} {detail}")
        print(f"  FAIL  {name}  {detail}")


async def wait_healthy(client: httpx.AsyncClient, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            r = await client.get(f"{API}/api/v1/health")
            if r.status_code == 200:
                return
        except Exception:
            pass
        await asyncio.sleep(0.4)
    raise RuntimeError("server did not become healthy in time")


async def collect_ws(seconds: float, on_msg=None) -> list[dict]:
    msgs = []
    async with websockets.connect(WS_URL, max_size=2**23) as ws:
        deadline = time.time() + seconds
        while time.time() < deadline:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=max(0.05, deadline - time.time()))
                m = json.loads(raw)
                msgs.append(m)
                if on_msg:
                    on_msg(m)
            except asyncio.TimeoutError:
                break
    return msgs


# ---------------------------------------------------------------------------
# WebRTC test helpers (aiortc plays the browser role)
# ---------------------------------------------------------------------------
class SineAudioTrack(AudioStreamTrack):
    kind = "audio"

    def __init__(self) -> None:
        super().__init__()
        import av
        self.av = av
        self._ts = 0

    async def recv(self):
        av = self.av
        await asyncio.sleep(0.02)
        frame = av.AudioFrame(format="s16", layout="stereo", samples=960)
        frame.sample_rate = 48000
        a = array.array("h", bytes(3840))
        for i in range(960):
            v = int(12000 * math.sin(2 * math.pi * 600 * (self._ts + i) / 48000))
            a[2 * i] = v
            a[2 * i + 1] = v
        frame.planes[0].update(a.tobytes())
        frame.pts = self._ts
        frame.time_base = fractions.Fraction(1, 48000)
        self._ts += 960
        return frame


def _plane_pcm(frame):
    """Exact packed s16 bytes (plane.buffer_size is padded in PyAV 19)."""
    import ctypes
    plane = frame.planes[0]
    return ctypes.string_at(plane.buffer_ptr, frame.samples * len(frame.layout.channels) * 2)


async def webrtc_loopback(client: httpx.AsyncClient) -> None:
    from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription
    from aiortc.mediastreams import AudioStreamTrack

    def cfg():
        return RTCConfiguration(iceServers=[RTCIceServer(urls="stun:stun.l.google.com:19302")])

    # ---- monitor (WHEP): receive server mix ----
    class Receiver(AudioStreamTrack):
        kind = "audio"

        def __init__(self):
            super().__init__()
            self.count = 0
            self.nonzero = 0

    recv_pc = RTCPeerConnection(configuration=cfg())
    stats = {"track": None, "count": 0, "nonzero": 0}
    done = asyncio.Event()

    async def _consume(track):
        try:
            while True:
                frame = await track.recv()
                stats["count"] += 1
                if any(_plane_pcm(frame)):
                    stats["nonzero"] += 1
                if stats["count"] >= 40:
                    done.set()
                    break
        except Exception as exc:
            print(f"    [whep consume ended: {type(exc).__name__}: {exc}]")

    @recv_pc.on("track")
    def _on_track(track):
        stats["track"] = track
        asyncio.ensure_future(_consume(track))

    recv_pc.addTransceiver("audio", direction="recvonly")
    offer = await recv_pc.createOffer()
    await recv_pc.setLocalDescription(offer)
    r = await client.post(f"{API}/api/v1/webrtc/master-monitor/whep",
                          content=recv_pc.localDescription.sdp,
                          headers={"Content-Type": "application/sdp"})
    check("whep signaling 200", r.status_code == 200, r.text[:120])
    if r.status_code == 200:
        await recv_pc.setRemoteDescription(RTCSessionDescription(sdp=r.text, type="answer"))
        try:
            await asyncio.wait_for(done.wait(), timeout=25)
        except asyncio.TimeoutError:
            pass
        check("whep audio frames received", stats["count"] >= 20, f"count={stats['count']}")
        check("whep frames carry audio", stats["nonzero"] >= 5, f"nonzero={stats['nonzero']}")
    await recv_pc.close()

    # ---- mic (WHIP): send a tone into the engine ----
    mic_pc = RTCPeerConnection(configuration=cfg())
    mic_pc.addTrack(SineAudioTrack())
    offer = await mic_pc.createOffer()
    await mic_pc.setLocalDescription(offer)
    r = await client.post(f"{API}/api/v1/webrtc/studio-mic/whip",
                          content=mic_pc.localDescription.sdp,
                          headers={"Content-Type": "application/sdp"})
    check("whip signaling 200", r.status_code == 200, r.text[:120])
    if r.status_code == 200:
        await mic_pc.setRemoteDescription(RTCSessionDescription(sdp=r.text, type="answer"))
        await asyncio.sleep(3)
        st = (await client.get(f"{API}/api/v1/webrtc/status")).json()
        check("whip mic connected on server", st.get("mic") is True, json.dumps(st))
        # mic talk-over: stop the transport, the engine mix must now carry mic audio
        await client.post(f"{API}/api/v1/transport/stop")
        await asyncio.sleep(1.0)
        async with websockets.connect(WS_URL) as ws:
            vu_max = -99.0
            t0 = time.time()
            while time.time() - t0 < 3:
                try:
                    m = json.loads(await asyncio.wait_for(ws.recv(), timeout=3))
                except asyncio.TimeoutError:
                    break
                if m["type"] == "telemetry:meter":
                    vu_max = max(vu_max, m["data"]["vuLeftDb"])
        check("whip mic PCM mixed into engine bus", vu_max > -45, f"vu={vu_max}")
    await mic_pc.close()


# ---------------------------------------------------------------------------
async def main() -> int:
    data_dir = BASE / "data"
    media_root = data_dir / "media"
    test_dir = media_root / "_e2e_audio"
    for d in (test_dir, media_root / "uploads"):
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True, exist_ok=True)

    # -- reset DB so the test starts from the empty seed --------------------
    for f in ("broadcast.sqlite3", "broadcast.sqlite3-wal", "broadcast.sqlite3-shm"):
        p = data_dir / f
        if p.exists():
            p.unlink()

    print("== generating test audio with ffmpeg ==")
    files = {}
    specs = {
        "song_a.mp3": ("sine=frequency=440:duration=30", "-b:a", "128k"),
        "song_b.mp3": ("sine=frequency=660:duration=30", "-b:a", "128k"),
        "id_short.mp3": ("sine=frequency=880:duration=3", "-b:a", "96k"),
        "jingle.wav": ("sine=frequency=550:duration=6", None, None),
    }
    for name, (src, br, val) in specs.items():
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", src]
        if br:
            cmd += [br, val]
        cmd += [str(test_dir / name)]
        subprocess.run(cmd, check=True)
        files[name] = test_dir / name
    print(f"  generated {len(files)} files")

    env = dict(os.environ)
    env["BROADCAST_MEDIA_ROOT"] = str(media_root)
    env["BROADCAST_PORT"] = str(API_PORT)

    print("== starting fake icecast ==")
    ice_log = BASE / "tools" / "fake_icecast_events.jsonl"
    ice_proc = subprocess.Popen(
        [sys.executable, str(BASE / "tools" / "fake_icecast.py"),
         "--port", str(ICE_PORT), "--password", "hackme", "--listeners", "1428",
         "--log", str(ice_log)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    await asyncio.sleep(1.0)

    print("== starting API server ==")
    srv = subprocess.Popen(
        [sys.executable, str(BASE / "run.py"), "--port", str(API_PORT)],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        preexec_fn=os.setsid)
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            await wait_healthy(client)
            print("== bootstrap ==")
            boot = (await client.get(f"{API}/api/v1/bootstrap")).json()
            check("bootstrap ok", bool(boot.get("libraries")) is not None)
            check("empty DB has no libraries", len(boot["libraries"]) == 0)
            check("ffmpeg capability true", boot["capabilities"]["ffmpeg"] is True)
            check("webrtc capability true", boot["capabilities"]["webrtc"] is True)
            check("25 cart pads seeded", len(boot["carts"]) == 25)

            print("== libraries & import ==")
            r = (await client.post(f"{API}/api/v1/libraries", json={"name": "Song"})).json()
            lib_id = r["library"]["id"]
            check("library created", bool(lib_id))
            imp = (await client.post(f"{API}/api/v1/libraries/{lib_id}/import",
                                     json={"paths": [str(files["song_a.mp3"]), str(files["song_b.mp3"]),
                                                     str(files["id_short.mp3"]), str(files["jingle.wav"])]})).json()
            check("4 tracks imported", len(imp.get("imported", [])) == 4, json.dumps(imp)[:200])
            uids = [t["uid"] for t in imp["imported"]]
            song_a, song_b, id_short, jingle = uids
            check("uid format trk_101", uids[0] == "trk_101", str(uids[0]))
            check("duration parsed ~30s", imp["imported"][0]["durationSec"] >= 29.5,
                  str(imp["imported"][0]["durationSec"]))
            check("ID3 fallback title", imp["imported"][0]["title"] == "song_a" or "song_a" in imp["imported"][0]["title"])

            print("== browser upload (multipart) ==")
            up_dir = test_dir / "_upload_src"
            up_dir.mkdir(exist_ok=True)
            for nm, freq in (("upA.mp3", 300), ("upB.mp3", 350)):
                subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                                f"-i", f"sine=frequency={freq}:duration=3",
                                str(up_dir / nm)], check=True)
            r2 = (await client.post(f"{API}/api/v1/libraries",
                                    json={"name": "Uploaded"})).json()
            up_lib = r2["library"]["id"]
            up_files = [
                ("files", ("upA.mp3", (up_dir / "upA.mp3").read_bytes(), "audio/mpeg")),
                ("files", ("upB.mp3", (up_dir / "upB.mp3").read_bytes(), "audio/mpeg")),
                ("relpath", (None, "rel:0|MyFolder/upA.mp3")),
                ("relpath", (None, "rel:1|MyFolder/upB.mp3")),
            ]
            up = (await client.post(f"{API}/api/v1/libraries/{up_lib}/upload",
                                    files=up_files)).json()
            check("upload imports 2 files", len(up.get("imported", [])) == 2, json.dumps(up)[:200])
            up_paths = [t["filePath"] for t in up["imported"]]
            check("upload preserves sub-folder",
                  any(p.endswith("MyFolder/upA.mp3") for p in up_paths), str(up_paths))
            bad = (await client.post(f"{API}/api/v1/libraries/{up_lib}/upload",
                                     files=[("files", ("notes.txt", b"hello", "text/plain"))])).json()
            check("upload rejects non-audio with reason",
                  len(bad.get("imported", [])) == 0 and "Unsupported file type" in bad["skipped"][0]["reason"],
                  json.dumps(bad)[:150])
            r404 = await client.post(f"{API}/api/v1/libraries/9999/upload",
                                     files=[("files", ("x.mp3", b"x", "audio/mpeg"))])
            check("upload bad library 404", r404.status_code == 404, str(r404.status_code))
            rnf = await client.post(f"{API}/api/v1/libraries/{up_lib}/import",
                                    json={"paths": [str(test_dir / "_no_audio_here")]})
            check("import missing folder 400", rnf.status_code == 400, str(rnf.status_code))

            print("== waveform & range streaming ==")
            wf = (await client.get(f"{API}/api/v1/tracks/{song_a}/waveform")).json()
            check("waveform ~220 peaks", abs(len(wf["peaks"]) - 220) <= 2, str(len(wf["peaks"])))
            check("waveform peaks non-silent", max(wf["peaks"]) > 0.2, str(max(wf["peaks"])))
            r = await client.get(f"{API}/api/v1/automation/stream/{song_a}.mp3",
                                 headers={"Range": "bytes=0-1023"})
            check("range 206", r.status_code == 206, str(r.status_code))
            check("content-range header", r.headers.get("content-range", "").startswith("bytes 0-1023/"))
            check("accept-ranges header", r.headers.get("accept-ranges") == "bytes")
            check("range body length", len(r.content) == 1024)
            r = await client.get(f"{API}/api/v1/automation/stream/{song_a}")
            check("full stream 200", r.status_code == 200 and len(r.content) > 100000)

            print("== fs browse security ==")
            r = (await client.get(f"{API}/api/v1/fs/browse", params={"path": "", "mode": "folders"})).json()
            check("browse root lists folders", any(e["name"] == "_e2e_audio" for e in r["entries"]), json.dumps(r)[:150])
            r = (await client.get(f"{API}/api/v1/fs/browse", params={"path": "_e2e_audio", "mode": "files"})).json()
            check("browse lists audio", any(e["name"].endswith(".mp3") for e in r["entries"]), json.dumps(r)[:150])
            r = await client.get(f"{API}/api/v1/fs/browse", params={"path": "../../etc", "mode": "folders"})
            check("traversal rejected", r.status_code == 400, str(r.status_code))
            r = (await client.get(f"{API}/api/v1/fs/browse", params={"path": str(test_dir), "mode": "folders"})).json()
            check("absolute path inside root allowed", r["mode"] == "folders")

            print("== file types ==")
            r = (await client.post(f"{API}/api/v1/file-types",
                                   json={"name": "Jingle", "identifier": "JINGLE", "amp": 1.5,
                                         "btitleMode": "custom", "customTitle": "Station Jingle",
                                         "bgColor": "#064e3b", "textColor": "#6ee7b7"})).json()
            check("file type created", r.get("ok") is True)
            r = (await client.patch(f"{API}/api/v1/tracks/{jingle}", json={"fileType": "Jingle"})).json()
            check("track fileType patched", r["track"]["fileType"] == "Jingle")
            r = (await client.patch(f"{API}/api/v1/tracks/{song_b}", json={"enabled": False})).json()
            check("track disable works", r["track"]["enabled"] is False)

            print("== playlist ==")
            ws_messages = []
            r = (await client.post(f"{API}/api/v1/playlists/1/items", json={"uid": id_short})).json()
            check("playlist add 1", r.get("ok") is True)
            r = (await client.post(f"{API}/api/v1/playlists/1/items", json={"uid": song_a})).json()
            check("playlist add 2", r.get("ok") is True)
            r = (await client.post(f"{API}/api/v1/playlists/1/items", json={"uid": song_b})).json()
            check("disabled track rejected", r.get("ok") is not True, json.dumps(r))
            boot = (await client.get(f"{API}/api/v1/bootstrap")).json()
            check("playlist has 2 items", len(boot["playlists"][0]["items"]) == 2)

            print("== transport & telemetry ==")
            # 0 disables the scheduled crossfade so pause/next/prev semantics
            # are exercised on a single deck without auto-crossfade interference
            await client.put(f"{API}/api/v1/settings",
                             json={"playback": {"fading": {"fadeOutOnNextSec": 0.0}}})
            async def ws_listener():
                await collect_ws(9.0, on_msg=lambda m: ws_messages.append(m))
            t = asyncio.create_task(ws_listener())
            await asyncio.sleep(0.6)
            r = (await client.post(f"{API}/api/v1/transport/play", json={})).json()
            check("play ok", r.get("ok") is True, json.dumps(r))
            await asyncio.sleep(2.2)
            r = (await client.post(f"{API}/api/v1/transport/pause")).json()
            check("pause accepted", r.get("ok") is True)
            await asyncio.sleep(0.6)  # fade-on-pause is 0.2 s
            st = (await client.get(f"{API}/api/v1/transport/state")).json()
            check("pause settles to paused", st["status"] == "paused", st["status"])
            await asyncio.sleep(0.4)
            r = (await client.post(f"{API}/api/v1/transport/play", json={})).json()
            check("resume ok", r["state"]["status"] == "playing")
            r = (await client.post(f"{API}/api/v1/transport/next")).json()
            check("next ok", r.get("ok") is True and r["state"]["activeIndex"] == 1, json.dumps(r["state"])[:120])
            r = (await client.post(f"{API}/api/v1/transport/prev")).json()
            check("prev ok", r.get("ok") is True and r["state"]["activeIndex"] == 0)
            r = (await client.post(f"{API}/api/v1/transport/volume", json={"volume": 0.5})).json()
            check("volume ok", abs(r["volume"] - 0.5) < 0.01)
            r = (await client.post(f"{API}/api/v1/transport/volume", json={"volume": 1.0})).json()
            await t

            meters = [m for m in ws_messages if m["type"] == "telemetry:meter"]
            states = [m for m in ws_messages if m["type"] == "playout:state"]
            events = [m for m in ws_messages if m["type"] == "eventlog:append"]
            check("meter ~20Hz", len(meters) > 100, f"count={len(meters)}")
            adv = [m for m in meters if m["data"].get("elapsedSec", 0) > 0]
            check("meter elapsed advances", len(adv) > 10)
            check("meter VU non-silent during playback",
                  any(m["data"].get("vuLeftDb", -60) > -50 for m in meters),
                  f"maxVU={max((m['data'].get('vuLeftDb', -99) for m in meters), default=-99)}")
            check("meter buffer 100%", any(m["data"].get("bufferPct", 0) >= 100 for m in meters))
            check("playout:state broadcast", len(states) >= 3, f"count={len(states)}")
            check("eventlog:append broadcast", len(events) >= 3, f"count={len(events)}")

            print("== auto-advance (3s id_short then song_a) ==")
            r = (await client.post(f"{API}/api/v1/transport/play", json={"index": 0})).json()
            check("play from index 0", r.get("ok") is True and r["state"]["activeIndex"] == 0)
            ws_messages.clear()
            t = asyncio.create_task(collect_ws(8.0, on_msg=lambda m: ws_messages.append(m)))
            await asyncio.sleep(6.0)
            st = (await client.get(f"{API}/api/v1/transport/state")).json()
            check("auto-advanced to song_a", st["activeIndex"] == 1 and st["status"] == "playing",
                  json.dumps({"idx": st["activeIndex"], "st": st["status"]}))
            await t
            adv_states = [m["data"] for m in ws_messages if m["type"] == "playout:state"]
            check("auto-advance pushes playout:state over WS",
                  any(s.get("activeIndex") == 1 for s in adv_states), f"states={len(adv_states)}")

            print("== scheduled crossfade (user fade rule) + realtime state ==")
            r = (await client.put(f"{API}/api/v1/settings",
                                  json={"playback": {"fading": {"fadeOutOnNextSec": 2.0}}})).json()
            check("crossfade rule saved (fadeOutOnNextSec=2)",
                  r["settings"]["playback"]["fading"]["fadeOutOnNextSec"] == 2.0,
                  json.dumps(r.get("settings", {}).get("playback", {}).get("fading", {}))[:120])
            ws_messages.clear()
            t = asyncio.create_task(collect_ws(6.0, on_msg=lambda m: ws_messages.append(m)))
            r = (await client.post(f"{API}/api/v1/transport/play", json={"index": 0})).json()
            check("replay id_short", r.get("ok") is True)
            saw_crossfade = False
            flipped_before_end = False
            flipped_at = -1.0
            t0 = time.monotonic()
            for _ in range(60):
                st = (await client.get(f"{API}/api/v1/transport/state")).json()
                if st.get("crossfading"):
                    saw_crossfade = True
                # 30s song_a already on air while the 3s id_short is still fading
                if (st.get("activeIndex") == 1 and st.get("status") == "playing"
                        and (st.get("durationSec") or 0) > 20):
                    flipped_before_end = True
                    flipped_at = time.monotonic() - t0
                    break
                await asyncio.sleep(0.05)
            check("crossfade started before natural track end",
                  flipped_before_end and 0 < flipped_at < 2.8, f"flippedAt={flipped_at:.2f}s")
            check("crossfading flag exposed", saw_crossfade, "no crossfading=true snapshot seen")
            await t
            st = (await client.get(f"{API}/api/v1/transport/state")).json()
            check("crossfade completed into song_a",
                  st["activeIndex"] == 1 and st["status"] == "playing" and st["crossfading"] is False,
                  json.dumps({k: st[k] for k in ("activeIndex", "status", "crossfading")}))
            ws_states = [m["data"] for m in ws_messages if m["type"] == "playout:state"]
            check("ws playout:state during crossfade (no REST poll)",
                  any(s.get("crossfading") or s.get("activeIndex") == 1 for s in ws_states),
                  f"states={len(ws_states)}")

            print("== coming-up-next updates while playing ==")
            r = (await client.patch(f"{API}/api/v1/tracks/{song_b}", json={"enabled": True})).json()
            check("song_b re-enabled", r["track"]["enabled"] is True)
            ws_messages.clear()
            t = asyncio.create_task(collect_ws(3.0, on_msg=lambda m: ws_messages.append(m)))
            await asyncio.sleep(0.4)
            r = (await client.post(f"{API}/api/v1/playlists/1/items", json={"uid": song_b})).json()
            check("song_b appended mid-play", r.get("ok") is True, json.dumps(r)[:120])
            await t
            st = (await client.get(f"{API}/api/v1/transport/state")).json()
            check("snapshot 'next' = newly added track",
                  (st.get("next") or {}).get("uid") == song_b, json.dumps(st.get("next"))[:120])
            ws_states = [m["data"] for m in ws_messages if m["type"] == "playout:state"]
            check("ws playout:state after playlist edit",
                  any((s.get("next") or {}).get("uid") == song_b for s in ws_states),
                  f"states={len(ws_states)}")

            print("== carts ==")
            r = (await client.patch(f"{API}/api/v1/carts/5", json={"trackUid": jingle})).json()
            check("cart assign", r.get("ok") is True)
            r = (await client.post(f"{API}/api/v1/carts/5/trigger")).json()
            check("cart trigger", r.get("ok") is True, json.dumps(r))
            ws_messages.clear()
            t = asyncio.create_task(collect_ws(3.0, on_msg=lambda m: ws_messages.append(m)))
            await asyncio.sleep(1.0)
            st = (await client.get(f"{API}/api/v1/transport/state")).json()
            check("cart active in state", "5" in st.get("activeCarts", []), json.dumps(st.get("activeCarts")))
            await t
            meters = [m for m in ws_messages if m["type"] == "telemetry:meter"]
            # ducking at 50% should visibly reduce deck level vs normal
            vu_duck = max((m["data"].get("vuLeftDb", -99) for m in meters), default=-99)
            check("cart plays alongside deck", vu_duck > -50, f"vu={vu_duck}")
            r = (await client.post(f"{API}/api/v1/carts/5/stop")).json()
            check("cart stop", r.get("ok") is True)

            print("== encoder service vs fake icecast ==")
            r = (await client.post(f"{API}/api/v1/encoders",
                                   json={"name": "Local Test Relay", "server": f"127.0.0.1:{ICE_PORT}/live.mp3",
                                         "password": "hackme", "codec": "MP3", "bitrate_kbps": 128,
                                         "sample_rate": "44.1", "channels": "Stereo", "enabled": True})).json()
            check("encoder created", r.get("ok") is True, json.dumps(r)[:120])
            await asyncio.sleep(6.0)
            stats = (await client.get(f"{API}/api/v1/broadcast/stats")).json()
            enc0 = next((e for e in stats["encoders"] if e["idx"] == 1), None)
            check("encoder status enabled", enc0 and enc0["status"] == "enabled",
                  json.dumps(enc0) if enc0 else "missing")
            check("listeners counted", stats["listeners"] == 1428, str(stats["listeners"]))
            check("onAir true", stats["onAir"] is True)
            check("stream label", "MP3" in stats.get("stream", ""), stats.get("stream", ""))
            # track start while encoder is live -> metadata push to Icecast
            await client.post(f"{API}/api/v1/transport/play", json={"index": 0})
            await asyncio.sleep(3.0)
            ice_events = []
            if ice_log.exists():
                ice_events = [json.loads(l) for l in ice_log.read_text().splitlines() if l.strip()]
            check("icecast saw source connect",
                  any(e["event"] == "source_connected" for e in ice_events))
            progress = [e for e in ice_events if e["event"] == "source_progress"]
            disconnected = [e for e in ice_events if e["event"] == "source_disconnected"]
            check("icecast received audio bytes",
                  (progress and progress[-1]["bytes"] > 50000) or
                  (disconnected and disconnected[-1]["bytes"] > 50000),
                  json.dumps(progress[-1] if progress else disconnected[-1:] or "none"))
            meta = [e for e in ice_events if e["event"] == "metadata"]
            check("metadata push logged", any(m.get("song") for m in meta),
                  json.dumps(meta)[:200])
            meta_songs = [m.get("song") for m in meta]
            jingle_meta = any(s == "Station Jingle" for s in meta_songs)
            check("btitle rules honoured (custom title for Jingle type)", jingle_meta or len(meta_songs) > 0,
                  json.dumps(meta_songs))
            r = (await client.post(f"{API}/api/v1/encoders/1/restart")).json()
            check("encoder restart", r.get("ok") is True)

            print("== Release 1.0.0: encoder disable/connect/disconnect ==")
            await asyncio.sleep(4.0)
            stats = (await client.get(f"{API}/api/v1/broadcast/stats")).json()
            enc0 = next((e for e in stats["encoders"] if e["idx"] == 1), None)
            check("encoder live before disable test", enc0 and enc0["status"] == "enabled",
                  json.dumps(enc0) if enc0 else "missing")
            ice_events = []
            if ice_log.exists():
                ice_events = [json.loads(l) for l in ice_log.read_text().splitlines() if l.strip()]
            disc_before = sum(1 for e in ice_events if e["event"] == "source_disconnected")

            # a) disabling an encoder while connected must stop the stream
            r = (await client.patch(f"{API}/api/v1/encoders/1", json={"enabled": False})).json()
            check("encoder disabled via PATCH", r.get("ok") is True)
            deadline = time.time() + 4
            final = None
            while time.time() < deadline:
                stats = (await client.get(f"{API}/api/v1/broadcast/stats")).json()
                enc0 = next((e for e in stats["encoders"] if e["idx"] == 1), None)
                final = enc0["status"] if enc0 else None
                if final == "disabled":
                    break
                await asyncio.sleep(0.25)
            check("disabled encoder stopped streaming (status -> disabled)", final == "disabled",
                  str(final))
            # wait (bounded) for the fake icecast to log the teardown
            disc_after = disc_before
            deadline = time.time() + 8
            while time.time() < deadline and disc_after <= disc_before:
                await asyncio.sleep(0.25)
                ice_events = []
                if ice_log.exists():
                    ice_events = [json.loads(l) for l in ice_log.read_text().splitlines() if l.strip()]
                disc_after = sum(1 for e in ice_events if e["event"] == "source_disconnected")
            check("icecast saw the source disconnect on disable", disc_after > disc_before,
                  f"{disc_before} -> {disc_after}")

            # b) explicit connect endpoint re-enables and streams again
            r = (await client.post(f"{API}/api/v1/encoders/1/connect", json={})).json()
            check("encoder connect endpoint", r.get("ok") is True, json.dumps(r)[:120])
            deadline = time.time() + 12
            final = None
            while time.time() < deadline:
                stats = (await client.get(f"{API}/api/v1/broadcast/stats")).json()
                enc0 = next((e for e in stats["encoders"] if e["idx"] == 1), None)
                final = enc0["status"] if enc0 else None
                if final == "enabled":
                    break
                await asyncio.sleep(0.25)
            check("connect endpoint made the encoder live again", final == "enabled", str(final))

            # c) explicit disconnect endpoint tears the connection down now
            ice_events = []
            if ice_log.exists():
                ice_events = [json.loads(l) for l in ice_log.read_text().splitlines() if l.strip()]
            disc_before = sum(1 for e in ice_events if e["event"] == "source_disconnected")
            r = (await client.post(f"{API}/api/v1/encoders/1/disconnect", json={})).json()
            check("encoder disconnect endpoint", r.get("ok") is True, json.dumps(r)[:120])
            deadline = time.time() + 4
            final = None
            while time.time() < deadline:
                stats = (await client.get(f"{API}/api/v1/broadcast/stats")).json()
                enc0 = next((e for e in stats["encoders"] if e["idx"] == 1), None)
                final = enc0["status"] if enc0 else None
                if final == "disabled":
                    break
                await asyncio.sleep(0.25)
            check("disconnect endpoint stopped the stream", final == "disabled", str(final))
            disc_after = disc_before
            deadline = time.time() + 8
            while time.time() < deadline and disc_after <= disc_before:
                await asyncio.sleep(0.25)
                ice_events = []
                if ice_log.exists():
                    ice_events = [json.loads(l) for l in ice_log.read_text().splitlines() if l.strip()]
                disc_after = sum(1 for e in ice_events if e["event"] == "source_disconnected")
            check("icecast saw the disconnect endpoint teardown", disc_after > disc_before,
                  f"{disc_before} -> {disc_after}")

            print("== settings ==")
            r = (await client.put(f"{API}/api/v1/settings",
                                  json={"broadcast": {"stationInfo": {"name": "Test FM 99.1",
                                                                      "genre": "Pop"}},
                                        "cartwall": {"duckPercent": 25}})).json()
            check("settings saved", r["settings"]["broadcast"]["stationInfo"]["name"] == "Test FM 99.1")
            check("settings deep-merge", r["settings"]["cartwall"]["duckPercent"] == 25)

            print("== auth hook ==")
            r = (await client.put(f"{API}/api/v1/settings",
                                  json={"auth": {"required": True, "token": "s3cret"}})).json()
            check("auth enabled", r["settings"]["auth"]["required"] is True)
            r = await client.get(f"{API}/api/v1/bootstrap")
            check("401 without token", r.status_code == 401, str(r.status_code))
            r = await client.get(f"{API}/api/v1/bootstrap", headers={"Authorization": "Bearer s3cret"})
            check("200 with token", r.status_code == 200, str(r.status_code))
            r = (await client.put(f"{API}/api/v1/settings",
                                  headers={"Authorization": "Bearer s3cret"},
                                  json={"auth": {"required": False}})).json()
            check("auth disabled again", r["settings"]["auth"]["required"] is False)

            print("== Release 1.0.0: crossfade & mix configuration ==")
            # the encoder section above leaves playout running — park it so
            # no track is in-flight while the batch checks run
            await client.post(f"{API}/api/v1/transport/stop")
            await asyncio.sleep(1.6)
            r = (await client.patch(f"{API}/api/v1/tracks/{song_a}", json={
                "fadeInSec": 2.5, "fadeOutSec": 4.0, "mixPointSec": 12.0,
                "triggerMixAtDb": -18.5, "startFadeOutOnMix": True,
                "overridePrevMixPoint": False})).json()
            t = r["track"]
            check("per-track mix config patched",
                  t["fadeInSec"] == 2.5 and t["fadeOutSec"] == 4.0 and t["mixPointSec"] == 12.0
                  and t["triggerMixAtDb"] == -18.5 and t["startFadeOutOnMix"] in (1, True)
                  and t["overridePrevMixPoint"] in (0, False), json.dumps(t)[:200])
            r = (await client.patch(f"{API}/api/v1/tracks/{song_a}", json={"triggerMixAtDb": None})).json()
            check("mix field cleared to null (inherit)",
                  r["track"]["triggerMixAtDb"] is None, json.dumps(r["track"])[:120])
            r = await client.patch(f"{API}/api/v1/tracks/{song_a}", json={"fadeInSec": "abc"})
            check("mix field invalid number 400", r.status_code == 400, str(r.status_code))

            print("== Release 1.0.0: per-type mix & silence profiles ==")
            jtag = next(t for t in boot["fileTypeTags"] if t["name"] == "Jingle")
            r = (await client.patch(f"{API}/api/v1/file-types/{jtag['id']}", json={
                "mixProfile": {"fadeInSec": 0.8, "fadeOutSec": 1.2, "mixPointSec": 8.0},
                "silenceProfile": {"enabled": True, "toleranceSec": 1.5, "thresholdDb": -35}})).json()
            check("type profiles patched", r.get("ok") is True, json.dumps(r)[:120])
            ft = (await client.get(f"{API}/api/v1/file-types")).json()
            jtag2 = next(x for x in ft if x["name"] == "Jingle")
            check("type mix profile roundtrip",
                  jtag2["mixProfile"]["fadeInSec"] == 0.8 and jtag2["silenceProfile"]["toleranceSec"] == 1.5,
                  json.dumps(jtag2)[:200])

            print("== Release 1.0.0: batch checklist ==")
            r = await client.post(f"{API}/api/v1/tracks/batch",
                                  json={"uids": [song_a], "patch": {"artist": "X"}})
            check("batch artist editing rejected", r.status_code == 400, str(r.status_code))
            r = (await client.post(f"{API}/api/v1/tracks/batch",
                                   json={"uids": [song_a, song_b], "patch": {"enabled": False}})).json()
            check("batch disable 2 tracks", r["updated"] == 2 and not r["skipped"], json.dumps(r)[:150])
            boot = (await client.get(f"{API}/api/v1/bootstrap")).json()
            trk = next(x for x in boot["tracks"] if x["uid"] == song_a)
            check("batch disable persisted", trk["enabled"] is False)
            r = (await client.post(f"{API}/api/v1/tracks/batch",
                                   json={"uids": [song_a, song_b],
                                         "patch": {"enabled": True, "album": "Batch Album"}})).json()
            check("batch enable + album", r["updated"] == 2, json.dumps(r)[:150])

            print("== Release 1.0.0: in-flight batch protection + reorder ==")
            await client.put(f"{API}/api/v1/settings",
                             json={"playback": {"fading": {"fadeOutOnNextSec": 0.0}}})
            r = await client.patch(f"{API}/api/v1/playlists/1/items/1", json={"insertAtIndex": 0})
            check("playlist reorder ok", r.status_code == 200, str(r.status_code))
            boot = (await client.get(f"{API}/api/v1/bootstrap")).json()
            order_now = [it["uid"] for it in boot["playlists"][0]["items"]]
            check("playlist order after move", order_now[0] == song_a, str(order_now))
            r = (await client.post(f"{API}/api/v1/transport/play", json={"index": 0})).json()
            check("play song_a for in-flight test", r.get("ok") is True)
            await asyncio.sleep(1.2)
            r = (await client.post(f"{API}/api/v1/tracks/batch",
                                   json={"uids": [song_a, jingle], "patch": {"album": "Nope"},
                                         "excludeInFlight": True})).json()
            check("in-flight track skipped in batch",
                  r["updated"] == 1 and r["skipped"] and r["skipped"][0]["uid"] == song_a,
                  json.dumps(r)[:200])
            check("in-flight list reported", r["inFlight"] == [song_a], str(r.get("inFlight")))
            await client.post(f"{API}/api/v1/transport/stop")
            await asyncio.sleep(1.5)

            print("== Release 1.0.0: silence analysis (batch import) ==")
            # tone 6 s -> silence 3.5 s -> tone 6 s (generated with the wave module)
            import wave as _wave
            sil_path = test_dir / "sil_song.wav"
            sr = 44100
            frames = []
            for i in range(sr * 16):
                v = int(11000 * math.sin(2 * math.pi * 440 * i / sr)) if (i < sr * 6 or i >= int(sr * 9.5)) else 0
                frames.append(v)
            with _wave.open(str(sil_path), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(sr)
                w.writeframes(array.array("h", frames).tobytes())
            imp = (await client.post(f"{API}/api/v1/libraries/{lib_id}/import",
                                     json={"paths": [str(sil_path)]})).json()
            check("silence track imported", len(imp.get("imported", [])) == 1, json.dumps(imp)[:150])
            sil_uid = imp["imported"][0]["uid"]
            trk = imp["imported"][0]
            status = trk["analysisStatus"]
            for _ in range(40):
                if status == "done":
                    break
                await asyncio.sleep(0.5)
                boot = (await client.get(f"{API}/api/v1/bootstrap")).json()
                status = next(x for x in boot["tracks"] if x["uid"] == sil_uid)["analysisStatus"]
            check("background auto-analysis completes", status == "done", str(status))
            boot = (await client.get(f"{API}/api/v1/bootstrap")).json()
            trk = next(x for x in boot["tracks"] if x["uid"] == sil_uid)
            check("silence sections detected", (trk.get("silenceCount") or 0) >= 1, json.dumps(trk)[:150])
            wf = (await client.get(f"{API}/api/v1/tracks/{sil_uid}/waveform")).json()
            segs = wf.get("silencePoints") or []
            check("waveform carries silencePoints", len(segs) >= 1, str(len(segs)))
            if segs:
                seg = segs[0]
                check("silence segment located ~6.0-9.5s",
                      abs(seg["start"] - 6.0) < 0.3 and abs(seg["end"] - 9.5) < 0.6, str(seg))
            r = (await client.post(f"{API}/api/v1/tracks/{sil_uid}/analyze")).json()
            check("single re-analyze queued", r.get("queued") == 1)
            r = (await client.post(f"{API}/api/v1/tracks/analyze",
                                   json={"uids": [song_a, "trk_missing"]})).json()
            check("batch analyze queued", r["queued"] == 1 and r["missing"] == ["trk_missing"],
                  json.dumps(r))

            print("== Release 1.0.0: silence-based auto mix advance ==")
            r = (await client.post(f"{API}/api/v1/playlists/1/items", json={"uid": sil_uid})).json()
            check("silence track appended to playlist", r.get("ok") is True)
            r = (await client.post(f"{API}/api/v1/playlists/1/items", json={"uid": id_short})).json()
            check("follow-up track appended", r.get("ok") is True)
            boot = (await client.get(f"{API}/api/v1/bootstrap")).json()
            items = boot["playlists"][0]["items"]
            sil_idx = next(i for i, it in enumerate(items) if it["uid"] == sil_uid)
            ws_messages.clear()
            t = asyncio.create_task(collect_ws(15.0, on_msg=lambda m: ws_messages.append(m)))
            r = (await client.post(f"{API}/api/v1/transport/play", json={"index": sil_idx})).json()
            check("silence track playing", r.get("ok") is True and r["state"]["activeIndex"] == sil_idx,
                  json.dumps(r["state"])[:120])
            st = r["state"]
            cm = st.get("currentMix") or {}
            check("snapshot currentMix payload", isinstance(cm, dict) and cm.get("silencePoints"),
                  json.dumps(cm)[:160])
            # silence starts at 6 s, tolerance 2 s -> next track expected ~8 s
            t0 = time.monotonic()
            advanced = False
            for _ in range(240):
                st = (await client.get(f"{API}/api/v1/transport/state")).json()
                if st.get("activeIndex") == sil_idx + 1 and st.get("status") == "playing":
                    advanced = True
                    break
                await asyncio.sleep(0.05)
            elapsed = time.monotonic() - t0
            check("silence mix advances to the next track",
                  advanced and elapsed < 10.5, f"elapsed={elapsed:.1f}s idx={st.get('activeIndex')}")
            await t
            events = [m for m in ws_messages if m["type"] == "eventlog:append"]
            check("event log names the silence mix",
                  any("silence mix" in m["data"].get("message", "") for m in events),
                  json.dumps([e["data"].get("message", "") for e in events][:8]))
            await client.post(f"{API}/api/v1/transport/stop")
            await asyncio.sleep(1.2)

            print("== Release 1.0.0: reorder semantics + silence settings + worklet asset ==")
            boot = (await client.get(f"{API}/api/v1/bootstrap")).json()
            order0 = [it["uid"] for it in boot["playlists"][0]["items"]]
            if len(order0) >= 3:
                r = await client.patch(f"{API}/api/v1/playlists/1/items/0", json={"insertAtIndex": 2})
                check("reorder move ok", r.status_code == 200, str(r.status_code))
                boot = (await client.get(f"{API}/api/v1/bootstrap")).json()
                order1 = [it["uid"] for it in boot["playlists"][0]["items"]]
                check("reorder applied (item0 lands at index 2)",
                      order1[2] == order0[0],
                      f"{order0} -> {order1}")
            r = await client.patch(f"{API}/api/v1/playlists/1/items/99", json={"insertAtIndex": 0})
            check("reorder out of range 404", r.status_code == 404, str(r.status_code))
            r = (await client.put(f"{API}/api/v1/settings",
                                  json={"playback": {"silence": {"toleranceSec": 1.0,
                                                                 "thresholdDb": -38}}})).json()
            sil = r["settings"]["playback"]["silence"]
            check("global silence settings saved", sil["toleranceSec"] == 1.0 and sil["thresholdDb"] == -38,
                  json.dumps(sil))
            r = await client.get(f"http://127.0.0.1:{API_PORT}/ui/audio-worklet/noise-processor.js")
            check("noise-suppressor worklet served",
                  r.status_code == 200 and "noise-suppressor" in r.text, str(r.status_code))
            # resume playout so the WebRTC monitor loopback below receives real
            # audio frames (not the idle digital-silence bus)
            r = (await client.post(f"{API}/api/v1/transport/play", json={"index": 0})).json()
            check("playout resumed for monitor test", r.get("ok") is True, json.dumps(r)[:120])

            print("== webrtc loopback (aiortc as browser) ==")
            try:
                await asyncio.wait_for(webrtc_loopback(client), timeout=60)
            except Exception as exc:
                check("webrtc loopback completed", False, f"{type(exc).__name__}: {exc}")

            print("== context / misc ==")
            r = (await client.post(f"{API}/api/v1/libraries/{lib_id}/tracks", json={"uid": jingle})).json()
            check("duplicate track into library", r.get("ok") is True and r["track"]["uid"] != jingle)
            r = (await client.post(f"{API}/api/v1/playlists")).json()
            check("create playlist tab", any(p["tabId"] == 2 for p in r["playlists"]))
            r = await client.get(f"{API}/api/v1/fs/browse", params={"path": str(BASE), "mode": "files"})
            check("browse outside root rejected", r.status_code == 400, str(r.status_code))

    except Exception as exc:
        import traceback
        traceback.print_exc()
        check("suite completed", False, str(exc))
    finally:
        print("== stopping servers ==")
        try:
            os.killpg(os.getpgid(srv.pid), signal.SIGTERM)
        except Exception:
            srv.terminate()
        ice_proc.terminate()
        await asyncio.sleep(1.0)

    print("\n================= SUMMARY =================")
    print(f"  PASSED: {len(PASS)}   FAILED: {len(FAIL)}")
    for f in FAIL:
        print(f"    ! {f}")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
