"""Sign-in with an email and a password.

Each customer company is an organisation. Its people sign in as a manager (edits plans and the
team) or a viewer (looks only). A session is a random token the browser sends as
`Authorization: Bearer gs_…`; only its SHA-256 is stored, and it expires after 30 days.
Passwords are hashed with scrypt from the standard library. API keys keep working beside this,
for scripts and the MCP server.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import threading
import time
from typing import Any

import psycopg

from geo_engine.service import InvalidInput, NotFound

ROLES = ("manager", "viewer")
ROLE_SCOPES = {"manager": ["read", "write"], "viewer": ["read"]}
SESSION_DAYS = 30
MIN_PASSWORD = 8
MAX_PASSWORD = 200
MAX_USERS = 500
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1}

# Sign-in attempts per email: 10 failures in 15 minutes lock that email for the rest of the window.
# In memory, per process: enough for one server; a fleet would keep it in the database.
MAX_FAILURES = 10
FAILURE_WINDOW_S = 15 * 60
_failures: dict[str, list[float]] = {}
_failures_lock = threading.Lock()


class TooManyAttempts(Exception):
    pass


def signup_allowed() -> bool:
    return os.environ.get("GEO_ALLOW_SIGNUP", "1").lower() not in ("0", "false", "no", "off")


# ---------------------------------------------------------------- passwords and tokens

def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, dklen=32, **_SCRYPT)
    return "scrypt${n}${r}${p}${salt}${digest}".format(
        **_SCRYPT, salt=base64.b64encode(salt).decode(), digest=base64.b64encode(digest).decode())


def check_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, digest = stored.split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(password.encode("utf-8"), salt=base64.b64decode(salt), dklen=32,
                             n=int(n), r=int(r), p=int(p))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, base64.b64decode(digest))


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _clean_email(value: Any) -> str:
    email = (value or "").strip() if isinstance(value, str) else ""
    if not email or len(email) > 320 or not _EMAIL.match(email):
        raise InvalidInput("enter a valid email address")
    return email


def _clean_text(value: Any, what: str) -> str:
    text = (value or "").strip() if isinstance(value, str) else ""
    if not text:
        raise InvalidInput(f"{what} is required")
    if len(text) > 200:
        raise InvalidInput(f"{what} is longer than 200 characters")
    return text


def _check_new_password(password: Any) -> str:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD:
        raise InvalidInput(f"the password needs at least {MIN_PASSWORD} characters")
    if len(password) > MAX_PASSWORD:
        raise InvalidInput(f"the password is longer than {MAX_PASSWORD} characters")
    return password


def _public(row: dict) -> dict:
    return {k: row[k] for k in ("id", "email", "name", "role", "created_at", "last_login_at") if k in row}


# ---------------------------------------------------------------- sessions

def _new_session(conn: psycopg.Connection, user_id: int) -> str:
    token = "gs_" + secrets.token_urlsafe(32)
    conn.execute(
        """INSERT INTO user_session (user_id, token_hash, expires_at)
           VALUES (%s, %s, now() + make_interval(days => %s))""",
        (user_id, _token_hash(token), SESSION_DAYS),
    )
    conn.execute("DELETE FROM user_session WHERE expires_at < now()")
    return token


def resolve_session(conn: psycopg.Connection, token: str | None) -> dict | None:
    """{'org_id', 'scopes', 'user_id', 'role'} for a live session token, else None."""
    if not token or not token.startswith("gs_"):
        return None
    row = conn.execute(
        """SELECT u.id, u.org_id, u.role FROM user_session s JOIN app_user u ON u.id = s.user_id
           WHERE s.token_hash = %s AND s.expires_at > now()""",
        (_token_hash(token),),
    ).fetchone()
    if not row:
        return None
    return {"org_id": row["org_id"], "scopes": list(ROLE_SCOPES[row["role"]]),
            "user_id": row["id"], "role": row["role"]}


def end_session(conn: psycopg.Connection, token: str) -> None:
    conn.execute("DELETE FROM user_session WHERE token_hash = %s", (_token_hash(token),))
    conn.commit()


# ---------------------------------------------------------------- sign up, sign in

def signup(conn: psycopg.Connection, organisation: Any, name: Any, email: Any, password: Any) -> dict:
    """A new company: its organisation and its first manager, signed in at once."""
    org_name = _clean_text(organisation, "company name")
    name = _clean_text(name, "your name")
    email = _clean_email(email)
    password = _check_new_password(password)
    if conn.execute("SELECT 1 FROM app_user WHERE lower(email) = lower(%s)", (email,)).fetchone():
        raise InvalidInput("an account already uses this email; sign in instead")
    try:
        org = conn.execute("INSERT INTO organisation (name) VALUES (%s) RETURNING id",
                           (org_name,)).fetchone()
    except psycopg.errors.UniqueViolation:
        conn.rollback()
        raise InvalidInput("a company of that name already has an account; ask its manager "
                           "to add you, or use another name") from None
    user = conn.execute(
        """INSERT INTO app_user (org_id, email, name, role, password_hash, last_login_at)
           VALUES (%s, %s, %s, 'manager', %s, now())
           RETURNING id, email, name, role, created_at, last_login_at""",
        (org["id"], email, name, hash_password(password)),
    ).fetchone()
    token = _new_session(conn, user["id"])
    conn.commit()
    return {"token": token, "user": _public(user), "organisation": {"id": org["id"], "name": org_name}}


def _note_failure(email: str) -> None:
    with _failures_lock:
        _failures.setdefault(email.lower(), []).append(time.monotonic())


def _locked(email: str) -> bool:
    now = time.monotonic()
    with _failures_lock:
        recent = [t for t in _failures.get(email.lower(), []) if now - t < FAILURE_WINDOW_S]
        _failures[email.lower()] = recent
        return len(recent) >= MAX_FAILURES


def login(conn: psycopg.Connection, email: Any, password: Any) -> dict:
    email = (email or "").strip() if isinstance(email, str) else ""
    if not email or not isinstance(password, str):
        raise InvalidInput("enter your email and your password")
    if _locked(email):
        raise TooManyAttempts("too many wrong passwords for this email; try again in 15 minutes")
    user = conn.execute(
        """SELECT u.id, u.email, u.name, u.role, u.password_hash, u.created_at, u.org_id,
                  o.name AS org_name
           FROM app_user u JOIN organisation o ON o.id = u.org_id WHERE lower(u.email) = lower(%s)""",
        (email,),
    ).fetchone()
    # The same work and the same answer whether the email exists or not.
    ok = check_password(password, user["password_hash"] if user else _DUMMY_HASH)
    if not user or not ok:
        _note_failure(email)
        raise InvalidInput("wrong email or password")
    conn.execute("UPDATE app_user SET last_login_at = now() WHERE id = %s", (user["id"],))
    token = _new_session(conn, user["id"])
    conn.commit()
    return {"token": token, "user": _public(user),
            "organisation": {"id": user["org_id"], "name": user["org_name"]}}


_DUMMY_HASH = hash_password(secrets.token_hex(16))


def me(conn: psycopg.Connection, org_id: int, user_id: int | None) -> dict:
    org = conn.execute("SELECT id, name FROM organisation WHERE id = %s", (org_id,)).fetchone()
    user = None
    if user_id is not None:
        user = conn.execute(
            "SELECT id, email, name, role, created_at, last_login_at FROM app_user WHERE id = %s",
            (user_id,)).fetchone()
    return {"organisation": org, "user": user}


def change_password(conn: psycopg.Connection, user_id: int, current: Any, new: Any) -> dict:
    row = conn.execute("SELECT password_hash FROM app_user WHERE id = %s", (user_id,)).fetchone()
    if not row or not isinstance(current, str) or not check_password(current, row["password_hash"]):
        raise InvalidInput("the current password is wrong")
    new = _check_new_password(new)
    conn.execute("UPDATE app_user SET password_hash = %s WHERE id = %s", (hash_password(new), user_id))
    conn.commit()
    return {"changed": True}


# ---------------------------------------------------------------- a company's people

def list_users(conn: psycopg.Connection, org_id: int) -> list[dict]:
    return conn.execute(
        """SELECT id, email, name, role, created_at, last_login_at FROM app_user
           WHERE org_id = %s ORDER BY lower(name), id""",
        (org_id,),
    ).fetchall()


def add_user(conn: psycopg.Connection, org_id: int, email: Any, name: Any, role: Any,
             password: Any = None) -> dict:
    """A manager adds a colleague. Without a password one is made up and shown once."""
    email = _clean_email(email)
    name = _clean_text(name, "name")
    if role not in ROLES:
        raise InvalidInput(f"role must be one of {ROLES}")
    temporary = password is None or password == ""
    password = secrets.token_urlsafe(9) if temporary else _check_new_password(password)
    n = conn.execute("SELECT count(*) AS n FROM app_user WHERE org_id = %s", (org_id,)).fetchone()["n"]
    if n >= MAX_USERS:
        raise InvalidInput(f"a company has at most {MAX_USERS} accounts")
    if conn.execute("SELECT 1 FROM app_user WHERE lower(email) = lower(%s)", (email,)).fetchone():
        raise InvalidInput("an account already uses this email")
    try:
        user = conn.execute(
            """INSERT INTO app_user (org_id, email, name, role, password_hash)
               VALUES (%s, %s, %s, %s, %s) RETURNING id, email, name, role, created_at, last_login_at""",
            (org_id, email, name, role, hash_password(password)),
        ).fetchone()
    except psycopg.errors.UniqueViolation:
        conn.rollback()
        raise InvalidInput("an account already uses this email") from None
    conn.commit()
    out = {"user": user}
    if temporary:
        out["temporary_password"] = password
    return out


def remove_user(conn: psycopg.Connection, org_id: int, user_id: int, by_user_id: int | None) -> dict:
    row = conn.execute("SELECT id, role FROM app_user WHERE id = %s AND org_id = %s",
                       (user_id, org_id)).fetchone()
    if not row:
        raise NotFound("user not found")
    if user_id == by_user_id:
        raise InvalidInput("you cannot remove your own account")
    if row["role"] == "manager":
        managers = conn.execute(
            "SELECT count(*) AS n FROM app_user WHERE org_id = %s AND role = 'manager'", (org_id,)
        ).fetchone()["n"]
        if managers <= 1:
            raise InvalidInput("a company keeps at least one manager")
    conn.execute("DELETE FROM app_user WHERE id = %s", (user_id,))
    conn.commit()
    return {"removed": user_id}

