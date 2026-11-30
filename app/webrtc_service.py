"""WebRTC Service (instruction.txt section 6) — aiortc native implementation.

Two flows, both negotiated with a single HTTP POST of an SDP offer:

* WHEP  POST /api/v1/webrtc/master-monitor/whep   browser  <-  server mix
        (Settings -> Playback -> Browser audio monitoring / #btn-connect-monitor)
* WHIP  POST /api/v1/webrtc/studio-mic/whip       browser  ->  server mix
        (the MIC button in the Player Transport Footer)

The monitor track paces itself at 20 ms and always serves the *latest*
mixed frame from the engine's FrameTap, so cue audio stays low-latency.
Incoming microphone audio is resampled to 48 kHz stereo s16le and pushed
into the engine's mic ring buffer where it is summed onto the master bus.
"""
from __future__ import annotations

import asyncio
import ctypes
import fractions
import time
from typing import Optional

try:
    import av
    from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription
    from aiortc.mediastreams import AudioStreamTrack, MediaStreamError  # noqa: F401  (import guard)
    AIORTC_AVAILABLE = True
except Exception:  # pragma: no cover - optional dependency
    # Define stand-ins so this module still imports (and the API can answer
    # "webrtc unavailable") when aiortc/PyAV are not installed.
    AIORTC_AVAILABLE = False

    class AudioStreamTrack:                     # minimal stub
        kind = "audio"

    class MediaStreamError(Exception):
        pass

    av = None

from . import config

SAMPLES_PER_FRAME = config.FRAME_SAMPLES      # 960
SAMPLE_RATE = config.SAMPLE_RATE              # 48000
FRAME_BYTES = config.BYTES_PER_FRAME          # 3840
TIME_BASE = fractions.Fraction(1, SAMPLE_RATE)

MONITOR_STREAM = "master-monitor"
MIC_STREAM = "studio-mic"


def _plane_bytes(frame: "av.AudioFrame") -> bytes:  # noqa: UP037
    """Read the valid packed s16 PCM from the first plane.

    NOTE: plane.buffer_size is the padded allocation in PyAV 19 (can be many
    times larger than the real payload), so compute the exact size from the
    frame geometry instead: samples * channels * 2 bytes (s16).
    """
    plane = frame.planes[0]
    nbytes = frame.samples * len(frame.layout.channels) * 2
    return ctypes.string_at(plane.buffer_ptr, nbytes)


class EngineMonitorTrack(AudioStreamTrack):
    """Server -> browser cue audio pulled from the engine FrameTap."""

    kind = "audio"

    def __init__(self, tap) -> None:
        super().__init__()
        self.tap = tap
        self._samples_sent = 0
        self._start: Optional[float] = None
        self._silence = bytes(FRAME_BYTES)

    async def recv(self) -> "av.AudioFrame":  # noqa: UP037
        if self._start is None:
            self._start = time.time()
        # pace: serve one 20 ms frame every 20 ms of wall clock
        target = self._start + self._samples_sent / SAMPLE_RATE
        delay = target - time.time()
        if delay > 0:
            await asyncio.sleep(delay)
        elif delay < -0.2:  # consumer stalled; resync
            self._start = time.time()
            self._samples_sent = 0

        data = self.tap.latest() or self._silence
        frame = av.AudioFrame(format="s16", layout="stereo", samples=SAMPLES_PER_FRAME)
        frame.sample_rate = SAMPLE_RATE
        frame.planes[0].update(data[:FRAME_BYTES])
        frame.pts = self._samples_sent
        frame.time_base = TIME_BASE
        self._samples_sent += SAMPLES_PER_FRAME
        return frame


class WebRTCService:
    """Owns the peer connections for the (single-slot) monitor and mic."""

    def __init__(self, engine) -> None:
        self.engine = engine
        self.pcs: dict[str, RTCPeerConnection] = {}
        self.monitor_tap = engine.add_tap("wrtc-monitor")
        self.lock = asyncio.Lock()          # asyncio lock: handlers await inside
        self.mic_task: Optional[asyncio.Task] = None
        self.mic_active = False

    @property
    def available(self) -> bool:
        return AIORTC_AVAILABLE

    def _ice_config(self) -> "RTCConfiguration":  # noqa: UP037
        stun = config.WEBRTC_STUN_SERVER
        return RTCConfiguration(iceServers=[RTCIceServer(urls=stun)] if stun else [])

    async def _close_peer(self, name: str) -> None:
        pc = self.pcs.pop(name, None)
        if pc is not None:
            try:
                await pc.close()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Monitor (WHEP): browser offers recvonly, we answer with engine mix
    # ------------------------------------------------------------------
    async def handle_whep(self, offer_sdp: str) -> str:
        if not AIORTC_AVAILABLE:
            raise RuntimeError("aiortc is not installed - WebRTC monitor unavailable")
        async with self.lock:
            await self._close_peer(MONITOR_STREAM)
            pc = RTCPeerConnection(configuration=self._ice_config())
            self.pcs[MONITOR_STREAM] = pc
            pc.addTrack(EngineMonitorTrack(self.monitor_tap))

            @pc.on("connectionstatechange")
            async def _on_state():
                if pc.connectionState in ("failed", "closed"):
                    await self._close_peer(MONITOR_STREAM)

            await pc.setRemoteDescription(RTCSessionDescription(sdp=offer_sdp, type="offer"))
            answer = await pc.createAnswer()
            await pc.setLocalDescription(answer)
            return pc.localDescription.sdp

    # ------------------------------------------------------------------
    # Mic (WHIP): browser offers sendonly, we receive into the engine
    # ------------------------------------------------------------------
    async def handle_whip(self, offer_sdp: str) -> str:
        if not AIORTC_AVAILABLE:
            raise RuntimeError("aiortc is not installed - WebRTC mic unavailable")
        async with self.lock:
            await self._close_peer(MIC_STREAM)
            pc = RTCPeerConnection(configuration=self._ice_config())
            self.pcs[MIC_STREAM] = pc
            self.mic_active = False
            pc.addTransceiver("audio", direction="recvonly")

            @pc.on("track")
            def _on_track(track):
                if track.kind == "audio":
                    self.mic_task = asyncio.ensure_future(self._consume_mic(track))
                    self.mic_active = True

            @pc.on("connectionstatechange")
            async def _on_state():
                if pc.connectionState in ("failed", "closed"):
                    await self._close_peer(MIC_STREAM)
                    self.mic_active = False

            await pc.setRemoteDescription(RTCSessionDescription(sdp=offer_sdp, type="offer"))
            answer = await pc.createAnswer()
            await pc.setLocalDescription(answer)
            return pc.localDescription.sdp

    async def _consume_mic(self, track) -> None:
        """Opus-in -> 48k stereo s16le PCM into the engine mic buffer."""
        resampler = av.AudioResampler(format="s16", layout="stereo", rate=SAMPLE_RATE)
        try:
            while True:
                frame = await track.recv()
                for out in resampler.resample(frame):
                    data = _plane_bytes(out)
                    if data:
                        self.engine.push_mic(data)
        except Exception:
            self.mic_active = False

    def mic_connected(self) -> bool:
        pc = self.pcs.get(MIC_STREAM)
        return bool(pc and pc.connectionState == "connected")

    def monitor_connected(self) -> bool:
        pc = self.pcs.get(MONITOR_STREAM)
        return bool(pc and pc.connectionState == "connected")

    async def shutdown(self) -> None:
        for name in list(self.pcs.keys()):
            await self._close_peer(name)
