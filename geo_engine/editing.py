"""More of what a manager does with a plan: cut a zone in two, share the zones out evenly again,
keep a copy as a new version, and see what changed between two versions.

Cutting writes the pieces at once but keeps them out of the plan (territory.pending_since) until
the plan is saved, so the editor's "nothing is kept before Save" still holds. Rebalancing and
comparing write nothing.
"""
from __future__ import annotations

import json
from typing import Any

import numpy as np
import psycopg
import shapely

from geo_engine import service
from geo_engine import territories as terr
from geo_engine.planning import _clean_name, _member
from geo_engine.service import InvalidInput, NotFound

MAX_LINE_POINTS = 500
# A piece smaller than this is a sliver left by a line drawn along an edge, not a zone.
MIN_PIECE_KM2 = 0.0005
PENDING_TTL = "2 days"
PENDING_IDX_BASE = 100_000
# Zones closer than this (in degrees, about 20 m) count as neighbours when sharing zones out:
# outlines from different sources leave thin gaps between zones that do touch on the ground.
NEIGHBOUR_DEGREES = 0.0002


def _plan(conn: psycopg.Connection, org_id: int, plan_id: int) -> dict:
    row = conn.execute(
        """SELECT p.id, p.aoi_id, p.weight, p.params, p.name, p.saved_at, a.name AS aoi_name
           FROM territory_plan p JOIN aoi a ON a.id = p.aoi_id WHERE p.id = %s AND p.org_id = %s""",
        (plan_id, org_id),
    ).fetchone()
    if not row:
        raise NotFound("territory plan not found")
    return row


def _ids(values: Any, what: str, most: int = 200) -> list[int]:
    if not isinstance(values, list) or not 1 <= len(values) <= most:
        raise InvalidInput(f"{what} must list 1 to {most} zones")
    try:
        out = [int(v) for v in values]
    except (TypeError, ValueError):
        raise InvalidInput(f"{what} must be zone ids") from None
    if len(set(out)) != len(out):
        raise InvalidInput(f"{what} names a zone twice")
    return out


# ---------------------------------------------------------------- cut a zone in two

def _line(value: Any) -> str:
    if not isinstance(value, dict) or value.get("type") != "LineString":
        raise InvalidInput("line must be a GeoJSON LineString")
    coords = value.get("coordinates")
    if not isinstance(coords, list) or not 2 <= len(coords) <= MAX_LINE_POINTS:
        raise InvalidInput(f"a line has 2 to {MAX_LINE_POINTS} points")
    clean = []
    for pt in coords:
        try:
            x, y = float(pt[0]), float(pt[1])
        except (TypeError, ValueError, IndexError):
            raise InvalidInput("each point of the line is [longitude, latitude]") from None
        if not (-180 <= x <= 180 and -90 <= y <= 90):
            raise InvalidInput("a point of the line is off the map")
        clean.append([x, y])
    return json.dumps({"type": "LineString", "coordinates": clean})


_SPLIT_SQL = """
WITH z AS (SELECT ST_CollectionExtract(ST_MakeValid(ST_Union(geom)), 3) AS g
           FROM territory WHERE plan_id = %(plan)s AND id = ANY(%(members)s)),
     l AS (SELECT ST_SetSRID(ST_GeomFromGeoJSON(%(line)s), 4326) AS b),
     parts AS (SELECT (ST_Dump(ST_Split(z.g, l.b))).geom AS g FROM z, l)
SELECT ST_AsText(parts.g) AS wkt, ST_Intersects(parts.g, l.b) AS touched,
       ST_Area(parts.g::geography) / 1e6 AS km2
FROM parts, l
"""

