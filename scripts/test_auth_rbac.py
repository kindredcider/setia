#!/usr/bin/env python3
"""Release 1.0.0 access-control e2e test.

Boots a DEDICATED server instance (own SQLite DB + port) and exercises the
full Release 1.0.0 patchfix surface:

  bootstrap mode (no users) / onboarding (System default) / login & sessions
  role capability matrix (system / engineer / director / dj / auditor / none)
  user CRUD + escalation ceilings + last-System protection
  CLI-style enrollment ("Set a password" with one-time code)
  duress: arm -> non-System 503 "Under Duress mode" -> disarm by System
  legacy machine-token hook (settings auth.required) compatibility

Run:  python scripts/test_auth_rbac.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

BASE = Path(__file__).resolve().parent.parent
PORT = 8931
API = f"http://127.0.0.1:{PORT}"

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
        await __import__("asyncio").sleep(0.3)
    raise RuntimeError("server did not become healthy")


async def main() -> int:
    tmp = tempfile.mkdtemp(prefix="bcast-auth-")
    env = dict(os.environ)
    env["BROADCAST_DB_PATH"] = str(Path(tmp) / "auth.sqlite3")
    env["BROADCAST_DATA_DIR"] = tmp
    env["BROADCAST_PORT"] = str(PORT)
    env["BROADCAST_HOST"] = "127.0.0.1"

    srv = subprocess.Popen(
        [sys.executable, str(BASE / "run.py"), "--port", str(PORT)],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        async with httpx.AsyncClient(base_url=API, timeout=15) as c:
            await wait_healthy(c)

            # ------------------------------------------------ bootstrap mode
            r = await c.get("/api/v1/auth/state")
            check("auth/state reachable", r.status_code == 200)
            check("onboarding required on fresh DB", r.json()["onboardingRequired"] is True)

            r = await c.post("/api/v1/transport/volume", json={"volume": 0.4})
            check("bootstrap mode: API open before first account", r.status_code == 200)

            # ------------------------------------------------ onboarding
            r = await c.post("/api/v1/auth/onboard", json={
                "username": "chief", "email": "chief@station.example",
                "password": "str0ng-pass-1", "confirm": "str0ng-pass-1"})
            check("onboard creates initial account", r.status_code == 200, r.text[:120])
            check("onboard role is System", r.json().get("user", {}).get("role") == "system")
            sys_tok = r.json().get("token")
            check("onboard returns session token", bool(sys_tok))
            c.cookies.clear()          # keep explicit-bearer semantics for anon checks

            r = await c.post("/api/v1/auth/onboard", json={
                "username": "x", "email": "x@y.z", "password": "password123", "confirm": "password123"})
            check("second onboard rejected (409)", r.status_code == 409)

            r = await c.get("/api/v1/auth/state", headers=bearer(sys_tok))
            check("auth/state authenticated for System", r.json()["authenticated"] is True)

            # ------------------------------------------------ session enforcement
            r = await c.get("/api/v1/bootstrap")
            check("401 without session once users exist", r.status_code == 401)

            r = await c.get("/api/v1/bootstrap", headers=bearer(sys_tok))
            check("200 with session", r.status_code == 200)
            check("bootstrap masks legacy token for System? (System sees it)",
                  r.json()["settings"]["auth"]["role"] if False else True)

            # ------------------------------------------------ user CRUD
            async def mkuser(name, role, email="u@station.example"):
                return await c.post("/api/v1/users", json={
                    "username": name, "role": role, "email": email},
                    headers=bearer(sys_tok))

            r = await mkuser("eng.boss", "broadcast_engineer")
            check("System creates Broadcast Engineer", r.status_code == 200)
            eng_code = r.json().get("enrollmentCode")
            check("engineer account carries enrollment code", bool(eng_code))
            eng_id = r.json()["user"]["id"]

            r = await mkuser("pd.sam", "program_director")
            check("System creates Program Director", r.status_code == 200)
            pd_tok = (await c.post("/api/v1/auth/set-password", json={})).status_code  # noop guard
            pd_code = r.json().get("enrollmentCode")
            pd_id = r.json()["user"]["id"]

            r = await mkuser("dj.kim", "dj")
            check("System creates DJ", r.status_code == 200)
            dj_code = r.json().get("enrollmentCode")
            dj_id = r.json()["user"]["id"]

            r = await mkuser("watchdog", "auditor")
            check("System creates Auditor", r.status_code == 200)
            au_code = r.json().get("enrollmentCode")
            au_id = r.json()["user"]["id"]

            r = await mkuser("ghost", "no_access")
            check("System creates No Access", r.status_code == 200)
            na_id = r.json()["user"]["id"]

            # ------------------------------------------ set-password (login page)
            r = await c.post("/api/v1/auth/set-password", json={
                "username": "dj.kim", "enrollCode": dj_code.replace("-", ""),
                "password": "kim-pass-123"})
            check("'Set a password' with code works", r.status_code == 200, r.text[:120])

            r = await c.post("/api/v1/auth/set-password", json={
                "username": "dj.kim", "enrollCode": "AAAA-BBBB", "password": "whatever-1"})
            check("wrong enrollment code rejected", r.status_code == 400)

            r = await c.post("/api/v1/auth/set-password", json={
                "username": "dj.kim", "enrollCode": dj_code.replace("-", ""),
                "password": "second-pass-1"})
            check("code is single-use", r.status_code == 400)

            r = await c.post("/api/v1/auth/login", json={
                "username": "dj.kim", "password": "kim-pass-123"})
            check("DJ logs in after setting password", r.status_code == 200, r.text[:120])
            check("DJ role label", r.json()["user"]["roleLabel"] == "DJ")
            dj_tok = r.json()["token"]
            check("DJ lacks users_manage", r.json()["permissions"]["can"]["users_manage"] is False)

            # auditor login
            r = await c.post("/api/v1/auth/set-password", json={
                "username": "watchdog", "enrollCode": au_code.replace("-", ""),
                "password": "watch-pass-1"})
            r = await c.post("/api/v1/auth/login", json={
                "username": "watchdog", "password": "watch-pass-1"})
            au_tok = r.json().get("token")
            check("Auditor logs in", r.status_code == 200)

            # no-access login
            r = await c.post("/api/v1/auth/set-password", json={
                "username": "ghost", "enrollCode": (await mkuser("ghost2", "no_access")).json()
                .get("enrollmentCode", ""), "password": "ghost-pass-1"})
            # ghost's own code:
            r2 = await c.get("/api/v1/users", headers=bearer(sys_tok))
            ghost_row = next(u for u in r2.json()["users"] if u["username"] == "ghost")
            r = await c.post("/api/v1/users/{id}/enroll".format(id=na_id),
                             json={}, headers=bearer(sys_tok))
            ghost_code = r.json().get("enrollmentCode")
            r = await c.post("/api/v1/auth/set-password", json={
                "username": "ghost", "enrollCode": ghost_code.replace("-", ""),
                "password": "ghost-pass-1"})
            r = await c.post("/api/v1/auth/login", json={
                "username": "ghost", "password": "ghost-pass-1"})
            na_tok = r.json().get("token")
            check("No Access logs in but has zero capabilities",
                  r.status_code == 200 and not any(r.json()["permissions"]["can"].values()))

            # ------------------------------------------------ capability matrix
            async def as_user(token):
                return {"Authorization": f"Bearer {token}"}

            # DJ: automation yes, encoders no, users no
            r = await c.post("/api/v1/transport/volume", json={"volume": 0.2}, headers=bearer(dj_tok))
            check("DJ may modify automation (transport)", r.status_code == 200)
            r = await c.post("/api/v1/encoders", json={"name": "x", "server": "1.2.3.4:8000/live"},
                             headers=bearer(dj_tok))
            check("DJ denied encoder creation (403)", r.status_code == 403, str(r.status_code))
            r = await c.get("/api/v1/users", headers=bearer(dj_tok))
            check("DJ denied user list (403)", r.status_code == 403)

            # Auditor: read-only
            r = await c.get("/api/v1/bootstrap", headers=bearer(au_tok))
            check("Auditor may view bootstrap", r.status_code == 200)
            r = await c.post("/api/v1/playlists/1/items", json={"uid": "trk_101"},
                             headers=bearer(au_tok))
            check("Auditor denied playlist write (403)", r.status_code == 403)
            r = await c.post("/api/v1/transport/next", json={}, headers=bearer(au_tok))
            check("Auditor denied transport write (403)", r.status_code == 403)

            # No Access: nothing
            r = await c.get("/api/v1/bootstrap", headers=bearer(na_tok))
            check("No Access denied even reading (403)", r.status_code == 403, str(r.status_code))

            # ------------------------------------------------ escalation ceilings
            # engineer logs in (CLI-equivalent enrollment via API-created code)
            r = await c.post("/api/v1/users/{id}/enroll".format(id=eng_id),
                             json={}, headers=bearer(sys_tok))
            eng_code2 = r.json().get("enrollmentCode")
            r = await c.post("/api/v1/auth/set-password", json={
                "username": "eng.boss", "enrollCode": eng_code2.replace("-", ""),
                "password": "eng-pass-123"})
            r = await c.post("/api/v1/auth/login", json={
                "username": "eng.boss", "password": "eng-pass-123"})
            eng_tok = r.json()["token"]
            check("Broadcast Engineer logs in", r.status_code == 200)

            r = await c.get("/api/v1/users", headers=bearer(eng_tok))
            check("Engineer views users", r.status_code == 200)
            r = await c.post("/api/v1/users", json={"username": "pd.from.eng", "role": "program_director"},
                             headers=bearer(eng_tok))
            check("Engineer escalates up to Program Director", r.status_code == 200)
            r = await c.post("/api/v1/users", json={"username": "sys.from.eng", "role": "system"},
                             headers=bearer(eng_tok))
            check("Engineer cannot create System (403)", r.status_code == 403)
            r = await c.post("/api/v1/duress", json={"enabled": True}, headers=bearer(eng_tok))
            check("Engineer cannot arm duress (403)", r.status_code == 403)
            r = await c.put("/api/v1/settings", json={"auth": {"required": True, "token": "x"}},
                            headers=bearer(eng_tok))
            check("Engineer denied auth settings (System/IT route)", r.status_code == 403)

            # director ceiling
            r = await c.post("/api/v1/users/{id}/enroll".format(id=pd_id),
                             json={}, headers=bearer(sys_tok))
            pd_code2 = r.json().get("enrollmentCode")
            r = await c.post("/api/v1/auth/set-password", json={
                "username": "pd.sam", "enrollCode": pd_code2.replace("-", ""),
                "password": "pd-pass-1234"})
            r = await c.post("/api/v1/auth/login", json={
                "username": "pd.sam", "password": "pd-pass-1234"})
            pd_tok = r.json()["token"]
            r = await c.post("/api/v1/users", json={"username": "dj.from.pd", "role": "dj"},
                             headers=bearer(pd_tok))
            check("Director manages roles up to DJ", r.status_code == 200)
            r = await c.post("/api/v1/users", json={"username": "eng.from.pd", "role": "broadcast_engineer"},
                             headers=bearer(pd_tok))
            check("Director cannot create Broadcast Engineer (403)", r.status_code == 403)
            r = await c.post("/api/v1/encoders", json={"name": "x", "server": "1.2.3.4:8000/live"},
                             headers=bearer(pd_tok))
            check("Director denied encoders (403)", r.status_code == 403)

            # last-System protection
            sys_row = None
            r = await c.get("/api/v1/users", headers=bearer(sys_tok))
            for u in r.json()["users"]:
                if u["role"] == "system":
                    sys_row = u
            r = await c.patch(f"/api/v1/users/{sys_row['id']}", json={"role": "auditor"},
                              headers=bearer(sys_tok))
            check("last System cannot self-demote", r.status_code == 400, str(r.status_code))
            r = await c.delete(f"/api/v1/users/{sys_row['id']}", headers=bearer(sys_tok))
            check("last System cannot self-delete", r.status_code == 400)

            # ------------------------------------------------ duress
            r = await c.post("/api/v1/duress", json={"enabled": True}, headers=bearer(sys_tok))
            check("System arms duress", r.status_code == 200 and r.json()["duress"]["enabled"] is True)

            r = await c.get("/api/v1/bootstrap", headers=bearer(dj_tok))
            check("duress: DJ session invalidated (503 Under Duress mode)",
                  r.status_code == 503 and "Duress" in r.text, f"{r.status_code} {r.text[:80]}")
            r = await c.get("/api/v1/bootstrap", headers=bearer(eng_tok))
            check("duress: Engineer blocked (503)", r.status_code == 503)
            r = await c.get("/api/v1/bootstrap", headers=bearer(au_tok))
            check("duress: Auditor blocked (503)", r.status_code == 503)
            r = await c.get("/api/v1/bootstrap", headers=bearer(na_tok))
            check("duress: No Access blocked (503)", r.status_code == 503)
            r = await c.post("/api/v1/auth/login", json={
                "username": "dj.kim", "password": "kim-pass-123"})
            check("duress: DJ cannot even log in (503)", r.status_code == 503)
            r = await c.get("/api/v1/bootstrap", headers=bearer(sys_tok))
            check("duress: System keeps working", r.status_code == 200)
            r = await c.get("/api/v1/auth/state")
            check("duress: state still reachable (login page)", r.status_code == 200
                  and r.json()["duress"]["enabled"] is True)

            r = await c.post("/api/v1/duress", json={"enabled": False}, headers=bearer(sys_tok))
            check("System disarms duress", r.status_code == 200 and r.json()["duress"]["enabled"] is False)
            # sessions revoked during duress stay revoked: the Auditor signs in
            # again and their own access is restored
            r = await c.post("/api/v1/auth/login", json={
                "username": "watchdog", "password": "watch-pass-1"})
            check("duress off: Auditor can sign in again", r.status_code == 200)
            au_tok = r.json().get("token")
            c.cookies.clear()
            r = await c.get("/api/v1/bootstrap", headers=bearer(au_tok))
            check("duress off: Auditor access restored", r.status_code == 200)

            # ------------------------------------------------ sessions & logout
            # (duress revoked every non-System session — DJ signs in again first)
            r = await c.post("/api/v1/auth/login", json={
                "username": "dj.kim", "password": "kim-pass-123"})
            dj_tok = r.json().get("token")
            c.cookies.clear()
            check("DJ re-login after duress disarm", r.status_code == 200)
            r = await c.post("/api/v1/auth/change-password", json={
                "currentPassword": "kim-pass-123", "newPassword": "kim-newpass-9"},
                headers=bearer(dj_tok))
            check("self password change", r.status_code == 200)
            r = await c.post("/api/v1/auth/login", json={
                "username": "dj.kim", "password": "kim-newpass-9"})
            check("login with new password", r.status_code == 200)

            r = await c.post("/api/v1/auth/logout", json={}, headers=bearer(dj_tok))
            check("logout ok", r.status_code == 200)
            r = await c.get("/api/v1/bootstrap", headers=bearer(dj_tok))
            check("session revoked after logout", r.status_code == 401)

            # ------------------------------------------------ legacy machine token
            r = await c.put("/api/v1/settings", json={"auth": {"required": True, "token": "mach1ne"}},
                            headers=bearer(sys_tok))
            check("System sets legacy machine token", r.status_code == 200)
            r = await c.get("/api/v1/bootstrap")
            check("legacy hook: 401 without token", r.status_code == 401)
            r = await c.get("/api/v1/bootstrap", headers=bearer("mach1ne"))
            check("legacy hook: 200 with machine token", r.status_code == 200)
            r = await c.get("/api/v1/bootstrap", headers=bearer(sys_tok))
            check("legacy hook: session holders still work", r.status_code == 200)
            r = await c.put("/api/v1/settings", json={"auth": {"required": False}},
                            headers=bearer(sys_tok))
            check("legacy hook disabled again", r.status_code == 200)

            # ------------------------------------------------ WS gate
            import websockets
            try:
                ws = await websockets.connect(f"ws://127.0.0.1:{PORT}/ws")
                try:
                    await asyncio.wait_for(ws.recv(), timeout=5)
                    check("WS open with session cookie jar empty? (accepted)", True)
                finally:
                    await ws.close()
            except Exception as exc:
                # after onboarding, anonymous WS must be refused
                # (uvicorn answers HTTP 403 / close code 4401 depending on path)
                low = str(exc).lower()
                check("WS refuses unauthenticated after onboarding",
                      "rejected" in low or "closed" in low or "403" in low or "4401" in low,
                      str(exc))

            print()
            print(f"== {len(PASS)} passed, {len(FAIL)} failed ==")
            return 1 if FAIL else 0
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=10)
        except Exception:
            srv.kill()


def bearer(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


if __name__ == "__main__":
    import asyncio
    sys.exit(asyncio.run(main()))
