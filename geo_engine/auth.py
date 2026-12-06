"""Organisations and API keys. Keys look like `ge_<prefix>_<secret>`; only a SHA-256 of the secret is stored."""
from __future__ import annotations

import hashlib
import hmac
import secrets

import psycopg

SCOPES = ("read", "write")


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def create_organisation(conn: psycopg.Connection, name: str) -> int:
    row = conn.execute(
        "INSERT INTO organisation (name) VALUES (%s) ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name RETURNING id",
        (name,),
    ).fetchone()
    conn.commit()
    return row["id"]


def create_api_key(conn: psycopg.Connection, org_id: int, scopes: tuple[str, ...] = SCOPES) -> str:
    bad = [s for s in scopes if s not in SCOPES]
    if bad:
        raise ValueError(f"unknown scopes {bad}")
    prefix = secrets.token_hex(4)
    secret = secrets.token_urlsafe(24)
    conn.execute(
        "INSERT INTO api_key (org_id, prefix, key_hash, scopes) VALUES (%s, %s, %s, %s)",
        (org_id, prefix, _hash(secret), list(scopes)),
    )
    conn.commit()
    return f"ge_{prefix}_{secret}"


def resolve_api_key(conn: psycopg.Connection, key: str | None) -> dict | None:
    """Return {'org_id', 'scopes'} for a valid, non-revoked key, else None."""
    if not key or not key.startswith("ge_") or key.count("_") < 2:
        return None
    _, prefix, secret = key.split("_", 2)
    row = conn.execute(
        "SELECT org_id, key_hash, scopes FROM api_key WHERE prefix = %s AND revoked_at IS NULL", (prefix,)
    ).fetchone()
    if not row or not hmac.compare_digest(row["key_hash"], _hash(secret)):
        return None
    return {"org_id": row["org_id"], "scopes": list(row["scopes"])}
