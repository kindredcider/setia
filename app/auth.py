"""Access control core — Release 1.0.0.

Roles (most -> least privileged):

    system              All access, including duress control and System/IT routes.
    broadcast_engineer  Same as System minus sensitive System/IT routes; manages
                        users but may only assign roles up to Program Director.
    program_director    Curated "what is deemed necessary" access incl. role
                        management (assigns up to DJ); no System/IT routes.
    dj                  Modifies automation-related systems only. Least privilege.
    auditor             Read-only + logs. Least privilege.
    no_access           Nothing.

Duress: flipping the switch invalidates every non-System session and makes the
API answer 503 "Under Duress mode" for everyone from Auditor up to Broadcast
Engineer (i.e. everyone except System).  A System user restores normal access
from the panel or `python run.py duress off`.

Sessions are opaque tokens in the `sessions` table, delivered as an HttpOnly
cookie and (for file:// operation / scripts) as `Authorization: Bearer`.
Passwords and one-time enrollment codes are hashed with scrypt (stdlib only).
"""
from __future__ import annotations

import hashlib
import secrets
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Optional

from . import config
from .db import db

SESSION_COOKIE = "bcast_session"
SESSION_TTL_DAYS = 7

# ---------------------------------------------------------------------------
# Roles + capability matrix
# ---------------------------------------------------------------------------
ROLE_SYSTEM = "system"
ROLE_ENGINEER = "broadcast_engineer"
ROLE_DIRECTOR = "program_director"
ROLE_DJ = "dj"
ROLE_AUDITOR = "auditor"
ROLE_NONE = "no_access"

ROLE_LABELS: dict[str, str] = {
    ROLE_SYSTEM: "System",
    ROLE_ENGINEER: "Broadcast Engineer",
    ROLE_DIRECTOR: "Program Director",
    ROLE_DJ: "DJ",
    ROLE_AUDITOR: "Auditor",
    ROLE_NONE: "No Access",
}

# capability keys consumed by the API router map
CAP_READ = "read"                       # view non-sensitive data (GETs)
CAP_AUTOMATION = "automation"           # transport / playlists / carts
CAP_LIBRARY = "library"                 # libraries / tracks / file types / import
CAP_ENCODERS = "encoders"               # encoder CRUD + connect/disconnect + ON AIR
CAP_SETTINGS_AUTO = "settings_automation"  # playback / cartwall / mic / broadcast / general
CAP_SETTINGS_SYS = "settings_system"    # auth tokens & other System/IT routes
CAP_USERS_VIEW = "users_view"
CAP_USERS_MANAGE = "users_manage"       # ceiling = max_assignable_role
CAP_DURESS = "duress"                   # arm/disarm duress (System only)

# Ordered least->most: role assignment ceiling is enforced with this ordering.
ROLE_ORDER: list[str] = [ROLE_NONE, ROLE_AUDITOR, ROLE_DJ, ROLE_DIRECTOR, ROLE_ENGINEER, ROLE_SYSTEM]

ROLE_CAPABILITIES: dict[str, set[str]] = {
    ROLE_SYSTEM: {
        CAP_READ, CAP_AUTOMATION, CAP_LIBRARY, CAP_ENCODERS,
        CAP_SETTINGS_AUTO, CAP_SETTINGS_SYS, CAP_USERS_VIEW, CAP_USERS_MANAGE,
        CAP_DURESS,
    },
    # Same reach as System minus the sensitive System/IT routes (duress,
    # auth tokens); user management capped at Program Director.
    ROLE_ENGINEER: {
        CAP_READ, CAP_AUTOMATION, CAP_LIBRARY, CAP_ENCODERS,
        CAP_SETTINGS_AUTO, CAP_USERS_VIEW, CAP_USERS_MANAGE,
    },
    # Curated access + role management, no System/IT routes.
    ROLE_DIRECTOR: {
        CAP_READ, CAP_AUTOMATION, CAP_LIBRARY, CAP_SETTINGS_AUTO,
        CAP_USERS_VIEW, CAP_USERS_MANAGE,
    },
    ROLE_DJ: {CAP_READ, CAP_AUTOMATION, CAP_LIBRARY},
    ROLE_AUDITOR: {CAP_READ},
    ROLE_NONE: set(),
}

