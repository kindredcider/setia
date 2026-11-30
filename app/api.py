"""Control API — every REST endpoint mapped to demo_argon4.html actions
(instruction.txt section 3, plus the small extras the UI needs)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from . import auth as auth_core
from . import config, media
from . import encoders as encoders_svc
from .analysis import worker as analysis_worker
from .db import CART_PAD_KEYS, db

router = APIRouter(prefix="/api/v1")

AUDIO_MODES = ("files", "folders")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def app_state(request: Request):
    st = request.app.state
    return st.engine, st.hub, st.enc_manager, st.webrtc


def tag_by_id(tags: list[dict], tag_id: Optional[int]) -> Optional[dict]:
    for t in tags:
        if t["id"] == tag_id:
            return t
    return None


def track_dict(row, tags: list[dict]) -> dict:
    """Shape consumed by the frontend (fileType = tag *name*, duration = MM:SS)."""
    tag = tag_by_id(tags, row["file_type_id"])
    d = float(row["duration_sec"] or 0)
    mm, ss = divmod(int(round(d)), 60)
    silence = json.loads(row["silence_points"]) if row["silence_points"] else []
    return {
        "uid": row["uid"],
        "libraryId": row["library_id"],
        "artist": row["artist"] or "",
        "title": row["title"] or "",
        "album": row["album"] or "",
        "year": row["year"] or "",
        "duration": f"{mm:02d}:{ss:02d}",
        "durationSec": round(d, 3),
        "fileType": tag["name"] if tag else None,
        "fileTypeId": row["file_type_id"],
        "comment": row["comment"] or "",
        "enabled": bool(row["enabled"]),
        "cueIntroRatio": row["cue_intro_ratio"],
        "cueHookRatio": row["cue_hook_ratio"],
        "cueOutroRatio": row["cue_outro_ratio"],
        "filePath": row["file_path"],
        # Release 1.0.0 — crossfade & mix configuration (NULL = inherit type profile)
        "fadeInSec": row["fade_in_sec"],
        "fadeOutSec": row["fade_out_sec"],
        "mixPointSec": row["mix_point_sec"],
        "triggerMixAtDb": row["trigger_mix_at_db"],
        "startFadeOutOnMix": row["start_fade_out_on_mix"],
        "overridePrevMixPoint": row["override_prev_mix_point"],
        # batch silence analysis (compact summary; full points via /tracks/{uid}/waveform)
        "silenceCount": len(silence),
        "analysisStatus": row["analysis_status"] or "pending",
    }


def track_ref(row, tags: list[dict]) -> dict:
    """Compact reference used by the audio engine / carts / metadata."""
    tag = tag_by_id(tags, row["file_type_id"])
    return {
        "uid": row["uid"],
        "file_path": row["file_path"],
        "duration_sec": float(row["duration_sec"] or 0),
        "amp_db": float(tag["amp_db"]) if tag else 0.0,
        "title": row["title"] or "",
        "artist": row["artist"] or "",
        "file_type_id": row["file_type_id"],
        # mix automation fields consumed by the engine (None = inherit type)
        "fade_in_sec": row["fade_in_sec"],
        "fade_out_sec": row["fade_out_sec"],
        "mix_point_sec": row["mix_point_sec"],
        "trigger_mix_at_db": row["trigger_mix_at_db"],
        "start_fade_out_on_mix": row["start_fade_out_on_mix"],
        "override_prev_mix_point": row["override_prev_mix_point"],
        "silence_points": json.loads(row["silence_points"]) if row["silence_points"] else [],
    }


def get_tags() -> list[dict]:
    return [dict(r) for r in db.query_all("SELECT * FROM file_type_tags ORDER BY id")]


def load_playlist() -> list[dict]:
    """Ordered engine playlist: [{uid, enabled, track: ref}]"""
    tags = get_tags()
    rows = db.query_all(
        "SELECT p.position, t.* FROM playlist_items p JOIN tracks t ON t.uid = p.track_uid "
        "WHERE p.tab_id=1 ORDER BY p.position"
    )
    return [{"uid": r["uid"], "enabled": bool(r["enabled"]), "track": track_ref(r, tags)} for r in rows]


def sync_engine_playlist(engine) -> None:
    engine.sync_playlist(load_playlist())


def sync_engine_carts(engine) -> None:
    tags = get_tags()
    pads = {}
    for row in db.query_all("SELECT * FROM cart_pads"):
        if row["track_uid"]:
            trow = db.query_one("SELECT * FROM tracks WHERE uid=?", (row["track_uid"],))
            pads[row["pad_key"]] = track_ref(trow, tags) if trow else None
        else:
            pads[row["pad_key"]] = None
    engine.sync_carts(pads)


def playlists_payload() -> list[dict]:
    tabs = db.get_setting("playlistTabs", [{"tabId": 1, "name": "Playlist 1"}])
    tags = get_tags()
    out = []
    for tab in tabs:
        rows = db.query_all(
            "SELECT p.id AS pid, p.position, t.* FROM playlist_items p JOIN tracks t ON t.uid=p.track_uid "
            "WHERE p.tab_id=? ORDER BY p.position", (tab["tabId"],))
        items = []
        for r in rows:
            d = track_dict(r, tags)
            d["itemId"] = r["pid"]
            d["position"] = r["position"]
            items.append(d)
        out.append({"tabId": tab["tabId"], "name": tab["name"], "items": items})
    return out


def playlist_stats() -> dict:
    rows = db.query_all(
        "SELECT t.duration_sec, t.enabled FROM playlist_items p JOIN tracks t ON t.uid=p.track_uid "
        "WHERE p.tab_id=1 ORDER BY p.position")
    total = sum(float(r["duration_sec"] or 0) for r in rows if r["enabled"])
    return {"items": len(rows), "totalSec": round(total, 3)}


def broadcast(request: Request, msg_type: str, data: Any) -> None:
    request.app.state.hub.push({"type": msg_type, "data": data})


def log_and_broadcast(request: Request, message: str, level: str = "info") -> None:
    db.log_event(message, level)
    broadcast(request, "eventlog:append", {"message": message, "level": level})


def libraries_payload() -> list[dict]:
    rows = db.query_all("SELECT * FROM libraries ORDER BY id")
    out = []
    for r in rows:
        count = db.query_one("SELECT COUNT(*) AS c FROM tracks WHERE library_id=?", (r["id"],))["c"]
        out.append({"id": r["id"], "name": r["name"], "slug": r["slug"], "trackCount": count})
    return out


def carts_payload() -> list[dict]:
    rows = db.query_all("SELECT * FROM cart_pads")
    out = []
    for r in rows:
        out.append({
            "padKey": r["pad_key"],
            "trackUid": r["track_uid"],
            "title": r["title"] or "",
            "color": r["color"] or "#2563eb",
            "durationSec": float(r["duration_sec"] or 0),
        })
    return out


def encoders_payload() -> list[dict]:
    rows = db.query_all("SELECT * FROM encoders ORDER BY idx")
    out = []
    for r in rows:
        d = dict(r)
        d["enabled"] = bool(d["enabled"])
        d["tls"] = bool(d["tls"])
        d["is_public"] = bool(d["is_public"])
        d["disable_metadata"] = bool(d["disable_metadata"])
        d["server"] = f"{d['host']}:{d['port']}{d['mount']}"
        # never leak the raw password to the browser list payload
        out.append({k: v for k, v in d.items() if k != "password"})
    return out


def eventlog_payload(limit: int = 50) -> list[dict]:
    return [{"ts": r["ts"], "level": r["level"], "message": r["message"]}
            for r in db.recent_events(limit)]


def merge_dict(base: dict, patch: dict) -> dict:
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            merge_dict(base[k], v)
        else:
            base[k] = v
    return base


# ---------------------------------------------------------------------------
# A. bootstrap, libraries, file browser, import, tracks
# ---------------------------------------------------------------------------
def broadcast_state(request: Request) -> None:
    """Push a fresh engine snapshot so deck cards / highlight / Coming-Up-Next
    stay in sync after the playlist underneath the playhead changed."""
    broadcast(request, "playout:state", request.app.state.engine.snapshot())


def tag_payload(t: dict) -> dict:
    """file_type_tags row -> API payload (profiles parsed from JSON)."""
    def _parse(raw):
        if not raw:
            return None
        try:
            v = json.loads(raw)
            return v if isinstance(v, dict) else None
        except ValueError:
            return None
    return {
        "id": t["id"], "name": t["name"], "identifier": t["identifier"],
        "bgColor": t["bg_color"], "textColor": t["text_color"],
        "textStyle": t["text_style"], "icon": t["icon"],
        "amp": t["amp_db"], "btitleMode": t["btitle_mode"],
        "customTitle": t["custom_title"],
        "mixProfile": _parse(t["mix_profile"]),
        "silenceProfile": _parse(t["silence_profile"]),
    }


@router.get("/bootstrap")
def bootstrap(request: Request):
    engine, _, _, webrtc = app_state(request)
    sync_engine_playlist(engine)
    sync_engine_carts(engine)
    tags = get_tags()
    settings = db.get_settings()
    # the legacy machine token is a System/IT secret: mask it for callers
    # without the settings_system capability (the shape stays identical)
    if not auth_core.has_cap(auth_core.role_of(getattr(request.state, "user", None)),
                             auth_core.CAP_SETTINGS_SYS):
        if "auth" in settings:
            settings["auth"] = {**settings["auth"],
                                "token": "••••" if settings["auth"].get("token") else ""}
    user = getattr(request.state, "user", None)
    if user is None:
        who = None
    elif user == "legacy":                    # machine-token sentinel
        who = "machine-token"
    else:
        who = user["username"]
    return {
        "libraries": libraries_payload(),
        "tracks": [track_dict(r, tags) for r in db.query_all("SELECT * FROM tracks ORDER BY uid")],
        "fileTypeTags": [tag_payload(t) for t in get_tags()],
        "playlists": playlists_payload(),
        "playlistStats": playlist_stats(),
        "carts": carts_payload(),
        "encoders": encoders_payload(),
        "settings": settings,
        "eventLog": eventlog_payload(),
        "transport": engine.snapshot(),
        "auth": {
            "username": who,
            "role": auth_core.role_of(user),
            "permissions": auth_core.permissions_payload(user),
            "duress": auth_core.duress_state(),
        },
        "capabilities": {
            "ffmpeg": config.has_ffmpeg(),
            "ffprobe": config.has_ffprobe(),
            "webrtc": webrtc.available,
            "simulation": engine.simulation,
            "silenceAnalysis": config.has_ffmpeg(),
        },
    }


@router.post("/libraries")
async def create_library(request: Request):
    body = await request.json()
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "Library name is required")
    if db.query_one("SELECT id FROM libraries WHERE name=?", (name,)):
        raise HTTPException(409, "Library already exists")
    slug = name.lower().strip().replace(" ", "-")
    cur = db.execute("INSERT INTO libraries(name, slug) VALUES(?,?)", (name, slug))
    log_and_broadcast(request, f"Library created: {name}")
    broadcast(request, "library:updated", {"libraries": libraries_payload()})
    return {"ok": True, "library": {"id": cur.lastrowid, "name": name, "slug": slug}}


@router.delete("/libraries/{library_id}")
async def delete_library(library_id: int, request: Request):
    row = db.query_one("SELECT * FROM libraries WHERE id=?", (library_id,))
    if not row:
        raise HTTPException(404, "Library not found")
    names = db.query_all("SELECT id FROM libraries")
    if len(names) <= 1:
        raise HTTPException(400, "Cannot delete the last remaining library")
    db.execute("DELETE FROM libraries WHERE id=?", (library_id,))
    sync_engine_playlist(request.app.state.engine)
    log_and_broadcast(request, f"Library deleted: {row['name']}")
    broadcast(request, "library:updated", {"libraries": libraries_payload()})
    broadcast(request, "playlist:updated", {"playlists": playlists_payload(), "stats": playlist_stats()})
    broadcast_state(request)
    return {"ok": True}


@router.get("/fs/browse")
def fs_browse(request: Request, path: str = "", mode: str = "files"):
    if mode not in AUDIO_MODES:
        raise HTTPException(400, "mode must be 'files' or 'folders'")
    try:
        return media.browse(config.MEDIA_ROOT, path, mode)
    except media.MediaError as exc:
        raise HTTPException(400, str(exc))


def probe_and_insert(library_id: int, files: list, file_type_id) -> tuple[list, list]:
    """ffprobe every file, build waveform peaks and insert as tracks.
    Returns (imported_track_dicts, skipped_reason_dicts)."""
    imported, skipped = [], []
    for f in files:
        try:
            info = media.probe_file(f)
        except media.MediaError as exc:
            skipped.append({"path": str(f), "file": f.name, "reason": str(exc)})
            continue
        uid = db.next_track_uid()
        db.execute(
            "INSERT INTO tracks(uid, library_id, file_path, artist, title, album, year, "
            "duration_sec, file_type_id, comment, enabled, waveform_peaks) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,1,?)",
            (uid, library_id, str(f),
             info["artist"] or "Unknown Artist", info["title"] or f.stem,
             info["album"], info["year"], info["duration_sec"],
             file_type_id, info["comment"],
             json.dumps(media.compute_peaks(f))),
        )
        row = db.query_one("SELECT * FROM tracks WHERE uid=?", (uid,))
        imported.append(track_dict(row, get_tags()))
    return imported, skipped


def finish_import(request: Request, lib_name: str, imported: list) -> None:
    """Shared post-import side effects: engine resync + realtime broadcasts +
    background silence analysis (off the playback path)."""
    sync_engine_playlist(request.app.state.engine)
    if imported:
        log_and_broadcast(request, f"Imported {len(imported)} file(s) into {lib_name}")
        broadcast(request, "library:updated", {"libraries": libraries_payload()})
        if config.has_ffmpeg():
            analysis_worker.enqueue([t["uid"] for t in imported])
        else:
            db.execute(
                "UPDATE tracks SET analysis_status='unavailable' WHERE uid IN (%s)"
                % ",".join("?" * len(imported)), [t["uid"] for t in imported])
    else:
        log_and_broadcast(request, "Import finished: no audio files found in selection", "warn")


@router.post("/libraries/{library_id}/import")
async def import_files(library_id: int, request: Request):
    body = await request.json()
    paths = body.get("paths") or []
    file_type_id = body.get("fileTypeId")
    if not isinstance(paths, list) or not paths:
        raise HTTPException(400, "paths[] is required")
    if not config.has_ffprobe():
        raise HTTPException(503, "ffprobe is not installed on the server")
    lib = db.query_one("SELECT * FROM libraries WHERE id=?", (library_id,))
    if not lib:
        raise HTTPException(404, "Library not found")

    try:
        files = media.collect_audio_files(paths)
    except media.MediaError as exc:
        raise HTTPException(400, str(exc))
    if not files:
        raise HTTPException(400, "No audio files found in the selected folder(s) — "
                                 "supported: " + ", ".join(sorted(config.AUDIO_EXTENSIONS)))

    imported, skipped = probe_and_insert(library_id, files, file_type_id)
    finish_import(request, lib["name"], imported)
    return {"ok": True, "imported": imported, "skipped": skipped}


@router.post("/libraries/{library_id}/upload")
async def upload_files(library_id: int, request: Request):
    """Upload audio files straight from the operator's computer into the
    library (multipart/form-data).  Optional `relPath` entries preserve
    sub-folder structure for folder uploads."""
    if not config.has_ffprobe():
        raise HTTPException(503, "ffprobe is not installed on the server")
    lib = db.query_one("SELECT * FROM libraries WHERE id=?", (library_id,))
    if not lib:
        raise HTTPException(404, "Library not found")

    form = await request.form()
    # multi_items() keeps EVERY part (a repeated "files" field would collapse
    # to its last value with form.values())
    uploads = [v for _, v in form.multi_items()
               if hasattr(v, "filename") and hasattr(v, "read")]
    if not uploads:
        raise HTTPException(400, "No files were uploaded — pick audio files first")

    rel_paths: dict[int, str] = {}
    for key, val in form.multi_items():
        if isinstance(val, str) and val.startswith("rel:"):
            # "rel:<index>|sub/dir/name.mp3" -> relative path for the i-th file
            try:
                idx_s, rel = val[4:].split("|", 1)
                rel_paths[int(idx_s)] = rel.replace("\\", "/")
            except ValueError:
                pass

    saved: list[Path] = []
    errors: list[dict] = []
    for i, uf in enumerate(uploads):
        name = Path(uf.filename or f"upload_{i}").name          # strip any client path
        rel = rel_paths.get(i, "")
        if rel and ".." not in Path(rel).parts:
            sub_name = Path(rel).name
            if sub_name:
                name = sub_name
        ext = Path(name).suffix.lower()
        if ext not in config.AUDIO_EXTENSIONS:
            errors.append({"file": name, "reason": f"Unsupported file type '{ext or '?'}' "
                                                  f"(allowed: {', '.join(sorted(config.AUDIO_EXTENSIONS))})"})
            continue
        sub = ""
        if rel and ".." not in Path(rel).parts:
            parent = Path(rel).parent
            if str(parent) not in ("", "."):
                sub = str(parent)
        try:
            dest_dir = media.safe_resolve(config.MEDIA_ROOT, str(Path("uploads") / sub))
        except media.MediaError:
            dest_dir = media.safe_resolve(config.MEDIA_ROOT, "uploads")
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / name
        stem, suffix = dest.stem, dest.suffix
        n = 1
        while dest.exists():
            dest = dest_dir / f"{stem}_{n}{suffix}"
            n += 1
        size = 0
        try:
            with dest.open("wb") as fh:
                while True:
                    chunk = await uf.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    fh.write(chunk)
        except Exception as exc:
            errors.append({"file": name, "reason": f"Write failed: {exc}"})
            continue
        if size == 0:
            dest.unlink(missing_ok=True)
            errors.append({"file": name, "reason": "Empty file"})
            continue
        saved.append(dest)

    file_type_id = form.get("fileTypeId") or None
    if isinstance(file_type_id, str):
        file_type_id = int(file_type_id) if file_type_id.isdigit() else None
    imported, skipped = probe_and_insert(library_id, saved, file_type_id)
    skipped = errors + skipped
    finish_import(request, lib["name"], imported)
    return {"ok": True, "imported": imported, "skipped": skipped}


@router.get("/tracks/{uid}/waveform")
def track_waveform(uid: str):
    row = db.query_one("SELECT uid, waveform_peaks, duration_sec, silence_points FROM tracks WHERE uid=?", (uid,))
    if not row:
        raise HTTPException(404, "Track not found")
    peaks = json.loads(row["waveform_peaks"]) if row["waveform_peaks"] else []
    silence = json.loads(row["silence_points"]) if row["silence_points"] else []
    return {"uid": row["uid"], "peaks": peaks, "durationSec": row["duration_sec"],
            "silencePoints": silence}


@router.patch("/tracks/{uid}")
async def patch_track(uid: str, request: Request):
    body = await request.json()
    row = db.query_one("SELECT * FROM tracks WHERE uid=?", (uid,))
    if not row:
        raise HTTPException(404, "Track not found")
    fields_db = {}    # snake_case SQL columns
    fields_out = {}   # camelCase, for engine live-sync + response
    col_map = {
        "enabled": "enabled", "artist": "artist", "title": "title", "album": "album",
        "year": "year", "comment": "comment", "fileTypeId": "file_type_id",
        "cueIntroRatio": "cue_intro_ratio", "cueHookRatio": "cue_hook_ratio",
        "cueOutroRatio": "cue_outro_ratio",
        # Release 1.0.0 — crossfade & mix config (None = inherit type profile)
        "fadeInSec": "fade_in_sec", "fadeOutSec": "fade_out_sec",
        "mixPointSec": "mix_point_sec", "triggerMixAtDb": "trigger_mix_at_db",
        "startFadeOutOnMix": "start_fade_out_on_mix",
        "overridePrevMixPoint": "override_prev_mix_point",
    }
    float_cols = {"fade_in_sec", "fade_out_sec", "mix_point_sec", "trigger_mix_at_db"}
    int_cols = {"start_fade_out_on_mix", "override_prev_mix_point"}
    if body.get("fileType"):
        tag = db.query_one("SELECT * FROM file_type_tags WHERE name=?", (body["fileType"],))
        if not tag:
            raise HTTPException(400, f"Unknown file type tag: {body['fileType']}")
        body["fileTypeId"] = tag["id"]
    for key, col in col_map.items():
        if key in body:
            val = body[key]
            if col == "enabled":
                val = 1 if val else 0
            elif col in float_cols and val is not None:
                try:
                    val = float(val)
                except (TypeError, ValueError):
                    raise HTTPException(400, f"{key} must be a number or null")
            elif col in int_cols and val is not None:
                val = 1 if val else 0
            fields_db[col] = val
            fields_out[key] = body[key]
    if fields_db:
        sets = ", ".join(f"{c}=?" for c in fields_db.keys())
        db.execute(f"UPDATE tracks SET {sets} WHERE uid=?", (*fields_db.values(), uid))
    engine = request.app.state.engine
    fresh = db.query_one("SELECT * FROM tracks WHERE uid=?", (uid,))
    # amp must come from the (possibly new) tag, not from the patch body
    tag = tag_by_id(get_tags(), fresh["file_type_id"])
    engine.sync_track_fields(uid, {
        "amp_db": float(tag["amp_db"]) if tag else 0.0,
        "title": fresh["title"],
        "artist": fresh["artist"],
        "file_type_id": fresh["file_type_id"],
        "fade_in_sec": fresh["fade_in_sec"], "fade_out_sec": fresh["fade_out_sec"],
        "mix_point_sec": fresh["mix_point_sec"], "trigger_mix_at_db": fresh["trigger_mix_at_db"],
        "start_fade_out_on_mix": fresh["start_fade_out_on_mix"],
        "override_prev_mix_point": fresh["override_prev_mix_point"],
        "silence_points": json.loads(fresh["silence_points"]) if fresh["silence_points"] else [],
    })
    sync_engine_playlist(engine)
    sync_engine_carts(engine)
    log_and_broadcast(request, f"Updated track metadata: {fresh['title']}")
    broadcast(request, "library:updated", {"libraries": libraries_payload()})
    broadcast(request, "playlist:updated", {"playlists": playlists_payload(), "stats": playlist_stats()})
    broadcast_state(request)
    return {"ok": True, "track": track_dict(fresh, get_tags())}


# ---------------------------------------------------------------------------
# Release 1.0.0 — batch checklist operations + silence (re-)analysis
# ---------------------------------------------------------------------------
BATCH_EDITABLE_COLS = {
    # Artist / Title / Year are intentionally NOT batch-editable (spec: they
    # identify the track) — Album + type + enabled are.
    "enabled": "enabled", "album": "album", "fileTypeId": "file_type_id",
}


@router.post("/tracks/batch")
async def batch_tracks(request: Request):
    """Batch enable/disable / file-type / album updates with in-flight
    playback protection (playing tracks are skipped unless excludeInFlight
    is false — solo edits stay available through the Track Tool)."""
    body = await request.json()
    uids = body.get("uids") or []
    patch = body.get("patch") or {}
    if not isinstance(uids, list) or not uids:
        raise HTTPException(400, "uids[] is required")
    if not isinstance(patch, dict) or not patch:
        raise HTTPException(400, "patch is required (enabled / album / fileTypeId)")
    for key in ("artist", "title", "year"):
        if key in patch:
            raise HTTPException(400, f"Batch '{key}' editing is disabled — use the Track Tool for solo edits")

    if patch.get("fileType"):
        tag = db.query_one("SELECT * FROM file_type_tags WHERE name=?", (patch["fileType"],))
        if not tag:
            raise HTTPException(400, f"Unknown file type tag: {patch['fileType']}")
        patch["fileTypeId"] = tag["id"]

    engine = request.app.state.engine
    exclude = body.get("excludeInFlight", True)
    in_flight = set(engine.active_uids()) if exclude else set()

    fields_db = {}
    for key, col in BATCH_EDITABLE_COLS.items():
        if key in patch:
            val = patch[key]
            if col == "enabled":
                val = 1 if val else 0
            fields_db[col] = val
    if not fields_db:
        raise HTTPException(400, "No editable fields in patch (allowed: enabled, album, fileTypeId)")
    sets = ", ".join(f"{c}=?" for c in fields_db.keys())

    updated, skipped = 0, []
    for uid in uids:
        row = db.query_one("SELECT uid, title FROM tracks WHERE uid=?", (uid,))
        if not row:
            skipped.append({"uid": uid, "reason": "Track not found"})
            continue
        if uid in in_flight:
            skipped.append({"uid": uid, "reason": "In-flight on air — edit solo via Track Tool"})
            continue
        db.execute(f"UPDATE tracks SET {sets} WHERE uid=?", (*fields_db.values(), uid))
        updated += 1

    if updated:
        sync_engine_playlist(engine)
        sync_engine_carts(engine)
    summary = f"Batch update: {updated} track(s) updated"
    if skipped:
        summary += f", {len(skipped)} skipped"
    log_and_broadcast(request, summary, "warn" if skipped and not updated else "info")
    broadcast(request, "library:updated", {"libraries": libraries_payload()})
    broadcast(request, "playlist:updated", {"playlists": playlists_payload(), "stats": playlist_stats()})
    broadcast_state(request)
    return {"ok": True, "updated": updated, "skipped": skipped,
            "inFlight": sorted(in_flight)}


@router.post("/tracks/analyze")
async def analyze_tracks_batch(request: Request):
    """Schedule silence analysis for several tracks (background worker)."""
    body = await request.json()
    uids = body.get("uids") or []
    if not isinstance(uids, list) or not uids:
        raise HTTPException(400, "uids[] is required")
    known = {r["uid"] for r in db.query_all("SELECT uid FROM tracks")}
    valid = [u for u in uids if u in known]
    missing = [u for u in uids if u not in known]
    if valid:
        db.execute(
            "UPDATE tracks SET analysis_status='pending' WHERE uid IN (%s)" % ",".join("?" * len(valid)),
            valid)
        queued = analysis_worker.enqueue(valid)
        log_and_broadcast(request, f"Queued silence analysis for {queued} track(s)")
        broadcast(request, "library:updated", {"libraries": libraries_payload()})
    return {"ok": True, "queued": len(valid), "missing": missing}


@router.post("/tracks/{uid}/analyze")
async def analyze_track(uid: str, request: Request):
    row = db.query_one("SELECT uid, title FROM tracks WHERE uid=?", (uid,))
    if not row:
        raise HTTPException(404, "Track not found")
    db.execute("UPDATE tracks SET analysis_status='pending' WHERE uid=?", (uid,))
    analysis_worker.enqueue([uid])
    log_and_broadcast(request, f"Queued silence analysis: {row['title']}")
    broadcast(request, "library:updated", {"libraries": libraries_payload()})
    return {"ok": True, "queued": 1}


@router.delete("/tracks/{uid}")
async def delete_track(uid: str, request: Request):
    row = db.query_one("SELECT * FROM tracks WHERE uid=?", (uid,))
    if not row:
        raise HTTPException(404, "Track not found")
    db.execute("DELETE FROM tracks WHERE uid=?", (uid,))
    sync_engine_playlist(request.app.state.engine)
    sync_engine_carts(request.app.state.engine)
    log_and_broadcast(request, f"Deleted track: {row['title']}")
    broadcast(request, "library:updated", {"libraries": libraries_payload()})
    broadcast(request, "playlist:updated", {"playlists": playlists_payload(), "stats": playlist_stats()})
    broadcast_state(request)
    return {"ok": True}


@router.post("/libraries/{library_id}/tracks")
async def duplicate_track_into(library_id: int, request: Request):
    """Medialib 'Paste' — clone a track record into a library (new uid)."""
    body = await request.json()
    src = db.query_one("SELECT * FROM tracks WHERE uid=?", (body.get("uid", ""),))
    if not src:
        raise HTTPException(404, "Source track not found")
    lib = db.query_one("SELECT id FROM libraries WHERE id=?", (library_id,))
    if not lib:
        raise HTTPException(404, "Library not found")
    uid = db.next_track_uid()
    db.execute(
        "INSERT INTO tracks(uid, library_id, file_path, artist, title, album, year, duration_sec, "
        "file_type_id, comment, enabled, cue_intro_ratio, cue_hook_ratio, cue_outro_ratio, waveform_peaks, "
        "fade_in_sec, fade_out_sec, mix_point_sec, trigger_mix_at_db, start_fade_out_on_mix, "
        "override_prev_mix_point, silence_points, analysis_status) "
        "SELECT ?,?,?,?,?,?,?,?,?,?,enabled,cue_intro_ratio,cue_hook_ratio,cue_outro_ratio,waveform_peaks, "
        "fade_in_sec,fade_out_sec,mix_point_sec,trigger_mix_at_db,start_fade_out_on_mix, "
        "override_prev_mix_point,silence_points,analysis_status FROM tracks WHERE uid=?",
        (uid, library_id, src["file_path"], src["artist"], src["title"], src["album"], src["year"],
         src["duration_sec"], src["file_type_id"], src["comment"], src["uid"]),
    )
    broadcast(request, "library:updated", {"libraries": libraries_payload()})
    fresh = db.query_one("SELECT * FROM tracks WHERE uid=?", (uid,))
    return {"ok": True, "track": track_dict(fresh, get_tags())}


@router.delete("/libraries/{library_id}/tracks")
async def delete_all_tracks(library_id: int, request: Request):
    n = db.query_one("SELECT COUNT(*) AS c FROM tracks WHERE library_id=?", (library_id,))["c"]
    db.execute("DELETE FROM tracks WHERE library_id=?", (library_id,))
    sync_engine_playlist(request.app.state.engine)
    sync_engine_carts(request.app.state.engine)
    log_and_broadcast(request, f"Deleted all {n} track(s) in library #{library_id}", "warn")
    broadcast(request, "library:updated", {"libraries": libraries_payload()})
    broadcast(request, "playlist:updated", {"playlists": playlists_payload(), "stats": playlist_stats()})
    broadcast_state(request)
    return {"ok": True, "deleted": n}


# ---------------------------------------------------------------------------
# B. Track Tool in-flight stream (HTTP 206 partial content)
# ---------------------------------------------------------------------------
@router.get("/automation/stream/{uid}")
def automation_stream(uid: str, request: Request):
    uid, _, _ext = uid.partition(".")
    row = db.query_one("SELECT * FROM tracks WHERE uid=?", (uid,))
    if not row:
        raise HTTPException(404, "Track not found")
    path = media.safe_resolve(config.MEDIA_ROOT, row["file_path"])
    size = path.stat().st_size
    ctype = media.CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")
    range_header = request.headers.get("range")

    if range_header:
        rng = media.parse_range(range_header, size)
        if rng is None:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        start, end = rng
        headers = {
            "Content-Range": f"bytes {start}-{end}/{size}",
            "Accept-Ranges": "bytes",
            "Content-Length": str(end - start + 1),
            "Cache-Control": "no-store",
        }
        return StreamingResponse(media.iter_file(path, start, end), status_code=206,
                                 media_type=ctype, headers=headers)
    headers = {"Accept-Ranges": "bytes", "Content-Length": str(size), "Cache-Control": "no-store"}
    return StreamingResponse(media.iter_file(path, 0, size - 1), media_type=ctype, headers=headers)


# ---------------------------------------------------------------------------
# C. playlists, transport, cart wall
# ---------------------------------------------------------------------------
def _insert_playlist_item(request: Request, tab_id: int, uid: str, index: Optional[int]) -> int:
    trow = db.query_one("SELECT * FROM tracks WHERE uid=?", (uid,))
    if not trow:
        raise HTTPException(404, "Track not found")
    if not trow["enabled"]:
        raise HTTPException(409, "Disabled tracks cannot be added to the playlist")
    positions = [r["position"] for r in db.query_all(
        "SELECT position FROM playlist_items WHERE tab_id=? ORDER BY position", (tab_id,))]
    max_pos = positions[-1] if positions else -1
    if index is None or index < 0 or index > len(positions):
        pos = max_pos + 1
    else:
        pos = index
        db.execute("UPDATE playlist_items SET position = position + 1 WHERE tab_id=? AND position>=?", (tab_id, pos))
    cur = db.execute("INSERT INTO playlist_items(tab_id, position, track_uid) VALUES(?,?,?)", (tab_id, pos, uid))
    return cur.lastrowid


@router.post("/playlists/{tab_id}/items")
async def add_playlist_item(tab_id: int, request: Request):
    body = await request.json()
    uid = body.get("uid")
    if not uid:
        raise HTTPException(400, "uid is required")
    index = body.get("insertAtIndex")
    _insert_playlist_item(request, tab_id, uid, index)
    engine = request.app.state.engine
    sync_engine_playlist(engine)
    row = db.query_one("SELECT * FROM tracks WHERE uid=?", (uid,))
    log_and_broadcast(request, f"Added to Playlist: {row['artist']} - {row['title']}")
    broadcast(request, "playlist:updated", {"playlists": playlists_payload(), "stats": playlist_stats()})
    broadcast_state(request)
    return {"ok": True, "stats": playlist_stats()}


@router.delete("/playlists/{tab_id}/items/{index}")
async def delete_playlist_item(tab_id: int, index: int, request: Request):
    row = db.query_one(
        "SELECT p.id, t.title FROM playlist_items p JOIN tracks t ON t.uid=p.track_uid "
        "WHERE p.tab_id=? AND p.position=?", (tab_id, index))
    if not row:
        raise HTTPException(404, "Playlist item not found")
    db.execute("DELETE FROM playlist_items WHERE id=?", (row["id"],))
    db.execute("UPDATE playlist_items SET position=position-1 WHERE tab_id=? AND position>?", (tab_id, index))
    engine = request.app.state.engine
    sync_engine_playlist(engine)
    log_and_broadcast(request, f"Removed from Playlist: {row['title']}")
    broadcast(request, "playlist:updated", {"playlists": playlists_payload(), "stats": playlist_stats()})
    broadcast_state(request)
    return {"ok": True}


@router.delete("/playlists/{tab_id}/items")
async def clear_playlist(tab_id: int, request: Request):
    db.execute("DELETE FROM playlist_items WHERE tab_id=?", (tab_id,))
    engine = request.app.state.engine
    sync_engine_playlist(engine)
    log_and_broadcast(request, "Cleared all tracks from Playlist")
    broadcast(request, "playlist:updated", {"playlists": playlists_payload(), "stats": playlist_stats()})
    broadcast_state(request)
    return {"ok": True}


@router.patch("/playlists/{tab_id}/items/{index}")
async def move_playlist_item(tab_id: int, index: int, request: Request):
    """Cut & paste within the playlist (insertAtIndex semantics)."""
    body = await request.json()
    target = body.get("insertAtIndex")
    if target is None:
        raise HTTPException(400, "insertAtIndex is required")
    count = db.query_one("SELECT COUNT(*) AS c FROM playlist_items WHERE tab_id=?", (tab_id,))["c"]
    if index < 0 or index >= count:
        raise HTTPException(404, "Playlist item not found")
    target = max(0, min(target, count - 1))
    row = db.query_one("SELECT id FROM playlist_items WHERE tab_id=? AND position=?", (tab_id, index))
    if not row:
        raise HTTPException(404, "Playlist item not found")
    if target < index:
        db.execute("UPDATE playlist_items SET position=position+1 WHERE tab_id=? AND position>=? AND position<?",
                   (tab_id, target, index))
    elif target > index:
        db.execute("UPDATE playlist_items SET position=position-1 WHERE tab_id=? AND position>? AND position<=?",
                   (tab_id, index, target))
    db.execute("UPDATE playlist_items SET position=? WHERE id=?", (target, row["id"]))
    sync_engine_playlist(request.app.state.engine)
    broadcast(request, "playlist:updated", {"playlists": playlists_payload(), "stats": playlist_stats()})
    broadcast_state(request)
    return {"ok": True}


@router.post("/playlists")
async def create_playlist_tab(request: Request):
    tabs = db.get_setting("playlistTabs", [{"tabId": 1, "name": "Playlist 1"}])
    next_id = max(t["tabId"] for t in tabs) + 1
    tabs.append({"tabId": next_id, "name": f"Playlist {next_id}"})
    db.put_setting("playlistTabs", tabs)
    return {"ok": True, "playlists": playlists_payload()}


@router.get("/transport/state")
def transport_state(request: Request):
    return request.app.state.engine.snapshot()


@router.post("/transport/play")
async def transport_play(request: Request):
    body = await request.json() if request.headers.get("content-length") not in ("", "0", None) else {}
    result = request.app.state.engine.play(body.get("index"))
    if not result.get("ok"):
        return result
    broadcast(request, "playout:state", result["state"])
    return result


@router.post("/transport/pause")
async def transport_pause(request: Request):
    result = request.app.state.engine.pause()
    broadcast(request, "playout:state", result["state"])
    return result


@router.post("/transport/stop")
async def transport_stop(request: Request):
    result = request.app.state.engine.stop()
    broadcast(request, "playout:state", result["state"])
    return result


@router.post("/transport/next")
async def transport_next(request: Request):
    result = request.app.state.engine.next()
    broadcast(request, "playout:state", result["state"])
    return result


@router.post("/transport/prev")
async def transport_prev(request: Request):
    result = request.app.state.engine.prev()
    broadcast(request, "playout:state", result["state"])
    return result


@router.post("/transport/volume")
async def transport_volume(request: Request):
    body = await request.json()
    try:
        result = request.app.state.engine.set_volume(float(body.get("volume", 1.0)))
    except (TypeError, ValueError):
        raise HTTPException(400, "volume must be a number 0..1")
    return result


# ---------------------------------------------------------------------------
# Cart wall
# ---------------------------------------------------------------------------
@router.patch("/carts/{pad_key}")
async def assign_cart(pad_key: str, request: Request):
    body = await request.json()
    if pad_key not in CART_PAD_KEYS:
        raise HTTPException(400, f"Unknown pad key: {pad_key}")
    uid = body.get("trackUid")
    title, dur = "", 0.0
    if uid:
        trow = db.query_one("SELECT * FROM tracks WHERE uid=?", (uid,))
        if not trow:
            raise HTTPException(404, "Track not found")
        title = trow["title"]
        dur = float(trow["duration_sec"] or 0)
    db.execute("UPDATE cart_pads SET track_uid=?, title=?, duration_sec=? WHERE pad_key=?",
               (uid, title, dur, pad_key))
    sync_engine_carts(request.app.state.engine)
    return {"ok": True, "carts": carts_payload()}


@router.post("/carts/{pad_key}/trigger")
async def trigger_cart(pad_key: str, request: Request):
    pad = db.query_one("SELECT * FROM cart_pads WHERE pad_key=?", (pad_key,))
    if not pad or not pad["track_uid"]:
        raise HTTPException(409, f"Cart pad {pad_key} has no track assigned")
    trow = db.query_one("SELECT * FROM tracks WHERE uid=?", (pad["track_uid"],))
    if not trow:
        raise HTTPException(409, "Assigned track no longer exists")
    ref = track_ref(trow, get_tags())
    result = request.app.state.engine.trigger_cart(pad_key, ref)
    return result


@router.post("/carts/{pad_key}/stop")
async def stop_cart(pad_key: str, request: Request):
    return request.app.state.engine.stop_cart(pad_key)


@router.post("/carts/stop-all")
async def stop_all_carts(request: Request):
    return request.app.state.engine.stop_all_carts()


# ---------------------------------------------------------------------------
# D. settings, file types, encoders
# ---------------------------------------------------------------------------
@router.get("/file-types")
def list_file_types():
    return [tag_payload(t) for t in get_tags()]


def _json_profile(value) -> Optional[str]:
    """Validate + serialize a mix/silence profile payload (None clears it)."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise HTTPException(400, "Profile must be an object or null")
    return json.dumps(value)


