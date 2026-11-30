"""FastAPI application: Control API + Realtime bus + WebRTC signaling.

Run with:  python run.py            (or: uvicorn app.main:app --port 8000)
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import api, auth as auth_core, config, ws as ws_mod
from .analysis import worker as analysis_worker
from .db import db
from .encoders import EncoderManager
from .engine import MasterAudioEngine
from .webrtc_service import MONITOR_STREAM, MIC_STREAM, WebRTCService


@asynccontextmanager
async def lifespan(app: FastAPI):
    config.ensure_dirs()
    app.state.engine = MasterAudioEngine(db)
    app.state.hub = ws_mod.Hub()
    app.state.enc_manager = EncoderManager(db, app.state.engine)
    app.state.enc_manager.set_status_callback(
        lambda: app.state.hub.push({"type": "broadcast:stats",
                                    "data": app.state.enc_manager.stats_snapshot()}))
    app.state.webrtc = WebRTCService(app.state.engine)

    # background silence-analysis worker (never touches the 20 ms audio path)
    analysis_worker.set_notifier(
        lambda msg: app.state.hub.push({"type": "analysis:updated", "data": msg}))
    analysis_worker.set_resync(lambda: api.sync_engine_playlist(app.state.engine))
    analysis_worker.start()

    stop_event = asyncio.Event()
    pump_task = asyncio.create_task(ws_mod.pump(app.state.hub, app.state.engine,
                                                app.state.enc_manager, stop_event))
    db.log_event("Automation engine started" +
                 (" (simulation mode - FFmpeg not found)" if app.state.engine.simulation else ""))

    yield

    stop_event.set()
    pump_task.cancel()
    await app.state.webrtc.shutdown()
    app.state.enc_manager.shutdown()
    app.state.engine.shutdown()
    db.log_event("Automation engine stopped")


app = FastAPI(title="Broadcast Automation Control API", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Access control (Release 1.0.0).
#
# Layers, in evaluation order:
#   1. exempt paths        — /auth/state|login|onboard|set-password|logout, /health
#   2. duress              — while armed, everything answers 503 "Under Duress
#                            mode" unless the caller holds a System session
#                            (non-System sessions are invalid — authentication
#                            and session validation are disabled)
#   3. legacy machine token— settings `auth.required` + `auth.token`
#                            (blueprint item 6, keeps scripted clients alive)
#   4. session auth        — once the first account exists, /api/v1 needs a
#                            session (HttpOnly cookie or Bearer token)
#   5. capability map      — write routes require the role capability
#                            (automation/library/encoders/users/duress/...)
# Before the first account exists the API stays open (bootstrap mode): the
# onboarding flow is the very first thing the panel shows.
# ---------------------------------------------------------------------------
@app.middleware("http")
async def auth_hook(request: Request, call_next):
    path = request.url.path
    if request.method == "OPTIONS" or not path.startswith("/api/v1"):
        return await call_next(request)
    if path in auth_core.EXEMPT_PATHS:
        return await call_next(request)

    user, _tok = auth_core.identify(request)
    request.state.user = user

    # 2. duress — only System passes, everyone else (incl. anonymous) gets 503
    if auth_core.duress_blocks(auth_core.role_of(user) if user else None):
        return JSONResponse({"error": "Under Duress mode"}, status_code=503)

    # 3. legacy machine token (identical behaviour to the pre-1.0.0 hook)
    legacy = auth_core.legacy_token_state()
    if legacy.get("required"):
        has_legacy = (user == "legacy"
                      or auth_core.extract_bearer(request) == (legacy.get("token") or "__never__"))
        has_session = user is not None and user != "legacy"
        if not (has_legacy or has_session):
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        return await call_next(request)

    # before the first account exists the API stays fully open (bootstrap
    # mode): onboarding is the first thing the panel shows
    if not auth_core.users_exist():
        return await call_next(request)

    # 4. session auth once the users table is populated
    if user is None:
        return JSONResponse({"error": "Authentication required"}, status_code=401)

    # 5. capability map for write routes (+ users list, bootstrap, ...)
    cap = auth_core.capability_for(request.method, path)
    if cap and not auth_core.has_cap(auth_core.role_of(user), cap):
        return JSONResponse(
            {"error": f"This action requires the '{cap}' permission "
                      f"(your role: {auth_core.role_label(auth_core.role_of(user)) or 'anonymous'})"},
            status_code=403)
    return await call_next(request)


def ws_access_ok(websocket: WebSocket) -> bool:
    """/ws gate: session cookie, session/legacy token via ?token=, or the
    open bootstrap state before the first account exists."""
    if not auth_core.users_exist() and not auth_core.legacy_token_state().get("required"):
        return True
    token = websocket.query_params.get("token", "")
    if not token:
        for part in (websocket.headers.get("cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == auth_core.SESSION_COOKIE:
                token = v.strip()
                break
    if token:
        sess = auth_core.get_session(token)
        if sess:
            user = auth_core.get_user(sess["user_id"])
            if user and not auth_core.duress_blocks(user["role"]):
                return True
        legacy = auth_core.legacy_token_state()
        if legacy.get("required") and token == (legacy.get("token") or ""):
            return True
    return False


app.include_router(api.router)


# ---------------------------------------------------------------------------
# WebSocket realtime bus
# ---------------------------------------------------------------------------
@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    if not ws_access_ok(websocket):
        await websocket.close(code=4401)
        return
    hub: ws_mod.Hub = websocket.app.state.hub
    await hub.attach(websocket)  # accepts the socket and starts the sender task
    try:
        while True:
            # client -> server messages are ignored (heartbeat/pings only)
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        hub.detach(websocket)


# ---------------------------------------------------------------------------
# WebRTC signaling (WHIP / WHEP) — single POST SDP exchange
# ---------------------------------------------------------------------------
def _webrtc(request: Request) -> WebRTCService:
    return request.app.state.webrtc


@app.post("/api/v1/webrtc/{stream}/whep")
async def webrtc_whep(stream: str, request: Request):
    if stream != MONITOR_STREAM:
        raise HTTPException(404, "Unknown WHEP stream")
    service = _webrtc(request)
    if not service.available:
        raise HTTPException(503, "aiortc not installed - browser monitor unavailable")
    offer = (await request.body()).decode("utf-8", "replace")
    try:
        answer = await service.handle_whep(offer)
    except Exception as exc:
        raise HTTPException(500, f"WebRTC negotiation failed: {exc}")
    return Response(content=answer, media_type="application/sdp")


@app.post("/api/v1/webrtc/{stream}/whip")
async def webrtc_whip(stream: str, request: Request):
    if stream != MIC_STREAM:
        raise HTTPException(404, "Unknown WHIP stream")
    service = _webrtc(request)
    if not service.available:
        raise HTTPException(503, "aiortc not installed - live mic unavailable")
    offer = (await request.body()).decode("utf-8", "replace")
    try:
        answer = await service.handle_whip(offer)
    except Exception as exc:
        raise HTTPException(500, f"WebRTC negotiation failed: {exc}")
    return Response(content=answer, media_type="application/sdp")


@app.get("/api/v1/webrtc/status")
def webrtc_status(request: Request):
    service = _webrtc(request)
    return {
        "available": service.available,
        "monitor": service.monitor_connected(),
        "mic": service.mic_connected(),
    }


# ---------------------------------------------------------------------------
# Optional static hosting of the (patched) frontend
# ---------------------------------------------------------------------------
if config.STATIC_DIR.exists():
    app.mount("/ui", StaticFiles(directory=str(config.STATIC_DIR), html=True), name="ui")


@app.get("/")
def root():
    if config.STATIC_DIR.exists():
        return RedirectResponse("/ui/")
    return {"service": "Broadcast Automation Control API",
            "docs": "/docs", "api": "/api/v1/bootstrap", "ws": "/ws"}