# Highest role a holder may assign when managing users (escalation ceiling).
ROLE_MAX_ASSIGNABLE: dict[str, str] = {
    ROLE_SYSTEM: ROLE_SYSTEM,
    ROLE_ENGINEER: ROLE_DIRECTOR,   # "only from No Access to Program Director"
    ROLE_DIRECTOR: ROLE_DJ,
}


def role_label(role: str) -> str:
    return ROLE_LABELS.get(role, role)


def capabilities_of(role: str) -> set[str]:
    return set(ROLE_CAPABILITIES.get(role, set()))


def has_cap(role: Optional[str], cap: str) -> bool:
    if not role:
        return False
    return cap in ROLE_CAPABILITIES.get(role, set())


def can_assign(role: Optional[str], target_role: str) -> bool:
    """Can `role` grant/hold `target_role`?  Nobody may manage a role at or
    above their own except System (and the ceiling per role applies)."""
    if not role:
        return False
    ceiling = ROLE_MAX_ASSIGNABLE.get(role)
    if ceiling is None:
        return False
    try:
        return ROLE_ORDER.index(target_role) <= ROLE_ORDER.index(ceiling)
    except ValueError:
        return False


def assignable_roles(role: Optional[str]) -> list[str]:
    return [r for r in ROLE_ORDER if can_assign(role, r)]


# ---------------------------------------------------------------------------
# Hashing (scrypt, stdlib only — no new dependencies)
# ---------------------------------------------------------------------------
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P, _SCRYPT_DK = 2 ** 14, 8, 1, 32


