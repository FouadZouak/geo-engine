"""What a sales manager does with a plan once the engine has drawn it.

- The team: the customer's own salespeople, each with a colour for the map.
- Editing: the manager selects zones, merges some, deletes others, names them and gives each to
  a salesperson. The browser keeps those edits as a draft; save_plan applies them in one
  transaction and gives the plan a name. Nothing is written before the manager saves, so
  "cancel" is simply reloading the plan.
"""
from __future__ import annotations

import re
from typing import Any

import psycopg

from geo_engine import service
from geo_engine.service import InvalidInput, NotFound

MAX_TEAM = 500
MAX_NAME = 200
TEAM_COLORS = ("#2563eb", "#16a34a", "#d97706", "#dc2626", "#7c3aed", "#0891b2", "#db2777",
               "#65a30d", "#ea580c", "#4f46e5", "#0d9488", "#b45309", "#9333ea", "#be123c")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")


# ---------------------------------------------------------------- team

def _clean_name(value: Any, what: str) -> str:
    text = (value or "").strip() if isinstance(value, str) or value is None else None
    if text is None:
        raise InvalidInput(f"{what} must be text")
    if not text:
        raise InvalidInput(f"{what} is required")
    if len(text) > MAX_NAME:
        raise InvalidInput(f"{what} is longer than {MAX_NAME} characters")
    return text


def list_team(conn: psycopg.Connection, org_id: int) -> list[dict]:
    return conn.execute(
        "SELECT id, name, email, color FROM team_member WHERE org_id = %s ORDER BY lower(name), id",
        (org_id,),
    ).fetchall()


def add_team_member(conn: psycopg.Connection, org_id: int, name: str, email: str | None = None,
                    color: str | None = None) -> dict:
    name = _clean_name(name, "name")
    email = (email or "").strip() or None
    if email and (len(email) > 320 or not _EMAIL.match(email)):
        raise InvalidInput("email is not a valid address")
    count = conn.execute("SELECT count(*) AS n FROM team_member WHERE org_id = %s",
                         (org_id,)).fetchone()["n"]
    if count >= MAX_TEAM:
        raise InvalidInput(f"a team has at most {MAX_TEAM} people")
    if color is None:
        color = TEAM_COLORS[count % len(TEAM_COLORS)]
    elif not _COLOR.match(color):
        raise InvalidInput("color must look like #2563eb")
    try:
        row = conn.execute(
            """INSERT INTO team_member (org_id, name, email, color) VALUES (%s, %s, %s, %s)
               RETURNING id, name, email, color""",
            (org_id, name, email, color),
        ).fetchone()
    except psycopg.errors.UniqueViolation:
        conn.rollback()
        raise InvalidInput(f"'{name}' is already in the team") from None
    conn.commit()
    return row


def member_by_name(conn: psycopg.Connection, org_id: int, name: str) -> dict | None:
    """The team member of that name, added to the team if they are not in it yet.

    Typing a name on a zone is the same act as hiring: resolving it here is what stops one
    salesperson existing twice, as a team member and as free text on a zone.
    """
    if not (name or "").strip():
        return None
    name = _clean_name(name, "assignee")
    row = conn.execute(
        "SELECT id, name FROM team_member WHERE org_id = %s AND lower(name) = lower(%s)",
        (org_id, name),
    ).fetchone()
    return row or add_team_member(conn, org_id, name)


def remove_team_member(conn: psycopg.Connection, org_id: int, member_id: int) -> dict:
    """Their zones stay, unassigned (the foreign key sets them to NULL)."""
    row = conn.execute("SELECT id, name FROM team_member WHERE id = %s AND org_id = %s",
                       (member_id, org_id)).fetchone()
    if not row:
        raise NotFound("team member not found")
    freed = conn.execute(
        "UPDATE territory SET assignee = NULL WHERE assignee_id = %s", (member_id,)
    ).rowcount
    conn.execute("DELETE FROM team_member WHERE id = %s", (member_id,))
    conn.commit()
    return {"removed": row["name"], "zones_unassigned": freed}


def _member(conn: psycopg.Connection, org_id: int, member_id: Any) -> dict | None:
    if member_id is None:
        return None
    try:
        member_id = int(member_id)
    except (TypeError, ValueError):
        raise InvalidInput("assignee_id must be a number or null") from None
    row = conn.execute("SELECT id, name FROM team_member WHERE id = %s AND org_id = %s",
                       (member_id, org_id)).fetchone()
    if not row:
        raise InvalidInput(f"team member {member_id} is not in your team")
    return row


