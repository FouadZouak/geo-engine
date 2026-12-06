"""Read-only links to a saved plan: one per salesperson (their own zones only) or for the whole
plan. Whoever has the link sees the map on a phone, without an account, and nothing else.

Only a SHA-256 of a link's token is stored, so a link is shown once, when it is made; a lost link
is revoked and made again.
"""
from __future__ import annotations

import hashlib
import secrets
from typing import Any

import psycopg

from geo_engine import service
from geo_engine.planning import _member
from geo_engine.service import InvalidInput, NotFound

MAX_LINKS_PER_PLAN = 500


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_link(conn: psycopg.Connection, org_id: int, plan_id: int, member_id: Any) -> dict:
    plan = conn.execute("SELECT id, saved_at FROM territory_plan WHERE id = %s AND org_id = %s",
                        (plan_id, org_id)).fetchone()
    if not plan:
        raise NotFound("territory plan not found")
    if plan["saved_at"] is None:
        raise InvalidInput("save the plan before sharing it")
    member = _member(conn, org_id, member_id)
    n = conn.execute("SELECT count(*) AS n FROM share_link WHERE plan_id = %s AND revoked_at IS NULL",
                     (plan_id,)).fetchone()["n"]
    if n >= MAX_LINKS_PER_PLAN:
        raise InvalidInput(f"a plan has at most {MAX_LINKS_PER_PLAN} live links; revoke some first")
    token = "sh_" + secrets.token_urlsafe(24)
    row = conn.execute(
        """INSERT INTO share_link (org_id, plan_id, member_id, token_hash) VALUES (%s, %s, %s, %s)
           RETURNING id, created_at""",
        (org_id, plan_id, member["id"] if member else None, _hash(token)),
    ).fetchone()
    conn.commit()
    return {"id": row["id"], "token": token, "path": f"/s/{token}", "created_at": row["created_at"],
            "member_id": member["id"] if member else None, "member": member["name"] if member else None}


def list_links(conn: psycopg.Connection, org_id: int, plan_id: int) -> list[dict]:
    if not conn.execute("SELECT 1 FROM territory_plan WHERE id = %s AND org_id = %s",
                        (plan_id, org_id)).fetchone():
        raise NotFound("territory plan not found")
    return conn.execute(
        """SELECT l.id, l.member_id, m.name AS member, m.color, l.created_at
           FROM share_link l LEFT JOIN team_member m ON m.id = l.member_id
           WHERE l.plan_id = %s AND l.revoked_at IS NULL ORDER BY l.id""",
        (plan_id,),
    ).fetchall()


def revoke_link(conn: psycopg.Connection, org_id: int, link_id: int) -> dict:
    row = conn.execute(
        """UPDATE share_link SET revoked_at = now()
           WHERE id = %s AND org_id = %s AND revoked_at IS NULL RETURNING id""",
        (link_id, org_id),
    ).fetchone()
    if not row:
        raise NotFound("link not found")
    conn.commit()
    return {"revoked": link_id}


def _link(conn: psycopg.Connection, token: str) -> dict:
    if not isinstance(token, str) or not token.startswith("sh_") or len(token) > 100:
        raise NotFound("this link does not exist or was revoked")
    row = conn.execute(
        """SELECT l.org_id, l.plan_id, l.member_id, m.name AS member, m.color
           FROM share_link l LEFT JOIN team_member m ON m.id = l.member_id
           WHERE l.token_hash = %s AND l.revoked_at IS NULL""",
        (_hash(token),),
    ).fetchone()
    if not row:
        raise NotFound("this link does not exist or was revoked")
    return row


def _credit(conn: psycopg.Connection, plan: dict) -> str:
    params = plan["params"] or {}
    ids = [i for i in (params.get("source_id"), params.get("roads_source"),
                       params.get("outlines_source")) if i]
    rows = conn.execute("SELECT attribution FROM dataset_source WHERE id = ANY(%s) ORDER BY id",
                        (ids,)).fetchall()
    return " · ".join(r["attribution"] for r in rows)


def shared_view(conn: psycopg.Connection, token: str) -> dict:
    """What the link shows: the plan's name, the area, and the zones (one person's, or all)."""
    link = _link(conn, token)
    plan = service.get_territory_plan(conn, link["org_id"], link["plan_id"])
    aoi = conn.execute("SELECT name FROM aoi WHERE id = %s", (plan["aoi_id"],)).fetchone()
    features = plan["territories"]["features"]
    if link["member_id"] is not None:
        features = [f for f in features if f["properties"]["assignee_id"] == link["member_id"]]
    keep = ("idx", "name", "assignee", "assignee_color", "building_count", "place_count", "area_km2")
    return {
        "plan": {"name": plan["name"], "saved_at": plan["saved_at"]},
        "area": {"name": aoi["name"] if aoi else None},
        "member": {"name": link["member"], "color": link["color"]} if link["member_id"] else None,
        "zones": {"type": "FeatureCollection", "features": [
            {"type": "Feature", "geometry": f["geometry"],
             "properties": {k: f["properties"].get(k) for k in keep}} for f in features]},
        "attribution": _credit(conn, plan),
    }


def shared_kml(conn: psycopg.Connection, token: str) -> tuple[str, bytes]:
    view = shared_view(conn, token)
    link = _link(conn, token)
    plan = service.get_territory_plan(conn, link["org_id"], link["plan_id"])
    params = plan["params"] or {}
    credit = service.export_attribution(
        conn, [i for i in (params.get("source_id"), params.get("roads_source")) if i])
    title = " - ".join(x for x in (view["plan"]["name"], (view["member"] or {}).get("name")) if x)
    features = [{**f, "properties": {**f["properties"], "weight_value": None}}
                for f in view["zones"]["features"]]
    return "territory.kml", service._as_kml(title or "Territories", credit, features).encode()
