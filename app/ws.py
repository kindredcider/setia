"""Realtime WebSocket bus (/ws) — instruction.txt section 4.

Message envelope: {"type": "...", "data": {...}}

| type              | frequency     | feeds in demo_argon4.html                  |
|-------------------|---------------|--------------------------------------------|
| telemetry:meter   | ~20 Hz        | #np-elapsed/#np-remaining/#np-playhead,    |
|                   |               | #vu-meter LEDs, Buffer % footer            |
| playout:state     | on change +   | #np-title, #next-title, deck footer,       |
|                   | 1 s reconcile | active row highlight, Crossfade pill       |
| playlist:updated  | on edit       | #playlist-body re-render everywhere        |
| eventlog:append   | on events     | #event-log-list prepend                    |
| broadcast:stats   | every 5 s     | #header-onair-pill, Listeners, Stream pill,|
|                   |               | #encoder-table-body badges                 |
"""
from __future__ import annotations

import asyncio
from typing import Optional

from fastapi import WebSocket


class Hub:
    """Fan-out hub with one bounded queue + sender task per client."""

    def __init__(self) -> None:
        self.clients: dict[WebSocket, asyncio.Queue] = {}

    def push(self, message: dict) -> None:
        for ws, q in list(self.clients.items()):
            try:
                q.put_nowait(message)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()          # drop the oldest telemetry frame
                    q.put_nowait(message)
                except Exception:
                    pass

    # alias used from engine threads
    push_threadsafe = push

    async def attach(self, ws: WebSocket) -> None:
        await ws.accept()
        q: asyncio.Queue = asyncio.Queue(maxsize=250)
        self.clients[ws] = q
        asyncio.create_task(self._sender(ws, q))

    def detach(self, ws: WebSocket) -> None:
        self.clients.pop(ws, None)

    async def _sender(self, ws: WebSocket, q: asyncio.Queue) -> None:
        try:
            while True:
                msg = await q.get()
                await ws.send_json(msg)
        except Exception:
            self.clients.pop(ws, None)

    def client_count(self) -> int:
        return len(self.clients)


async def pump(hub: Hub, engine, enc_manager, stop: asyncio.Event) -> None:
    """The 20 Hz telemetry pump + 1 s playout:state + 5 s broadcast:stats."""
    last_stats = 0.0
    last_state = 0.0
    while not stop.is_set():
        # forward engine-thread events (playout:state, eventlog:append)
        while True:
            ev = engine.pop_event()
            if not ev:
                break
            hub.push(ev)
        try:
            hub.push({"type": "telemetry:meter", "data": engine.get_meter()})
        except Exception:
            pass
        now = asyncio.get_running_loop().time()
        if now - last_state >= 1.0:
            # periodic full-state reconciliation: the highlight cursor, deck
            # cards and "Coming Up Next" self-heal even if a one-shot
            # playout:state push was dropped by the bounded WS queue
            last_state = now
            try:
                hub.push({"type": "playout:state", "data": engine.snapshot()})
            except Exception:
                pass
        if now - last_stats >= 5.0:
            last_stats = now
            try:
                hub.push({"type": "broadcast:stats", "data": enc_manager.stats_snapshot()})
            except Exception:
                pass
        await asyncio.sleep(0.02)


def ws_token_ok(ws: WebSocket, auth_settings: dict) -> bool:
    """Auth hook for the socket: `wss://host/ws?token=...` when enabled."""
    if not auth_settings.get("required"):
        return True
    expected = auth_settings.get("token", "")
    provided = ws.query_params.get("token", "")
    return bool(expected) and provided == expected