@router.post("/file-types")
async def create_file_type(request: Request):
    body = await request.json()
    name = (body.get("name") or "").strip() or "New Tag"
    base = name
    n = 1
    while db.query_one("SELECT id FROM file_type_tags WHERE name=?", (name,)):
        n += 1
        name = f"{base} {n}"
    identifier = body.get("identifier") or f"CUSTOM_{n}"
    cur = db.execute(
        "INSERT INTO file_type_tags(name, identifier, bg_color, text_color, text_style, icon, amp_db, "
        "btitle_mode, custom_title, mix_profile, silence_profile) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (name, identifier, body.get("bgColor", "#1e293b"), body.get("textColor", "#38bdf8"),
         body.get("textStyle", "bold"), body.get("icon", "bolt"), float(body.get("amp", 0) or 0),
         body.get("btitleMode", "track"), body.get("customTitle", ""),
         _json_profile(body.get("mixProfile")), _json_profile(body.get("silenceProfile"))),
    )
    request.app.state.engine.sync_type_profiles()
    log_and_broadcast(request, f"File type tag created: {name}")
    broadcast(request, "library:updated", {"libraries": libraries_payload()})
    return {"ok": True, "id": cur.lastrowid, "name": name}


@router.patch("/file-types/{tag_id}")
async def patch_file_type(tag_id: int, request: Request):
    body = await request.json()
    row = db.query_one("SELECT * FROM file_type_tags WHERE id=?", (tag_id,))
    if not row:
        raise HTTPException(404, "File type tag not found")
    col_map = {
        "name": "name", "identifier": "identifier", "bgColor": "bg_color",
        "textColor": "text_color", "textStyle": "text_style", "icon": "icon",
        "amp": "amp_db", "btitleMode": "btitle_mode", "customTitle": "custom_title",
    }
    fields = {}
    for key, col in col_map.items():
        if key in body:
            val = body[key]
            if col == "amp_db":
                val = float(val or 0)
            fields[col] = val
    if "mixProfile" in body:
        fields["mix_profile"] = _json_profile(body["mixProfile"])
    if "silenceProfile" in body:
        fields["silence_profile"] = _json_profile(body["silenceProfile"])
    if fields:
        sets = ", ".join(f"{c}=?" for c in fields.keys())
        db.execute(f"UPDATE file_type_tags SET {sets} WHERE id=?", (*fields.values(), tag_id))
    engine = request.app.state.engine
    engine.sync_type_profiles()
    sync_engine_playlist(engine)
    sync_engine_carts(engine)
    broadcast(request, "library:updated", {"libraries": libraries_payload()})
    broadcast(request, "playlist:updated", {"playlists": playlists_payload(), "stats": playlist_stats()})
    broadcast_state(request)
    return {"ok": True}