def assign_territory(conn: psycopg.Connection, org_id: int, territory_id: int,
                     member_id: int | None) -> dict:
    """Give one zone to a salesperson at once (null takes it back). Returns the whole plan."""
    row = conn.execute(
        """SELECT t.plan_id FROM territory t JOIN territory_plan p ON p.id = t.plan_id
           WHERE t.id = %s AND p.org_id = %s""",
        (territory_id, org_id),
    ).fetchone()
    if not row:
        raise NotFound("territory not found")
    member = _member(conn, org_id, member_id)
    conn.execute("UPDATE territory SET assignee_id = %s, assignee = %s WHERE id = %s",
                 (member["id"] if member else None, member["name"] if member else None, territory_id))
    conn.execute("UPDATE territory_plan SET updated_at = now() WHERE id = %s", (row["plan_id"],))
    conn.commit()
    return service.get_territory_plan(conn, org_id, row["plan_id"])


# ---------------------------------------------------------------- saving an edited plan

# Rebuilds one kept zone from the zones merged into it: the shape is their union, the weight their
# sum, and the counts are taken again from the layers, in the same way as at creation.
_MERGE_SQL = """
    WITH m AS (
        SELECT ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_Union(geom)), 3)) AS g,
               sum(weight_value) AS w
        FROM territory WHERE id = ANY(%(members)s)
    )
    UPDATE territory SET geom = m.g, weight_value = m.w,
        building_count = (SELECT count(*) FROM building b WHERE b.source_id = %(source)s
                            AND b.geom && m.g AND ST_Intersects(m.g, ST_PointOnSurface(b.geom))),
        place_count = (SELECT count(*) FROM place p WHERE p.geom && m.g AND ST_Intersects(m.g, p.geom))
    FROM m WHERE territory.id = %(keep)s
"""


# Blocks of a dropped zone that lie inside a kept one (the pieces of a zone cut in two) are cut by
# the kept zones' outlines and moved to them. Weight is shared by area unless it will be
# recalculated from accounts. A deleted zone's blocks go with it.
_REHOME_BLOCKS_SQL = """
    WITH src AS (SELECT idx, geom, weight_value, ST_Area(geom::geography) AS a
                 FROM territory_block WHERE plan_id = %(plan)s AND territory_id = ANY(%(dropped)s)),
    cut AS (
        SELECT s.idx AS bidx, t.id AS tid, s.weight_value, s.a,
               ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_Intersection(s.geom, t.geom)), 3)) AS g
        FROM src s JOIN territory t ON t.id = ANY(%(kept)s) AND t.geom && s.geom
                                       AND ST_Intersects(t.geom, s.geom)
    ),
    top AS (SELECT coalesce(max(idx), 0) AS m FROM territory_block WHERE plan_id = %(plan)s)
    INSERT INTO territory_block (plan_id, territory_id, idx, geom, weight_value)
    SELECT %(plan)s, cut.tid, top.m + row_number() OVER (ORDER BY cut.bidx, cut.tid), cut.g,
           coalesce(cut.weight_value * ST_Area(cut.g::geography) / nullif(cut.a, 0), 0)
    FROM cut, top
    WHERE NOT ST_IsEmpty(cut.g) AND ST_Area(cut.g::geography) > %(min_m2)s
"""


