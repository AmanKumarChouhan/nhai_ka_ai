"""Local accounts, sessions and role checks.

Manage accounts from the repository root:

    python -m app.auth create asha --roles uploader,reviewer
    python -m app.auth list
    python -m app.auth password asha
    python -m app.auth roles asha reviewer,exporter
    python -m app.auth disable asha
"""

import argparse
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from getpass import getpass
import hashlib
import hmac
from pathlib import Path
import re
import secrets
import sqlite3
import sys
from threading import Lock

from app.pilot_storage import data_dir
from time import monotonic

# uploader: add packages and start audits. reviewer: record decisions.
# approver: independently approve and export. exporter: legacy export access. admin: all roles.
ROLES = ("uploader", "reviewer", "approver", "exporter", "admin")
COOKIE = "dpr_session"
SESSION_HOURS = 12
MIN_PASSWORD = 10
USERNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{2,39}")
SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1, "dklen": 32}
MAX_FAILURES = 5
LOCKOUT_SECONDS = 300

# Requests that change something, and the role each needs. A change that matches no
# entry needs the admin role, so a new route is closed until it is listed here.
POLICY = [(method, re.compile(pattern), role) for method, pattern, role in (
    ("POST", r"/logout", None),
    ("POST", r"/audits/[^/]+/review", "reviewer"),
    ("POST", r"/api/audits/[^/]+/review", "reviewer"),
    ("POST", r"/package-audit/[^/]+/review", "reviewer"),
    ("POST", r"/(?:api/audits|package-audit)/[^/]+/approve", "approver"),
    ("GET", r"/api/audits/[^/]+/export\.[a-z]+", "exporter"),
    ("POST", r"/api/audits", "uploader"),
    ("POST", r"/api/extract/[^/]+", "uploader"),
    ("POST", r"/package-audit/(upload|demo)", "uploader"),
    ("POST", r"/package-audit/drafts/[^/]+/audit", "uploader"),
)]


@dataclass(frozen=True)
class User:
    username: str
    roles: frozenset[str]

    def can(self, role: str) -> bool:
        return ("admin" in self.roles or role in self.roles
                or (role == "exporter" and "approver" in self.roles))


