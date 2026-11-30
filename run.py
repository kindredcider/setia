#!/usr/bin/env python3
"""Entry point.

    python run.py                         start the backend (default)
    python run.py serve [--host H] [--port P] [--reload]
    python run.py create user [role=<system|engineer|pd|dj|auditor|none>] <username>
    python run.py user list
    python run.py password reset <username>     (new one-time enrollment code)
    python run.py duress <on|off|status>

`create user` provisions an account WITHOUT a password: the person sets their
own password when they land on the login page ("Set a password") using the
one-time enrollment code printed here.
"""
from __future__ import annotations

import argparse
import sys


def _fail(msg: str) -> None:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(1)


# ---------------------------------------------------------------------------
# CLI subcommands
# ---------------------------------------------------------------------------
def cmd_create_user(args) -> None:
    from app import auth as auth_core

    role = auth_core.normalize_role(args.role)
    try:
        created = auth_core.create_user(args.username, role, email=args.email or "")
    except ValueError as exc:
        _fail(str(exc))
        return
    label = auth_core.role_label(role)
    print(f"User '{created['username']}' created with role {label}.")
    code = created.get("enrollmentCode")
    if code:
        print()
        print(f"  Enrollment code : {code}   (one-time)")
        print("  Hand it to the person — they set their own password on the login")
        print('  page under "Set a password" (username + code + new password).')
    else:
        print("  A password was set directly; no enrollment needed.")


def cmd_user_list(_args) -> None:
    from app import auth as auth_core
    from app.db import db

    rows = db.query_all("SELECT * FROM users ORDER BY id")
    if not rows:
        print("No users yet — the panel shows the onboarding screen on first visit.")
        return
    width = max(len(r["username"]) for r in rows)
    for r in rows:
        flags = []
        if r["must_set_password"]:
            flags.append("password pending (enrollment)")
        print(f"  #{r['id']:<3} {r['username'].ljust(width)}  "
              f"{auth_core.role_label(r['role']).ljust(20)}  "
              f"{r['email'] or '-':<28} {'  '.join(flags)}")


def cmd_password_reset(args) -> None:
    from app import auth as auth_core

    user = auth_core.get_user_by_name(args.username)
    if user is None:
        _fail(f"No such user: {args.username}")
        return
    code = auth_core.set_enroll_code(user["id"])
    auth_core.revoke_user_sessions(user["id"])
    print(f"New enrollment code for '{user['username']}': {code}   (one-time; old sessions revoked)")


def cmd_duress(args) -> None:
    from app import auth as auth_core

    state = auth_core.duress_state()
    if args.action == "status":
        print(f"Duress: {'ARMED' if state['enabled'] else 'off'}"
              + (f"  (since {state['since']} by {state['by']})" if state["enabled"] else ""))
        return
    enabled = args.action == "on"
    who = "cli"
    auth_core.set_duress(enabled, who)
    if enabled:
        print("Duress ARMED — every non-System session is invalidated and the API")
        print('answers 503 "Under Duress mode".  Restore access with:')
        print("  python run.py duress off     (or a System user in the panel)")
    else:
        print("Duress off — normal access restored.")


def _parse_create_user(argv: list[str]) -> argparse.Namespace:
    """`create user [role=<role>] [email=<e>] <username>` — key=value tokens
    in any order, username last (matches the release notes syntax)."""
    role, email, username = "system", "", None
    for tok in argv:
        if tok.startswith("role="):
            role = tok[5:]
        elif tok.startswith("email="):
            email = tok[6:]
        elif username is None:
            username = tok
    if username is None:
        _fail("usage: run.py create user [role=system|engineer|pd|dj|auditor|none] [email=...] <username>")
    return argparse.Namespace(role=role, email=email, username=username)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Broadcast Automation backend",
                                     prog="run.py")
    sub = parser.add_subparsers(dest="cmd")

    serve = sub.add_parser("serve", help="start the backend (default when no subcommand)")
    serve.add_argument("--host", default=None)
    serve.add_argument("--port", type=int, default=None)
    serve.add_argument("--reload", action="store_true", help="dev auto-reload")

    sub.add_parser("create", help="provisioning: run.py create user ...")

    sub.add_parser("user", help="user management: run.py user list")
    sub.add_parser("password", help="run.py password reset <username>")

    duress = sub.add_parser("duress", help="duress switch: on | off | status")
    duress.add_argument("action", choices=["on", "off", "status"], nargs="?", default="status")
    return parser


def run_cli(argv: list[str]) -> int:
    # no subcommand (or server flags straight after run.py) => serve, keeping
    # the pre-1.0.0 invocation `python run.py --port 8000` fully compatible
    if not argv or argv[0].startswith("-"):
        ns = build_parser().parse_args(["serve"] + argv)
        serve(ns)
        return 0
    head = argv[0]
    if head == "serve":
        ns = build_parser().parse_args(argv)
        serve(ns)
        return 0
    if head == "create":
        rest = argv[1:]
        if not rest or rest[0] != "user":
            _fail('usage: run.py create user [role=...] <username>')
        cmd_create_user(_parse_create_user(rest[1:]))
        return 0
    if head == "user" and len(argv) >= 2 and argv[1] == "list":
        cmd_user_list(None)
        return 0
    if head == "password" and len(argv) >= 3 and argv[1] == "reset":
        cmd_password_reset(argparse.Namespace(username=argv[2]))
        return 0
    if head == "duress":
        ns = build_parser().parse_args(argv)
        cmd_duress(ns)
        return 0
    _fail(f"unknown command '{head}' (try serve, create user, user list, password reset, duress)")
    return 2


def serve(args) -> None:
    try:
        import uvicorn
    except ImportError:
        print("Missing dependency: pip install -r requirements.txt")
        sys.exit(1)

    from app import config

    uvicorn.run(
        "app.main:app",
        host=args.host or config.HOST,
        port=args.port or config.PORT,
        reload=args.reload,
    )


def main() -> None:
    sys.exit(run_cli(sys.argv[1:]))


if __name__ == "__main__":
    main()