@router.delete("/file-types/{tag_id}")
async def delete_file_type(tag_id: int, request: Request):
    row = db.query_one("SELECT * FROM file_type_tags WHERE id=?", (tag_id,))
    if not row:
        raise HTTPException(404, "File type tag not found")
    remaining = db.query_one(
        "SELECT id FROM file_type_tags WHERE id != ? ORDER BY id LIMIT 1", (tag_id,))
    if remaining is None:
        raise HTTPException(400, "At least one file type tag must exist")
    db.execute("UPDATE tracks SET file_type_id=? WHERE file_type_id=?", (remaining["id"], tag_id))
    db.execute("DELETE FROM file_type_tags WHERE id=?", (tag_id,))
    engine = request.app.state.engine
    engine.sync_type_profiles()
    sync_engine_playlist(engine)
    sync_engine_carts(engine)
    log_and_broadcast(request, f"File type tag deleted: {row['name']}")
    broadcast(request, "library:updated", {"libraries": libraries_payload()})
    broadcast(request, "playlist:updated", {"playlists": playlists_payload(), "stats": playlist_stats()})
    return {"ok": True}


@router.put("/settings")
async def put_settings(request: Request):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "Settings body must be an object")
    # the auth block (machine token) is a sensitive System/IT route: only the
    # System role may touch it once accounts exist.  In bootstrap mode (no
    # users yet) the pre-1.0.0 behaviour is kept so headless setups still
    # work.  Duress is managed exclusively via /duress.
    if "auth" in body and auth_core.users_exist():
        if not auth_core.has_cap(auth_core.role_of(getattr(request.state, "user", None)),
                                 auth_core.CAP_SETTINGS_SYS):
            raise HTTPException(403, "Auth settings are restricted to the System role")
    if "duress" in body:
        raise HTTPException(400, "Duress is managed via POST /api/v1/duress")
    current = db.get_settings()
    for key, value in body.items():
        if key not in current:
            current[key] = value
        elif isinstance(value, dict) and isinstance(current[key], dict):
            merge_dict(current[key], value)
        else:
            current[key] = value
    for key, value in current.items():
        db.put_setting(key, value)
    request.app.state.engine.sync_settings(db.get_settings())
    request.app.state.enc_manager.reload()
    log_and_broadcast(request, "Configuration saved")
    broadcast(request, "settings:updated", {"settings": db.get_settings()})
    return {"ok": True, "settings": db.get_settings()}