_PIECE_SQL = """
WITH t AS (SELECT ST_Multi(ST_CollectionExtract(
                ST_MakeValid(ST_SetSRID(ST_GeomFromText(%(wkt)s), 4326)), 3)) AS g)
INSERT INTO territory (plan_id, idx, name, geom, building_count, place_count, weight_value,
                       pending_since)
SELECT %(plan)s,
       (SELECT greatest(coalesce(max(idx), 0), %(base)s) + 1 FROM territory
        WHERE plan_id = %(plan)s AND idx > %(base)s),
       %(name)s, t.g,
       (SELECT count(*) FROM building b WHERE b.source_id = %(source)s AND b.geom && t.g
           AND ST_Intersects(t.g, ST_PointOnSurface(b.geom))),
       (SELECT count(*) FROM place p WHERE p.geom && t.g AND ST_Intersects(t.g, p.geom)),
       0, now()
FROM t
RETURNING id, name, building_count, place_count, ST_Area(geom::geography) / 1e6 AS area_km2,
          ST_NumGeometries(geom) AS pieces, ST_AsGeoJSON(geom, 7)::json AS geometry
"""


def _weigh(conn: psycopg.Connection, weight: str, piece: dict, share: float,
           parent_weight: float, source_id: str) -> float:
    """The piece's weight on the plan's own measure, counted again where the engine can."""
    tid = piece["id"]
    if weight == "area":
        return float(piece["area_km2"])
    if weight == "buildings":
        return float(piece["building_count"])
    if weight == "places":
        return float(piece["place_count"])
    if weight == "footprint_area":
        row = conn.execute(
            """SELECT coalesce(sum(b.area_m2), 0) AS w FROM territory t JOIN building b
               ON b.source_id = %s AND b.geom && t.geom AND ST_Intersects(t.geom, ST_PointOnSurface(b.geom))
               WHERE t.id = %s""", (source_id, tid)).fetchone()
        return float(row["w"])
    return parent_weight * share


def _split_account_weights(conn: psycopg.Connection, plan: dict, pieces: list) -> np.ndarray:
    # Preview the block layout after cutting: existing blocks (or their remaining area) go
    # first, then the new fragments in block/piece order, as in planning._REHOME_BLOCKS_SQL.
    rows = conn.execute(
        "SELECT ST_AsBinary(geom) AS wkb FROM territory_block WHERE plan_id = %s ORDER BY idx",
        (plan["id"],),
    ).fetchall()
    blocks = [shapely.from_wkb(bytes(row["wkb"])) for row in rows]
    outside = shapely.difference(blocks, shapely.union_all(pieces))
    geoms = [geom for geom in outside if not geom.is_empty]
    # Array-to-array STRtree query orders neither the blocks nor the matching pieces.
    hits = shapely.STRtree(pieces).query(blocks, predicate="intersects")
    fragment_owners = []
    for block_idx, piece_idx in sorted(zip(*hits)):
        clipped = blocks[block_idx].intersection(pieces[piece_idx])
        polygons = [geom for geom in shapely.get_parts(clipped) if geom.area > 0]
        if polygons:
            geoms.append(shapely.union_all(polygons))
            fragment_owners.append(piece_idx)
    weights = service.account_weights(conn, plan["aoi_id"], geoms, plan["weight"])
    totals = np.zeros(len(pieces))
    if fragment_owners:
        np.add.at(totals, fragment_owners, weights[-len(fragment_owners):])
    return totals