def required_role(method: str, path: str) -> str | None:
    """The role a signed-in user needs for this request, or None when any account may make it."""
    for policy_method, pattern, role in POLICY:
        if method == policy_method and pattern.fullmatch(path):
            return role
    return None if method in ("GET", "HEAD", "OPTIONS") else "admin"


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(db_path)
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            username TEXT PRIMARY KEY COLLATE NOCASE,
            password TEXT NOT NULL,
            roles TEXT NOT NULL,
            disabled INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS sessions (
            token_hash TEXT PRIMARY KEY,
            username TEXT NOT NULL COLLATE NOCASE,
            expires_at TEXT NOT NULL
        );
        """
    )
    return db


def _hash(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, **SCRYPT)


def _encode(password: str) -> str:
    salt = secrets.token_bytes(16)
    return f"scrypt${salt.hex()}${_hash(password, salt).hex()}"


def _matches(password: str, stored: str) -> bool:
    _, salt, expected = stored.split("$")
    return hmac.compare_digest(_hash(password, bytes.fromhex(salt)), bytes.fromhex(expected))


# Checked when the username is unknown, so a wrong name takes as long as a wrong password.
_DECOY = _encode(secrets.token_urlsafe(16))


def _roles(roles: list[str]) -> str:
    chosen = sorted({role.strip().lower() for role in roles if role.strip()})
    unknown = [role for role in chosen if role not in ROLES]
    if unknown or not chosen:
        raise ValueError(f"Choose roles from: {', '.join(ROLES)}.")
    return ",".join(chosen)


def _check_password(password: str) -> None:
    if not MIN_PASSWORD <= len(password) <= 200:
        raise ValueError(f"Use a password of at least {MIN_PASSWORD} characters.")


def create_user(db_path: Path, username: str, password: str, roles: list[str]) -> None:
    if not USERNAME.fullmatch(username):
        raise ValueError("Use 3 to 40 letters, digits, dots, hyphens or underscores for the username.")
    _check_password(password)
    try:
        with closing(_connect(db_path)) as db, db:
            db.execute("INSERT INTO users (username, password, roles) VALUES (?, ?, ?)",
                       (username, _encode(password), _roles(roles)))
    except sqlite3.IntegrityError as exc:
        raise ValueError(f"The account {username} already exists.") from exc


def _update(db_path: Path, username: str, column: str, value) -> None:
    with closing(_connect(db_path)) as db, db:
        changed = db.execute(f"UPDATE users SET {column} = ? WHERE username = ?", (value, username)).rowcount
        if not changed:
            raise ValueError(f"No account named {username}.")
        # Signed-in browsers must sign in again after any change to the account.
        db.execute("DELETE FROM sessions WHERE username = ?", (username,))


def set_password(db_path: Path, username: str, password: str) -> None:
    _check_password(password)
    _update(db_path, username, "password", _encode(password))


def set_roles(db_path: Path, username: str, roles: list[str]) -> None:
    _update(db_path, username, "roles", _roles(roles))


def set_disabled(db_path: Path, username: str, disabled: bool) -> None:
    _update(db_path, username, "disabled", int(disabled))


def list_users(db_path: Path) -> list[tuple[str, str, bool]]:
    with closing(_connect(db_path)) as db:
        return [(name, roles, bool(disabled)) for name, roles, disabled in
                db.execute("SELECT username, roles, disabled FROM users ORDER BY username")]


def authenticate(db_path: Path, username: str, password: str) -> User | None:
    with closing(_connect(db_path)) as db:
        row = db.execute("SELECT username, password, roles, disabled FROM users WHERE username = ?",
                         (username,)).fetchone()
    valid = _matches(password, row[1] if row else _DECOY)
    if row is None or not valid or row[3]:
        return None
    return User(row[0], frozenset(row[2].split(",")))


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def start_session(db_path: Path, user: User) -> str:
    token = secrets.token_urlsafe(32)
    expires = (_now() + timedelta(hours=SESSION_HOURS)).isoformat()
    with closing(_connect(db_path)) as db, db:
        db.execute("DELETE FROM sessions WHERE expires_at <= ?", (_now().isoformat(),))
        db.execute("INSERT INTO sessions (token_hash, username, expires_at) VALUES (?, ?, ?)",
                   (_token_hash(token), user.username, expires))
    return token


def session_user(db_path: Path, token: str | None) -> User | None:
    if not token:
        return None
    with closing(_connect(db_path)) as db:
        row = db.execute(
            """
            SELECT users.username, users.roles FROM sessions
            JOIN users ON users.username = sessions.username
            WHERE sessions.token_hash = ? AND sessions.expires_at > ? AND users.disabled = 0
            """,
            (_token_hash(token), _now().isoformat()),
        ).fetchone()
    return User(row[0], frozenset(row[1].split(","))) if row else None


def end_session(db_path: Path, token: str | None) -> None:
    if token:
        with closing(_connect(db_path)) as db, db:
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))


class Throttle:
    """Refuse sign-in attempts for a name after repeated failures, within this process."""

    def __init__(self):
        self.lock = Lock()
        self.failures: dict[str, tuple[int, float]] = {}

    def blocked(self, username: str) -> bool:
        with self.lock:
            count, last = self.failures.get(username.casefold(), (0, 0.0))
            return count >= MAX_FAILURES and monotonic() - last < LOCKOUT_SECONDS

    def record(self, username: str, success: bool) -> None:
        key = username.casefold()
        with self.lock:
            if success:
                self.failures.pop(key, None)
                return
            count, last = self.failures.get(key, (0, 0.0))
            if monotonic() - last >= LOCKOUT_SECONDS:
                count = 0
            self.failures[key] = (count + 1, monotonic())
            if len(self.failures) > 10_000:
                self.failures.clear()


def signed(request, review):
    """Record the signed-in account as the reviewer, whatever name the form carried."""
    user = getattr(request.state, "user", None)
    return review.model_copy(update={"reviewer": user.username}) if user else review


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.auth", description="Manage local accounts.")
    parser.add_argument("--db", type=Path, default=data_dir() / "reviews-users.sqlite3",
                        help="accounts database (default: data/reviews-users.sqlite3)")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="add an account")
    create.add_argument("username")
    create.add_argument("--roles", required=True, help=f"comma-separated, from: {', '.join(ROLES)}")
    commands.add_parser("list", help="show accounts and roles")
    commands.add_parser("password", help="set a new password").add_argument("username")
    roles = commands.add_parser("roles", help="replace an account's roles")
    roles.add_argument("username")
    roles.add_argument("roles")
    commands.add_parser("disable", help="block sign-in for an account").add_argument("username")
    commands.add_parser("enable", help="allow sign-in again").add_argument("username")
    args = parser.parse_args(argv)

    def ask() -> str:
        password = getpass("Password: ")
        if password != getpass("Repeat password: "):
            raise ValueError("The passwords differ.")
        return password

    try:
        if args.command == "create":
            create_user(args.db, args.username, ask(), args.roles.split(","))
        elif args.command == "password":
            set_password(args.db, args.username, ask())
        elif args.command == "roles":
            set_roles(args.db, args.username, args.roles.split(","))
        elif args.command in ("disable", "enable"):
            set_disabled(args.db, args.username, args.command == "disable")
        else:
            for name, account_roles, disabled in list_users(args.db):
                print(name, account_roles, "disabled" if disabled else "active", sep="\t")
            return 0
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"Done: {args.command} {args.username}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