def _apply_server_field(body: dict) -> None:
    """The UI form has one `Server` input ('21.20.32.12:8000/live.aac')."""
    server = body.get("server")
    if server and (not body.get("host")):
        host, port, mount = media_parse_server(server)
        body["host"], body["port"], body["mount"] = host, port, mount


def media_parse_server(server: str):
    from .encoders import parse_server_field
    return parse_server_field(server)


@router.post("/encoders")
async def create_encoder(request: Request):
    body = await request.json()
    _apply_server_field(body)
    idx = db.next_encoder_idx()
    server_type = str(body.get("server_type", "icecast") or "icecast").lower()
    if server_type not in encoders_svc.SERVER_TYPES:
        server_type = "icecast"
    db.execute(
        "INSERT INTO encoders(idx, name, enabled, host, port, mount, tls, password, is_public, "
        "reconnect_sec, sample_rate, codec, bitrate_kbps, channels, disable_metadata, server_type, status) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (idx, body.get("name", f"New Icecast Encoder #{idx}"), 1 if body.get("enabled") else 0,
         body.get("host", ""), int(body.get("port", 8000)), body.get("mount", "/stream"),
         1 if body.get("tls") else 0, body.get("password", ""), 1 if body.get("is_public") else 0,
         int(body.get("reconnect_sec", 5) or 5), str(body.get("sample_rate", "44.1")),
         body.get("codec", "MP3"), int(body.get("bitrate_kbps", 128) or 128),
         body.get("channels", "Stereo"), 1 if body.get("disable_metadata") else 0,
         server_type, "disabled"),
    )
    request.app.state.enc_manager.reload()
    log_and_broadcast(request, f"Encoder #{idx} created ({server_type})")
    return {"ok": True, "idx": idx, "encoders": encoders_payload()}