def split_zone(conn: psycopg.Connection, org_id: int, plan_id: int, members: Any, line: Any,
               name: Any = None) -> dict:
    """Cut the zone made of `members` along a line drawn across it.

    Returns the pieces, each a new zone id the editor puts in place of the zone. They join the
    plan when it is saved with them; if it never is, they are removed after two days.
    """
    plan = _plan(conn, org_id, plan_id)
    members = _ids(members, "members")
    line = _line(line)
    base = _clean_name(name, "zone name") if name is not None else None
    found = conn.execute(
        """SELECT count(*) AS n, sum(weight_value) AS w, min(name) AS name
           FROM territory WHERE plan_id = %s AND id = ANY(%s)""", (plan_id, members)).fetchone()
    if found["n"] != len(members):
        raise InvalidInput("a zone is not in this plan")
    base = base or found["name"]
    conn.execute("DELETE FROM territory WHERE pending_since < now() - %s::interval", (PENDING_TTL,))

    rows = conn.execute(_SPLIT_SQL, {"plan": plan_id, "members": members, "line": line}).fetchall()
    cut = [r for r in rows if r["touched"] and r["km2"] >= MIN_PIECE_KM2]
    if len(cut) < 2:
        raise InvalidInput("the line does not cut this zone: draw it right across the zone, "
                           "starting and ending outside it")
    if len(cut) > 26:
        raise InvalidInput("that line cuts the zone into too many pieces; draw a simpler line")
    # Parts of the zone the line does not reach (an island, a sliver) go with the largest piece.
    shapes = [shapely.from_wkt(r["wkt"]) for r in cut]
    rest = [shapely.from_wkt(r["wkt"]) for r in rows if r not in cut]
    if rest:
        big = max(range(len(cut)), key=lambda i: cut[i]["km2"])
        shapes[big] = shapely.union_all([shapes[big], *rest])
    order = sorted(range(len(shapes)), key=lambda i: (-shapes[i].centroid.y, shapes[i].centroid.x))
    total_km2 = sum(float(r["km2"]) for r in rows) or 1.0

    source_id = (plan["params"] or {}).get("source_id") or service.DEFAULT_BUILDING_SOURCE
    account_weights = (_split_account_weights(conn, plan, [shapes[i] for i in order])
                       if plan["weight"] in service.ACCOUNT_WEIGHTS else None)
    pieces = []
    for n, i in enumerate(order):
        piece = conn.execute(_PIECE_SQL, {
            "wkt": shapes[i].wkt, "plan": plan_id, "base": PENDING_IDX_BASE,
            "name": f"{base[:195]} {chr(65 + n)}", "source": source_id}).fetchone()
        w = (float(account_weights[n]) if account_weights is not None
             else _weigh(conn, plan["weight"], piece, float(piece["area_km2"]) / total_km2,
                         float(found["w"] or 0), source_id))
        conn.execute("UPDATE territory SET weight_value = %s WHERE id = %s", (w, piece["id"]))
        piece["weight_value"] = w
        pieces.append(piece)
    conn.commit()
    return {"pieces": {"type": "FeatureCollection", "features": [
        {"type": "Feature", "id": p["id"], "geometry": p.pop("geometry"), "properties": p}
        for p in pieces]}}


# ---------------------------------------------------------------- share the zones out evenly