def save_plan(conn: psycopg.Connection, org_id: int, plan_id: int, name: Any,
              zones: Any) -> dict:
    """Apply the manager's edits and save the plan under a name, all or nothing.

    zones: the zones to keep, in display order, each
        {"members": [territory ids], "name": str, "assignee_id": int | null}
    A zone with several members is a merge. A territory of the plan named in no zone is deleted.
    """
    plan_name = _clean_name(name, "plan name")
    plan = conn.execute(
        "SELECT id, params, weight FROM territory_plan WHERE id = %s AND org_id = %s", (plan_id, org_id)
    ).fetchone()
    if not plan:
        raise NotFound("territory plan not found")
    if not isinstance(zones, list) or not zones:
        raise InvalidInput("a plan keeps at least one zone")
    existing = {r["id"]: r for r in conn.execute(
        "SELECT id, idx, pending_since IS NOT NULL AS pending FROM territory WHERE plan_id = %s",
        (plan_id,)).fetchall()}

    seen: set[int] = set()
    cleaned = []
    for n, zone in enumerate(zones, start=1):
        if not isinstance(zone, dict):
            raise InvalidInput(f"zone {n} must be an object")
        members = zone.get("members")
        if not isinstance(members, list) or not members:
            raise InvalidInput(f"zone {n} has no member")
        try:
            members = [int(m) for m in members]
        except (TypeError, ValueError):
            raise InvalidInput(f"zone {n}: members must be territory ids") from None
        for m in members:
            if m not in existing:
                raise InvalidInput(f"zone {n}: territory {m} is not in this plan")
            if m in seen:
                raise InvalidInput(f"territory {m} is in two zones")
            seen.add(m)
        member = _member(conn, org_id, zone.get("assignee_id"))
        cleaned.append({
            # the merged zone keeps the id of its first member in the plan's order
            "keep": min(members, key=lambda m: existing[m]["idx"]),
            "members": members,
            "name": _clean_name(zone.get("name"), f"zone {n} name"),
            "member": member,
        })
    if len(cleaned) > 200:
        raise InvalidInput("a plan has at most 200 zones")

    source_id = (plan["params"] or {}).get("source_id") or service.DEFAULT_BUILDING_SOURCE
    account_plan = plan["weight"] in service.ACCOUNT_WEIGHTS
    merged = deleted = 0
    with conn.transaction():
        for z in cleaned:
            others = [m for m in z["members"] if m != z["keep"]]
            if not others:
                continue
            merged += len(others)
            conn.execute(_MERGE_SQL, {"members": z["members"], "source": source_id, "keep": z["keep"]})
            conn.execute("UPDATE territory_block SET territory_id = %s WHERE territory_id = ANY(%s)",
                         (z["keep"], others))
            conn.execute("DELETE FROM territory WHERE id = ANY(%s)", (others,))
        dropped = [t for t in existing if t not in seen]
        if dropped:
            # A zone cut in two in the editor is dropped and its pieces kept: its road blocks are
            # cut along the same line and go to the pieces, so a block can still be moved later.
            conn.execute(_REHOME_BLOCKS_SQL, {"plan": plan_id, "dropped": dropped,
                                              "kept": [z["keep"] for z in cleaned],
                                              "min_m2": 0 if account_plan else 1})
            deleted = len([t for t in dropped if not existing[t]["pending"]])
            conn.execute("DELETE FROM territory WHERE id = ANY(%s)", (dropped,))
        conn.execute("UPDATE territory SET pending_since = NULL WHERE plan_id = %s", (plan_id,))
        # (plan_id, idx) is unique: park every idx out of the way before numbering 1..n again
        conn.execute("UPDATE territory SET idx = -idx WHERE plan_id = %s", (plan_id,))
        for i, z in enumerate(cleaned, start=1):
            m = z["member"]
            conn.execute(
                """UPDATE territory SET idx = %s, name = %s, assignee_id = %s, assignee = %s
                   WHERE id = %s""",
                (i, z["name"], m["id"] if m else None, m["name"] if m else None, z["keep"]),
            )
        if account_plan and (merged or deleted):
            service.refresh_account_weights(conn, org_id, plan_id)
        conn.execute(
            """UPDATE territory_plan SET name = %s, k = %s, saved_at = now(), updated_at = now()
               WHERE id = %s""",
            (plan_name, len(cleaned), plan_id),
        )
    conn.commit()
    out = service.get_territory_plan(conn, org_id, plan_id)
    out["changes"] = {"merged": merged, "deleted": deleted, "zones": len(cleaned)}
    return out


def delete_plan(conn: psycopg.Connection, org_id: int, plan_id: int) -> dict:
    row = conn.execute("DELETE FROM territory_plan WHERE id = %s AND org_id = %s RETURNING id",
                       (plan_id, org_id)).fetchone()
    if not row:
        raise NotFound("territory plan not found")
    conn.commit()
    return {"deleted": plan_id}


# ---------------------------------------------------------------- zones from named neighbourhoods

MIN_ZONE_KM2 = 0.01
# Whatever the named outlines leave uncovered becomes one zone of its own when it is at least this
# big, so the plan still covers the whole area.
MIN_REST_KM2 = 0.05

_NEIGHBOURHOOD_SQL = """
WITH a AS (SELECT geom FROM aoi WHERE id = %(aoi_id)s AND org_id = %(org_id)s),
clipped AS (
    SELECT d.name, ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_Intersection(d.geom, a.geom)), 3)) AS g
    FROM division d, a
    WHERE d.subtype = %(subtype)s AND d.geom && a.geom AND ST_Intersects(d.geom, a.geom)
)
SELECT name, ST_AsText(g) AS wkt, ST_Area(g::geography) / 1e6 AS km2
FROM clipped
WHERE NOT ST_IsEmpty(g) AND ST_Area(g::geography) / 1e6 >= %(min_km2)s
ORDER BY name
"""