@router.patch("/encoders/{idx}")
async def patch_encoder(idx: int, request: Request):
    body = await request.json()
    row = db.query_one("SELECT * FROM encoders WHERE idx=?", (idx,))
    if not row:
        raise HTTPException(404, "Encoder not found")
    body = dict(body)
    _apply_server_field(body)
    col_map = {
        "name": "name", "enabled": "enabled", "host": "host", "port": "port",
        "mount": "mount", "tls": "tls", "password": "password", "is_public": "is_public",
        "reconnect_sec": "reconnect_sec", "sample_rate": "sample_rate", "codec": "codec",
        "bitrate_kbps": "bitrate_kbps", "channels": "channels",
        "disable_metadata": "disable_metadata", "server_type": "server_type",
    }
    fields = {}
    for key, col in col_map.items():
        if key in body:
            val = body[key]
            if col in ("enabled", "tls", "is_public", "disable_metadata"):
                val = 1 if val else 0
            elif col in ("port", "reconnect_sec", "bitrate_kbps"):
                val = int(val or 0)
            elif col == "server_type":
                val = str(val or "icecast").lower()
                if val not in encoders_svc.SERVER_TYPES:
                    val = "icecast"
            fields[col] = val
    if fields:
        sets = ", ".join(f"{c}=?" for c in fields.keys())
        db.execute(f"UPDATE encoders SET {sets} WHERE idx=?", (*fields.values(), idx))
    request.app.state.enc_manager.reload()
    return {"ok": True, "encoders": encoders_payload()}