def rebalance(conn: psycopg.Connection, org_id: int, plan_id: int, zones: Any,
              member_ids: Any) -> dict:
    """Who should run each zone so that everyone carries about the same load, each person's zones
    touching one another. Zone shapes are not changed. Nothing is written.

    zones: [{"members": [territory ids], "value": number, "assignee_id": id | null}] (the editor's
    draft, which may hold merges and cut pieces not saved yet). member_ids: the people to share
    between. Where it can, a person keeps the zones they already have.
    """
    _plan(conn, org_id, plan_id)
    if not isinstance(zones, list) or not 1 <= len(zones) <= 200:
        raise InvalidInput("zones must list 1 to 200 zones")
    people = _ids(member_ids, "member_ids", 200) if member_ids else []
    if not people:
        raise InvalidInput("add salespeople to the team first")
    for pid in people:
        _member(conn, org_id, pid)
    if len(people) > len(zones):
        raise InvalidInput(f"{len(people)} people and {len(zones)} zones: everyone needs at least "
                           "one zone; cut zones in two or share between fewer people")
    flat, owner, values, current = [], [], [], []
    for n, z in enumerate(zones):
        if not isinstance(z, dict):
            raise InvalidInput(f"zone {n + 1} must be an object")
        ms = _ids(z.get("members"), f"zone {n + 1} members")
        try:
            v = float(z.get("value") or 0)
        except (TypeError, ValueError):
            raise InvalidInput(f"zone {n + 1}: value must be a number") from None
        if v < 0 or v != v or v == float("inf"):
            raise InvalidInput(f"zone {n + 1}: value must be zero or more")
        flat += ms
        owner += [n] * len(ms)
        values.append(v)
        current.append(z.get("assignee_id"))
    if len(set(flat)) != len(flat):
        raise InvalidInput("a territory is in two zones")
    rows = conn.execute(
        """SELECT z.i, ST_AsBinary(ST_Union(t.geom)) AS wkb
           FROM unnest(%s::bigint[], %s::int[]) AS z(tid, i)
           JOIN territory t ON t.id = z.tid AND t.plan_id = %s
           GROUP BY z.i ORDER BY z.i""",
        (flat, owner, plan_id),
    ).fetchall()
    found = conn.execute("SELECT count(*) AS n FROM territory WHERE plan_id = %s AND id = ANY(%s)",
                         (plan_id, flat)).fetchone()["n"]
    if found != len(flat) or len(rows) != len(zones):
        raise InvalidInput("a zone is not in this plan")
    geoms = [shapely.from_wkb(bytes(r["wkb"])) for r in rows]
    centres = np.array([[g.centroid.x, g.centroid.y] for g in geoms])
    centres[:, 0] *= float(np.cos(np.radians(centres[:, 1].mean())))
    tree = shapely.STRtree(geoms)
    adjacency: list[set[int]] = [set() for _ in geoms]
    for i, g in enumerate(geoms):
        for j in tree.query(g, predicate="dwithin", distance=NEIGHBOUR_DEGREES):
            if int(j) != i:
                adjacency[i].add(int(j))
                adjacency[int(j)].add(i)
    w = np.array(values)
    if w.sum() <= 0:
        raise InvalidInput("every zone counts zero on this measure; pick another one")
    try:
        parts = terr.group_blocks(centres, w, adjacency, len(people))
    except ValueError as exc:
        raise InvalidInput(str(exc)) from exc

    # Name each group after the person who already holds most of it, so the map moves as little
    # as possible.
    overlap = np.zeros((len(parts), len(people)))
    for p, part in enumerate(parts):
        for i in part:
            if current[i] in people:
                overlap[p, people.index(current[i])] += w[i] + 1e-9
    who: dict[int, int] = {}
    for flat_i in np.argsort(-overlap, axis=None, kind="stable"):
        p, m = divmod(int(flat_i), len(people))
        if p not in who and m not in who.values():
            who[p] = m
    free = [m for m in range(len(people)) if m not in who.values()]
    for p in range(len(parts)):
        if p not in who:
            who[p] = free.pop(0)

    assignment = [None] * len(zones)
    for p, part in enumerate(parts):
        for i in part:
            assignment[i] = people[who[p]]

    def spread(owners: list) -> float:
        totals = [float(sum(w[i] for i in range(len(zones)) if owners[i] == pid)) for pid in people]
        return terr.balance_ratio(totals)

    before, after = spread(current), spread(assignment)
    if after >= before - 1e-9 and all(c in people for c in current):
        # No better than what is on the map: leave it as it is.
        assignment, after = list(current), before
    return {"assignments": assignment, "moved": sum(1 for a, b in zip(assignment, current) if a != b),
            "max_deviation_before": before, "max_deviation_after": after}


# ---------------------------------------------------------------- versions

def copy_plan(conn: psycopg.Connection, org_id: int, plan_id: int, name: Any) -> dict:
    """A new plan, the same zones and people: start the next quarter from this one."""
    _plan(conn, org_id, plan_id)
    new_name = _clean_name(name, "plan name")
    with conn.transaction():
        new = conn.execute(
            """INSERT INTO territory_plan (org_id, aoi_id, k, weight, params, name, saved_at)
               SELECT org_id, aoi_id, k, weight, params || jsonb_build_object('copied_from', id), %s, now()
               FROM territory_plan WHERE id = %s RETURNING id""",
            (new_name, plan_id),
        ).fetchone()["id"]
        conn.execute(
            """INSERT INTO territory (plan_id, idx, name, geom, building_count, place_count,
                                      weight_value, assignee, assignee_id)
               SELECT %s, idx, name, geom, building_count, place_count, weight_value, assignee, assignee_id
               FROM territory WHERE plan_id = %s AND pending_since IS NULL""",
            (new, plan_id),
        )
        conn.execute(
            """INSERT INTO territory_block (plan_id, territory_id, idx, geom, weight_value)
               SELECT %s, nt.id, b.idx, b.geom, b.weight_value
               FROM territory_block b
               JOIN territory ot ON ot.id = b.territory_id
               JOIN territory nt ON nt.plan_id = %s AND nt.idx = ot.idx
               WHERE b.plan_id = %s""",
            (new, new, plan_id),
        )
        conn.execute("UPDATE territory_plan SET k = (SELECT count(*) FROM territory WHERE plan_id = %s) "
                     "WHERE id = %s", (new, new))
    conn.commit()
    return service.get_territory_plan(conn, org_id, new)