def hash_secret(secret: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(secret.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R,
                        p=_SCRYPT_P, dklen=_SCRYPT_DK)
    return f"scrypt${salt.hex()}${dk.hex()}"


def verify_secret(secret: str, stored: Optional[str]) -> bool:
    if not stored or not secret:
        return False
    try:
        scheme, salt_hex, dk_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        dk = hashlib.scrypt(secret.encode(), salt=bytes.fromhex(salt_hex),
                            n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=_SCRYPT_DK)
        return secrets.compare_digest(dk.hex(), dk_hex)
    except Exception:
        return False


def new_enrollment_code() -> str:
    """Human-friendly one-time code: XXXX-XXXX (no ambiguous glyphs)."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    raw = "".join(secrets.choice(alphabet) for _ in range(8))
    return f"{raw[:4]}-{raw[4:]}"


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------
def users_exist() -> bool:
    return db.query_one("SELECT id FROM users LIMIT 1") is not None


def user_count() -> int:
    return db.query_one("SELECT COUNT(*) AS c FROM users")["c"]


def get_user(user_id: int) -> Optional[sqlite3.Row]:
    return db.query_one("SELECT * FROM users WHERE id=?", (user_id,))


def get_user_by_name(username: str) -> Optional[sqlite3.Row]:
    return db.query_one("SELECT * FROM users WHERE username=? COLLATE NOCASE", ((username or "").strip(),))


def normalize_role(role: str) -> str:
    """Accepts the CLI aliases (system/pd/dj/auditor/engineer/be/none)."""
    r = (role or "").strip().lower()
    aliases = {
        "system": ROLE_SYSTEM, "sys": ROLE_SYSTEM,
        "broadcast_engineer": ROLE_ENGINEER, "engineer": ROLE_ENGINEER,
        "be": ROLE_ENGINEER, "broadcastengineer": ROLE_ENGINEER,
        "program_director": ROLE_DIRECTOR, "pd": ROLE_DIRECTOR,
        "director": ROLE_DIRECTOR, "programdirector": ROLE_DIRECTOR,
        "dj": ROLE_DJ,
        "auditor": ROLE_AUDITOR, "audit": ROLE_AUDITOR,
        "no_access": ROLE_NONE, "none": ROLE_NONE, "noaccess": ROLE_NONE,
    }
    return aliases.get(r, ROLE_NONE if r not in ROLE_ORDER else r)


USERNAME_MIN, PASSWORD_MIN = 3, 8


def validate_username(username: str) -> Optional[str]:
    u = (username or "").strip()
    if len(u) < USERNAME_MIN:
        return f"Username must be at least {USERNAME_MIN} characters"
    if len(u) > 32:
        return "Username must be at most 32 characters"
    ok = all(c.isalnum() or c in "._- " for c in u)
    if not ok:
        return "Username may only contain letters, digits, spaces, dot, underscore, dash"
    return None


def validate_password(password: str) -> Optional[str]:
    if not password or len(password) < PASSWORD_MIN:
        return f"Password must be at least {PASSWORD_MIN} characters"
    return None


def create_user(username: str, role: str, email: str = "", password: Optional[str] = None,
                must_set_password: bool = False) -> dict:
    """Create a user.  Without a password the account carries an enrollment
    code (returned ONCE to the creator); the person sets their own password
    on the login page ("Set a password")."""
    username = (username or "").strip()
    err = validate_username(username)
    if err:
        raise ValueError(err)
    if get_user_by_name(username):
        raise ValueError(f"Username '{username}' is already taken")
    role = normalize_role(role)
    if role not in ROLE_ORDER:
        raise ValueError("Unknown role")
    code: Optional[str] = None
    if password is None:
        must_set_password = True
        code = new_enrollment_code()
        enroll_hash = hash_secret(code.replace("-", ""))
    else:
        err = validate_password(password)
        if err:
            raise ValueError(err)
        enroll_hash = None
    cur = db.execute(
        "INSERT INTO users(username, email, password_hash, role, must_set_password, enroll_code_hash) "
        "VALUES(?,?,?,?,?,?)",
        (username, (email or "").strip(), hash_secret(password) if password else None,
         role, 1 if must_set_password else 0, enroll_hash),
    )
    user = get_user(cur.lastrowid)
    out = user_payload(user)
    if code:
        out["enrollmentCode"] = code   # shown exactly once
    return out


def set_password(user_id: int, password: str) -> None:
    err = validate_password(password)
    if err:
        raise ValueError(err)
    db.execute("UPDATE users SET password_hash=?, must_set_password=0, enroll_code_hash=NULL "
               "WHERE id=?", (hash_secret(password), user_id))


def set_enroll_code(user_id: int) -> str:
    """(Re)issue a one-time enrollment code — for accounts that lost theirs."""
    code = new_enrollment_code()
    db.execute("UPDATE users SET enroll_code_hash=?, must_set_password=1 WHERE id=?",
               (hash_secret(code.replace("-", "")), user_id))
    return code


def update_last_login(user_id: int) -> None:
    db.execute("UPDATE users SET last_login=datetime('now') WHERE id=?", (user_id,))


def delete_user(user_id: int) -> None:
    db.execute("DELETE FROM users WHERE id=?", (user_id,))
    db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))


def verify_login(username: str, password: str) -> tuple[Optional[sqlite3.Row], Optional[str]]:
    """Returns (user, error_code)."""
    user = get_user_by_name(username)
    if user is None or user["password_hash"] is None:
        # uniform error: never leak which usernames exist
        return None, "invalid_credentials"
    if not verify_secret(password or "", user["password_hash"]):
        return None, "invalid_credentials"
    return user, None


def set_password_via_enrollment(username: str, enroll_code: str, password: str) -> tuple[bool, str]:
    """Login-page "Set a password" flow for CLI-provisioned accounts."""
    user = get_user_by_name(username)
    if user is None:
        return False, "invalid_credentials"
    if not user["enroll_code_hash"]:
        return False, "no_enrollment_pending"
    if not verify_secret((enroll_code or "").replace("-", "").strip().upper(), user["enroll_code_hash"]):
        return False, "invalid_credentials"
    err = validate_password(password)
    if err:
        return False, err
    set_password(user["id"], password)
    return True, ""


def user_payload(user: sqlite3.Row, include_email: bool = True) -> dict:
    out = {
        "id": user["id"],
        "username": user["username"],
        "role": user["role"],
        "roleLabel": role_label(user["role"]),
        "mustSetPassword": bool(user["must_set_password"]),
        "createdAt": user["created_at"],
        "lastLogin": user["last_login"],
    }
    if include_email:
        out["email"] = user["email"] or ""
    return out


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------
def _now() -> datetime:
    return datetime.utcnow()


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def create_session(user_id: int) -> tuple[str, str]:
    """Returns (token, expires_at_iso)."""
    purge_expired_sessions()
    token = secrets.token_urlsafe(32)
    expires = _now() + timedelta(days=SESSION_TTL_DAYS)
    db.execute("INSERT INTO sessions(token, user_id, created_at, last_seen, expires_at) "
               "VALUES(?,?,?,?,?)", (token, user_id, _fmt(_now()), _fmt(_now()), _fmt(expires)))
    return token, expires.strftime("%Y-%m-%dT%H:%M:%SZ")


def get_session(token: str) -> Optional[sqlite3.Row]:
    if not token:
        return None
    row = db.query_one("SELECT * FROM sessions WHERE token=?", (token,))
    if row is None:
        return None
    try:
        expires = datetime.strptime(row["expires_at"], "%Y-%m-%d %H:%M:%S")
        if _now() > expires:
            db.execute("DELETE FROM sessions WHERE token=?", (token,))
            return None
    except ValueError:
        return None
    # sliding window (throttled to once a minute to avoid write pressure)
    try:
        last = datetime.strptime(row["last_seen"], "%Y-%m-%d %H:%M:%S")
        if (_now() - last).total_seconds() > 60:
            db.execute("UPDATE sessions SET last_seen=? WHERE token=?",
                       (_fmt(_now()), token))
    except ValueError:
        pass
    return row


def revoke_session(token: str) -> None:
    db.execute("DELETE FROM sessions WHERE token=?", (token,))


def revoke_user_sessions(user_id: int) -> None:
    db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))


def purge_expired_sessions() -> None:
    db.execute("DELETE FROM sessions WHERE expires_at <= ?", (_fmt(_now()),))


# ---------------------------------------------------------------------------
# Duress
# ---------------------------------------------------------------------------
def duress_state() -> dict:
    st = db.get_setting("duress", {"enabled": False, "since": None, "by": None}) or {}
    return {
        "enabled": bool(st.get("enabled")),
        "since": st.get("since"),
        "by": st.get("by"),
    }


def set_duress(enabled: bool, by: str) -> dict:
    from datetime import datetime as _dt
    st = {
        "enabled": bool(enabled),
        "since": _dt.now().strftime("%Y-%m-%d %H:%M:%S") if enabled else None,
        "by": by if enabled else None,
    }
    db.put_setting("duress", st)
    if enabled:
        # duress immediately invalidates every session except System holders
        db.execute("DELETE FROM sessions WHERE user_id IN "
                   "(SELECT id FROM users WHERE role != ?)", (ROLE_SYSTEM,))
    db.log_event(f"Duress mode {'ENABLED' if enabled else 'disabled'} by {by}",
                 "warn" if enabled else "info")
    return duress_state()


def duress_blocks(role: Optional[str]) -> bool:
    """True when duress is active and this role may not pass (everyone except
    System: the Auditor -> Broadcast Engineer range; No Access has nothing
    anyway)."""
    st = duress_state()
    if not st["enabled"]:
        return False
    return role != ROLE_SYSTEM


# ---------------------------------------------------------------------------
# Request identification
# ---------------------------------------------------------------------------
def legacy_token_state() -> dict:
    return db.get_setting("auth", {"required": False, "token": ""}) or {}


def extract_bearer(request) -> str:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return ""


def extract_session_token(request) -> str:
    """Session token from the Bearer header first, then the HttpOnly cookie."""
    tok = extract_bearer(request)
    if tok:
        return tok
    cookie_header = request.headers.get("cookie", "")
    for part in cookie_header.split(";"):
        k, _, v = part.strip().partition("=")
        if k == SESSION_COOKIE:
            return v.strip()
    return ""


def identify(request) -> tuple[Optional[sqlite3.Row], Optional[str]]:
    """Resolve the caller.

    Returns (user_row, session_token) where user_row is None for anonymous.
    Duress-aware: while duress is active only System sessions validate —
    every other session is treated as invalid ("session validation disabled").
    """
    token = extract_session_token(request)
    user: Optional[sqlite3.Row] = None
    session_tok: Optional[str] = None
    if token:
        sess = get_session(token)
        if sess:
            user = get_user(sess["user_id"])
            if user:
                session_tok = token
    if user is None:
        # legacy machine token (blueprint item 6) keeps scripted clients alive
        legacy = legacy_token_state()
        if legacy.get("required") and legacy.get("token"):
            if extract_bearer(request) == legacy.get("token"):
                return "legacy", None      # sentinel: machine token
        return None, None
    if duress_blocks(user["role"]):
        return None, None                  # session validation disabled
    return user, session_tok


def user_is_system(user: Any) -> bool:
    return bool(user is not None and user != "legacy" and user["role"] == ROLE_SYSTEM)


def role_of(user: Any) -> Optional[str]:
    if user == "legacy":
        return ROLE_SYSTEM                 # machine token = full access
    return user["role"] if user else None


def permissions_payload(user: Any) -> dict:
    """Capability set + ceilings for the panel (drives UI gating)."""
    role = role_of(user)
    caps = capabilities_of(role)
    return {
        "role": role,
        "roleLabel": role_label(role) if role else None,
        "capabilities": sorted(caps),
        "can": {c: (c in caps) for c in (
            CAP_READ, CAP_AUTOMATION, CAP_LIBRARY, CAP_ENCODERS,
            CAP_SETTINGS_AUTO, CAP_SETTINGS_SYS, CAP_USERS_VIEW,
            CAP_USERS_MANAGE, CAP_DURESS)},
        "assignableRoles": assignable_roles(role),
        "maxAssignableRole": ROLE_MAX_ASSIGNABLE.get(role),
    }


# ---------------------------------------------------------------------------
# Route capability map (evaluated by the middleware in app.main)
# ---------------------------------------------------------------------------
EXEMPT_PATHS: tuple[str, ...] = (
    "/api/v1/auth/state",
    "/api/v1/auth/login",
    "/api/v1/auth/onboard",
    "/api/v1/auth/set-password",
    "/api/v1/auth/logout",
    "/api/v1/health",
)

# (method set, path prefix, capability) — first match wins; write methods only.
CAPABILITY_ROUTES: tuple[tuple[frozenset[str], str, str], ...] = (
    (frozenset({"POST", "PATCH", "DELETE"}), "/api/v1/users", CAP_USERS_MANAGE),
    (frozenset({"POST"}), "/api/v1/duress", CAP_DURESS),
    (frozenset({"POST", "PATCH", "PUT", "DELETE"}), "/api/v1/encoders", CAP_ENCODERS),
    (frozenset({"POST", "PATCH", "PUT", "DELETE"}), "/api/v1/broadcast", CAP_ENCODERS),
    (frozenset({"POST", "PATCH", "DELETE"}), "/api/v1/transport", CAP_AUTOMATION),
    (frozenset({"POST", "PATCH", "DELETE"}), "/api/v1/playlists", CAP_AUTOMATION),
    (frozenset({"POST", "PATCH", "DELETE"}), "/api/v1/carts", CAP_AUTOMATION),
    (frozenset({"POST", "PATCH", "PUT", "DELETE"}), "/api/v1/libraries", CAP_LIBRARY),
    (frozenset({"POST", "PATCH", "DELETE"}), "/api/v1/tracks", CAP_LIBRARY),
    (frozenset({"POST", "PATCH", "PUT", "DELETE"}), "/api/v1/file-types", CAP_LIBRARY),
    (frozenset({"POST"}), "/api/v1/automation", CAP_LIBRARY),
)

WRITE_SUFFIXES = ("connect", "disconnect", "restart", "onair", "analyze")


def capability_for(method: str, path: str) -> Optional[str]:
    """The capability a request requires (None = self/exempt/no check)."""
    if method == "GET":
        if path.startswith("/api/v1/users"):
            return CAP_USERS_VIEW
        return CAP_READ
    for methods, prefix, cap in CAPABILITY_ROUTES:
        if method in methods and path.startswith(prefix):
            return cap
    if path.startswith("/api/v1/settings") and method == "PUT":
        return CAP_SETTINGS_AUTO   # the auth-key escalation is checked in api.put_settings
    return None