@router.delete("/encoders/{idx}")
async def delete_encoder(idx: int, request: Request):
    row = db.query_one("SELECT * FROM encoders WHERE idx=?", (idx,))
    if not row:
        raise HTTPException(404, "Encoder not found")
    db.execute("DELETE FROM encoders WHERE idx=?", (idx,))
    request.app.state.enc_manager.reload()
    log_and_broadcast(request, f"Encoder #{idx} deleted")
    return {"ok": True, "encoders": encoders_payload()}


@router.post("/encoders/{idx}/restart")
async def restart_encoder(idx: int, request: Request):
    result = request.app.state.enc_manager.restart(idx)
    return result


@router.post("/encoders/{idx}/connect")
async def connect_encoder(idx: int, request: Request):
    """Enable + start streaming now (the enablement button's Connect action)."""
    result = request.app.state.enc_manager.connect(idx)
    if result.get("ok"):
        log_and_broadcast(request, f"Encoder #{idx} connect requested")
    return result


@router.post("/encoders/{idx}/disconnect")
async def disconnect_encoder(idx: int, request: Request):
    """Disable + tear the live connection down immediately (abort socket +
    kill FFmpeg) — a disabled encoder must never keep streaming."""
    result = request.app.state.enc_manager.disconnect(idx)
    if result.get("ok"):
        log_and_broadcast(request, f"Encoder #{idx} disconnected and disabled")
    return result