_COMPARE_SQL = """
WITH a AS (SELECT assignee_id, geom FROM territory WHERE plan_id = %(a)s AND pending_since IS NULL),
     b AS (SELECT assignee_id, geom FROM territory WHERE plan_id = %(b)s AND pending_since IS NULL),
     pairs AS (
        SELECT a.assignee_id AS from_id, b.assignee_id AS to_id,
               ST_CollectionExtract(ST_MakeValid(ST_Intersection(a.geom, b.geom)), 3) AS g
        FROM a JOIN b ON a.geom && b.geom AND ST_Intersects(a.geom, b.geom)
        WHERE a.assignee_id IS DISTINCT FROM b.assignee_id
     ),
     moved AS (
        SELECT from_id, to_id, ST_Multi(ST_Union(g)) AS g FROM pairs
        WHERE NOT ST_IsEmpty(g) GROUP BY from_id, to_id
     )
SELECT from_id, to_id, ST_Area(g::geography) / 1e6 AS area_km2,
       ST_AsGeoJSON(g, 6)::json AS geometry
FROM moved WHERE ST_Area(g::geography) > %(min_m2)s
ORDER BY area_km2 DESC
"""


def compare_plans(conn: psycopg.Connection, org_id: int, plan_id: int, other_id: int) -> dict:
    """What changed hands from plan `other_id` (before) to plan `plan_id` (after), per person.

    Measured on the saved zones of both plans; the ground that changed salesperson comes back as
    shapes, so the map can show it.
    """
    after = _plan(conn, org_id, plan_id)
    before = _plan(conn, org_id, other_id)
    moved = conn.execute(_COMPARE_SQL, {"a": other_id, "b": plan_id, "min_m2": 100}).fetchall()
    totals = conn.execute(
        """SELECT plan_id, assignee_id, sum(ST_Area(geom::geography)) / 1e6 AS km2, count(*) AS zones,
                  sum(building_count) AS buildings, sum(place_count) AS places
           FROM territory WHERE plan_id = ANY(%s) AND pending_since IS NULL
           GROUP BY plan_id, assignee_id""",
        ([plan_id, other_id],),
    ).fetchall()
    team = {m["id"]: m for m in conn.execute(
        "SELECT id, name, color FROM team_member WHERE org_id = %s", (org_id,)).fetchall()}
    people: dict[Any, dict] = {}

    def person(mid: Any) -> dict:
        if mid not in people:
            m = team.get(mid)
            people[mid] = {"member_id": mid, "name": m["name"] if m else None,
                           "color": m["color"] if m else None,
                           "before_km2": 0.0, "after_km2": 0.0, "before_zones": 0, "after_zones": 0,
                           "gained_km2": 0.0, "lost_km2": 0.0}
        return people[mid]

    for t in totals:
        p = person(t["assignee_id"])
        side = "after" if t["plan_id"] == plan_id else "before"
        p[f"{side}_km2"] = float(t["km2"])
        p[f"{side}_zones"] = int(t["zones"])
    for r in moved:
        person(r["to_id"])["gained_km2"] += float(r["area_km2"])
        person(r["from_id"])["lost_km2"] += float(r["area_km2"])
    return {
        "before": {"id": before["id"], "name": before["name"], "saved_at": before["saved_at"]},
        "after": {"id": after["id"], "name": after["name"], "saved_at": after["saved_at"]},
        "same_area": before["aoi_id"] == after["aoi_id"],
        "people": sorted(people.values(), key=lambda p: (p["name"] is None, (p["name"] or "").lower())),
        "changed_km2": sum(float(r["area_km2"]) for r in moved),
        "changes": {"type": "FeatureCollection", "features": [
            {"type": "Feature", "geometry": r["geometry"],
             "properties": {"from_id": r["from_id"], "to_id": r["to_id"],
                            "from": team.get(r["from_id"], {}).get("name"),
                            "to": team.get(r["to_id"], {}).get("name"),
                            "to_color": team.get(r["to_id"], {}).get("color"),
                            "area_km2": float(r["area_km2"])}}
            for r in moved]},
    }