_REST_SQL = """
WITH a AS (SELECT geom FROM aoi WHERE id = %(aoi_id)s AND org_id = %(org_id)s),
d AS (SELECT ST_Union(ST_GeomFromText(w, 4326)) AS g FROM unnest(%(wkts)s::text[]) AS w),
r AS (SELECT ST_Multi(ST_CollectionExtract(ST_MakeValid(
               CASE WHEN d.g IS NULL THEN a.geom ELSE ST_Difference(a.geom, d.g) END), 3)) AS g
      FROM a, d)
SELECT ST_AsText(g) AS wkt, ST_Area(g::geography) / 1e6 AS km2 FROM r WHERE NOT ST_IsEmpty(g)
"""


def create_neighbourhood_plan(conn: psycopg.Connection, org_id: int, aoi_id: int,
                              subtype: str = "neighborhood") -> dict:
    """One zone per named neighbourhood (Overture divisions, ODbL) inside the area.

    The outlines are downloaded for the area's box if they are not there yet. A manager then
    merges, deletes and renames them like any other plan.
    """
    from geo_engine.sources import DIVISION_SUBTYPES

    if subtype not in DIVISION_SUBTYPES:
        raise InvalidInput(f"subtype must be one of {DIVISION_SUBTYPES}")
    aoi = service.get_aoi(conn, org_id, aoi_id)
    xs = [pt[0] for ring in _rings(aoi["geometry"]) for pt in ring]
    ys = [pt[1] for ring in _rings(aoi["geometry"]) for pt in ring]
    service.find_divisions(conn, (min(xs), min(ys), max(xs), max(ys)), subtype, 1)  # loads if needed
    rows = conn.execute(_NEIGHBOURHOOD_SQL, {"aoi_id": aoi_id, "org_id": org_id, "subtype": subtype,
                                             "min_km2": MIN_ZONE_KM2}).fetchall()
    if not rows:
        raise InvalidInput("no named area of that kind inside this area; try another kind, "
                           "or cut it along the roads instead")
    items = [(r["name"], r["wkt"], float(r["km2"])) for r in rows]
    rest = conn.execute(_REST_SQL, {"aoi_id": aoi_id, "org_id": org_id,
                                    "wkts": [r["wkt"] for r in rows]}).fetchone()
    if rest and rest["km2"] >= MIN_REST_KM2:
        items.append(("Rest of the area", rest["wkt"], float(rest["km2"])))
    if len(items) > 200:
        raise InvalidInput(f"{len(items)} zones; the limit is 200. Pick a wider kind of area.")
    source_id = service._source_for(aoi, None)
    return service._save_plan(
        conn, org_id, aoi_id, "area",
        {"method": "neighbourhoods", "subtype": subtype, "source_id": source_id,
         "outlines_source": "overture-divisions", "outlines_licence": "ODbL-1.0"},
        source_id, items,
    )


def _rings(geometry: dict) -> list:
    if geometry["type"] == "Polygon":
        return geometry["coordinates"]
    return [ring for poly in geometry["coordinates"] for ring in poly]


def union_preview(conn: psycopg.Connection, org_id: int, plan_id: int, members: Any) -> dict:
    """The outline a merge would give, without saving anything: the editor shows it at once
    instead of the members' inner borders. Read-only."""
    if not isinstance(members, list) or not 1 <= len(members) <= 200:
        raise InvalidInput("members must list 1 to 200 zones")
    try:
        members = sorted({int(m) for m in members})
    except (TypeError, ValueError):
        raise InvalidInput("members must be zone ids") from None
    if not conn.execute("SELECT 1 FROM territory_plan WHERE id = %s AND org_id = %s",
                        (plan_id, org_id)).fetchone():
        raise NotFound("territory plan not found")
    row = conn.execute(
        """SELECT count(*) AS n,
                  ST_AsGeoJSON(ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_Union(geom)), 3)), 7)::json AS geometry,
                  ST_NumGeometries(ST_Union(geom)) AS pieces
           FROM territory WHERE plan_id = %s AND id = ANY(%s)""",
        (plan_id, members),
    ).fetchone()
    if row["n"] != len(members):
        raise InvalidInput("a zone is not in this plan")
    return {"geometry": row["geometry"], "pieces": row["pieces"]}