@router.post("/broadcast/onair")
async def broadcast_onair(request: Request):
    body = await request.json()
    enabled = bool(body.get("enabled", True))
    settings = db.get_settings()
    settings.setdefault("broadcast", {})["masterEnabled"] = enabled
    db.put_setting("broadcast", settings["broadcast"])
    request.app.state.engine.sync_settings(db.get_settings())
    request.app.state.enc_manager.reload()
    log_and_broadcast(request, f"Master broadcast {'enabled' if enabled else 'disabled'}")
    return {"ok": True, "masterEnabled": enabled}


@router.get("/broadcast/stats")
def broadcast_stats(request: Request):
    return request.app.state.enc_manager.stats_snapshot()


@router.get("/health")
def health(request: Request):
    engine, hub, enc_manager, webrtc = app_state(request)
    return {
        "ok": True,
        "wsClients": hub.client_count(),
        "simulation": engine.simulation,
        "webrtc": webrtc.available,
        "micActive": webrtc.mic_connected(),
        "monitorActive": webrtc.monitor_connected(),
        "transport": engine.status,
    }


# ---------------------------------------------------------------------------
# F. access control (Release 1.0.0): onboarding, login, users, duress
# ---------------------------------------------------------------------------
def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        auth_core.SESSION_COOKIE, token,
        max_age=auth_core.SESSION_TTL_DAYS * 86400,
        httponly=True, samesite="lax", path="/",
    )


def _login_response(request: Request, user) -> JSONResponse:
    token, expires = auth_core.create_session(user["id"])
    auth_core.update_last_login(user["id"])
    payload = {
        "ok": True,
        "token": token,             # Bearer fallback (file:// clients / scripts)
        "expiresAt": expires,
        "user": auth_core.user_payload(user),
        "permissions": auth_core.permissions_payload(user),
    }
    response = JSONResponse(payload)
    _set_session_cookie(response, token)
    db.log_event(f"User '{user['username']}' signed in ({auth_core.role_label(user['role'])})")
    return response


@router.get("/auth/state")
def auth_state(request: Request):
    """Public pre-flight for the panel: decides between onboarding, the login
    page and the panel itself.  Always reachable (exempt from auth)."""
    user, _tok = auth_core.identify(request)
    onboard_required = not auth_core.users_exist()
    duress = auth_core.duress_state()
    if onboard_required:
        return {
            "onboardingRequired": True,
            "authenticated": False,
            "duress": duress,
            "user": None,
            "permissions": None,
        }
    if user is None or user == "legacy":
        return {
            "onboardingRequired": False,
            "authenticated": False,
            "duress": duress,
            "user": None,
            "permissions": None,
        }
    return {
        "onboardingRequired": False,
        "authenticated": True,
        "duress": duress,
        "user": auth_core.user_payload(user),
        "permissions": auth_core.permissions_payload(user),
    }


@router.post("/auth/onboard")
async def auth_onboard(request: Request):
    """First run: creates the initial System account when no user exists yet
    (System is the default when the users record isn't populated)."""
    if auth_core.users_exist():
        raise HTTPException(409, "Setup already completed — sign in instead")
    body = await request.json()
    username = (body.get("username") or "").strip()
    email = (body.get("email") or "").strip()
    password = body.get("password") or ""
    if email and "@" not in email:
        raise HTTPException(400, "Email address is not valid")
    err = auth_core.validate_password(password)
    if err:
        raise HTTPException(400, err)
    if password != (body.get("confirm") or password):
        raise HTTPException(400, "Passwords do not match")
    try:
        user = auth_core.create_user(username, auth_core.ROLE_SYSTEM, email=email,
                                     password=password)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    row = auth_core.get_user_by_name(username)
    db.log_event(f"System onboarded: initial account '{username}' created (System role)")
    return _login_response(request, row)


@router.post("/auth/login")
async def auth_login(request: Request):
    if not auth_core.users_exist():
        raise HTTPException(409, "onboarding_required")
    body = await request.json()
    user, err = auth_core.verify_login(body.get("username") or "", body.get("password") or "")
    if user is None:
        # uniform rejection — never leak which usernames exist
        raise HTTPException(401, "Invalid username or password")
    if auth_core.duress_blocks(user["role"]):
        raise HTTPException(503, "Under Duress mode")
    return _login_response(request, user)


@router.post("/auth/set-password")
async def auth_set_password(request: Request):
    """'Set a password' on the login page: finishes enrollment for accounts
    provisioned from the CLI (username + one-time enrollment code)."""
    body = await request.json()
    ok, err = auth_core.set_password_via_enrollment(
        body.get("username") or "", body.get("enrollCode") or "", body.get("password") or "")
    if not ok:
        raise HTTPException(400, err or "Could not set the password")
    username = (body.get("username") or "").strip()
    db.log_event(f"Password set via enrollment for user '{username}'")
    return {"ok": True, "message": "Password set — you can sign in now"}


@router.post("/auth/logout")
async def auth_logout(request: Request):
    token = auth_core.extract_session_token(request)
    if token:
        auth_core.revoke_session(token)
    response = JSONResponse({"ok": True})
    response.delete_cookie(auth_core.SESSION_COOKIE, path="/")
    return response


@router.post("/auth/change-password")
async def auth_change_password(request: Request):
    user = getattr(request.state, "user", None)
    if user is None or user == "legacy":
        raise HTTPException(401, "Authentication required")
    body = await request.json()
    if user["password_hash"] and not auth_core.verify_secret(
            body.get("currentPassword") or "", user["password_hash"]):
        raise HTTPException(403, "Current password is incorrect")
    err = auth_core.validate_password(body.get("newPassword") or "")
    if err:
        raise HTTPException(400, err)
    auth_core.set_password(user["id"], body["newPassword"])
    db.log_event(f"User '{user['username']}' changed their password")
    return {"ok": True}


def _require_users_manage(request: Request, target_role: Optional[str] = None) -> Any:
    """users_manage capability + escalation ceiling enforcement."""
    if not auth_core.users_exist():
        raise HTTPException(409, "onboarding_required")
    user = getattr(request.state, "user", None)
    role = auth_core.role_of(user)
    if not auth_core.has_cap(role, auth_core.CAP_USERS_MANAGE):
        raise HTTPException(403, "User management requires a higher role")
    if target_role and not auth_core.can_assign(role, target_role):
        raise HTTPException(403,
                            f"Your role ({auth_core.role_label(role)}) may not assign "
                            f"the {auth_core.role_label(target_role)} role")
    return user


def _may_touch(request: Request, target: Any) -> None:
    """A manager may only edit accounts within (or below) their own ceiling —
    e.g. a Broadcast Engineer cannot modify another Broadcast Engineer or a
    System account."""
    user = getattr(request.state, "user", None)
    role = auth_core.role_of(user)
    if role == auth_core.ROLE_SYSTEM:
        return
    ceiling = auth_core.ROLE_MAX_ASSIGNABLE.get(role)
    if ceiling is None:
        raise HTTPException(403, "User management requires a higher role")
    if auth_core.ROLE_ORDER.index(target["role"]) > auth_core.ROLE_ORDER.index(ceiling):
        raise HTTPException(403, "You may not manage accounts at or above your ceiling")


def _guard_last_system(target, new_role: Optional[str] = None, deleting: bool = False) -> None:
    """Never lock the station out: at least one System account must survive."""
    if target["role"] != auth_core.ROLE_SYSTEM:
        return
    demoted = (not deleting) and new_role and new_role != auth_core.ROLE_SYSTEM
    if demoted or deleting:
        others = db.query_one("SELECT COUNT(*) AS c FROM users WHERE role=? AND id != ?",
                              (auth_core.ROLE_SYSTEM, target["id"]))["c"]
        if others == 0:
            raise HTTPException(400, "At least one System account must remain")


@router.get("/users")
def list_users(request: Request):
    rows = db.query_all("SELECT * FROM users ORDER BY id")
    return {"users": [auth_core.user_payload(r) for r in rows]}


@router.post("/users")
async def create_user(request: Request):
    body = await request.json()
    role = auth_core.normalize_role(body.get("role") or auth_core.ROLE_NONE)
    _require_users_manage(request, target_role=role)
    try:
        created = auth_core.create_user(
            body.get("username") or "", role,
            email=body.get("email") or "",           # no password -> enrollment code
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    actor = getattr(request.state, "user", None)
    actor_name = "machine-token" if actor == "legacy" else (actor["username"] if actor else "?")
    db.log_event(f"User '{created['username']}' created with role "
                 f"{auth_core.role_label(role)} by {actor_name}")
    return {"ok": True, "user": created, "enrollmentCode": created.pop("enrollmentCode", None)}


@router.patch("/users/{user_id}")
async def patch_user(user_id: int, request: Request):
    target = auth_core.get_user(user_id)
    if not target:
        raise HTTPException(404, "User not found")
    body = await request.json()
    actor = getattr(request.state, "user", None)
    is_self = actor not in (None, "legacy") and actor["id"] == target["id"]
    # editing someone else's account requires the ceiling; editing your own
    # email is always allowed (role changes still need users_manage below)
    if not is_self and actor != "legacy":
        _require_users_manage(request)
        _may_touch(request, target)

    new_role = None
    if "role" in body:
        new_role = auth_core.normalize_role(body["role"])
        _require_users_manage(request, target_role=new_role)
        if is_self and new_role != target["role"]:
            raise HTTPException(400, "You cannot change your own role")
        _guard_last_system(target, new_role=new_role)

    fields: dict[str, Any] = {}
    if new_role is not None and new_role != target["role"]:
        fields["role"] = new_role
    if "email" in body:
        email = (body["email"] or "").strip()
        if email and "@" not in email:
            raise HTTPException(400, "Email address is not valid")
        fields["email"] = email
    if fields:
        sets = ", ".join(f"{c}=?" for c in fields)
        db.execute(f"UPDATE users SET {sets} WHERE id=?", (*fields.values(), user_id))
    if body.get("revokeSessions"):
        auth_core.revoke_user_sessions(user_id)
    auth_row = auth_core.get_user(user_id)
    actor_name = "machine-token" if actor == "legacy" else (actor["username"] if actor else "?")
    db.log_event(f"User '{target['username']}' updated by {actor_name}")
    return {"ok": True, "user": auth_core.user_payload(auth_row)}


@router.delete("/users/{user_id}")
async def delete_user(user_id: int, request: Request):
    target = auth_core.get_user(user_id)
    if not target:
        raise HTTPException(404, "User not found")
    actor = getattr(request.state, "user", None)
    if actor != "legacy" and actor["id"] == target["id"]:
        raise HTTPException(400, "You cannot delete your own account")
    _may_touch(request, target)
    _guard_last_system(target, deleting=True)
    auth_core.delete_user(user_id)
    db.log_event(f"User '{target['username']}' deleted by "
                 + ("machine-token" if actor == "legacy" else actor["username"]))
    return {"ok": True}


@router.post("/users/{user_id}/enroll")
async def reenroll_user(user_id: int, request: Request):
    """(Re)issue the one-time enrollment code: the person sets their password
    on the login page.  Existing sessions are revoked."""
    target = auth_core.get_user(user_id)
    if not target:
        raise HTTPException(404, "User not found")
    _may_touch(request, target)
    code = auth_core.set_enroll_code(user_id)
    auth_core.revoke_user_sessions(user_id)
    db.log_event(f"Enrollment code re-issued for '{target['username']}'")
    return {"ok": True, "enrollmentCode": code}


@router.get("/duress")
def duress_get():
    return auth_core.duress_state()


@router.post("/duress")
async def duress_toggle(request: Request):
    """Arm/disarm duress.  System role only — while armed, this endpoint is
    the sole path back to normal operation (CLI: python run.py duress off)."""
    user = getattr(request.state, "user", None)
    if not auth_core.user_is_system(user):
        raise HTTPException(403, "Duress control requires the System role")
    body = await request.json()
    enabled = bool(body.get("enabled"))
    actor_name = "machine-token" if user == "legacy" else user["username"]
    state = auth_core.set_duress(enabled, actor_name)
    if enabled:
        db.log_event("DURESS MODE ARMED — all non-System access suspended", "warn")
    return {"ok": True, "duress": state}
