"""Service layer shared by the REST API, the MCP server and the CLI.

Every function takes the caller's org_id: tenant data (AOIs, territories, validations) is only
read or written for that organisation. Reference layers (building, place, road) are shared.
All numbers come from SQL / geometry code, never from a language model (ADR-006).
"""
from __future__ import annotations

import csv
import io
import json
from typing import Any
from xml.sax.saxutils import escape

import numpy as np
import psycopg
from pyproj import Transformer
from shapely.geometry import MultiPolygon, Polygon, mapping, shape
import shapely

from geo_engine import territories as terr
from geo_engine.sources import DIVISION_SUBTYPES, OVERTURE_RELEASE

MAX_AOI_KM2 = 500.0
# Ingest downloads the AOI's bounding box, not the AOI itself. A MultiPolygon of two small parts
# far apart stays under MAX_AOI_KM2 while its box covers a whole region, so cap the box as well.
MAX_AOI_BBOX_KM2 = 2 * MAX_AOI_KM2
DEFAULT_BUILDING_SOURCE = "ms-buildings"
WEIGHTS = ("buildings", "footprint_area", "places")
# Overture transportation classes, widest roads first. A sector plan cuts the AOI along every road
# of the chosen level, so the shorter the list, the larger the sectors.
ROAD_LEVELS: dict[str, tuple[str, ...]] = {
    "motorway": ("motorway", "trunk"),
    "main": ("motorway", "trunk", "primary"),
    "secondary": ("motorway", "trunk", "primary", "secondary"),
    "tertiary": ("motorway", "trunk", "primary", "secondary", "tertiary"),
    "street": ("motorway", "trunk", "primary", "secondary", "tertiary",
               "residential", "unclassified", "living_street"),
}
MIN_SECTOR_KM2 = 0.01
VALIDATION_STATUSES = ("accepted", "corrected", "rejected")


class NotFound(LookupError):
    pass


class InvalidInput(ValueError):
    pass


def _reproject(geom, transformer: Transformer):
    def fn(coords: np.ndarray) -> np.ndarray:
        x, y = transformer.transform(coords[:, 0], coords[:, 1])
        return np.column_stack([x, y])

    return shapely.transform(geom, fn)


def utm_epsg(lon: float, lat: float) -> int:
    zone = int((lon + 180) // 6) + 1
    return (32600 if lat >= 0 else 32700) + zone


def _as_multipolygon(geom: Any) -> MultiPolygon:
    if isinstance(geom, Polygon):
        return MultiPolygon([geom])
    if isinstance(geom, MultiPolygon):
        return geom
    polys = [g for g in getattr(geom, "geoms", []) if isinstance(g, Polygon) and not g.is_empty]
    for g in getattr(geom, "geoms", []):
        if isinstance(g, MultiPolygon):
            polys.extend(g.geoms)
    return MultiPolygon(polys)


# ---------------------------------------------------------------- sources

def list_sources(conn: psycopg.Connection) -> list[dict]:
    return conn.execute(
        """SELECT id, name, provider, licence, licence_domain, url, attribution, release,
                  ai_processing_allowed, ai_training_allowed, retrieved_at
           FROM dataset_source ORDER BY licence_domain DESC, id"""
    ).fetchall()


def _source_for(aoi: dict, source_id: str | None) -> str:
    """The building layer asked for, else the AOI's default (set after ingest), else Microsoft."""
    return source_id or aoi.get("default_building_source") or DEFAULT_BUILDING_SOURCE


def _check_source(conn: psycopg.Connection, source_id: str) -> dict:
    row = conn.execute("SELECT id, licence, licence_domain, attribution FROM dataset_source WHERE id = %s",
                       (source_id,)).fetchone()
    if not row:
        raise InvalidInput(f"unknown source '{source_id}'")
    return row


# ---------------------------------------------------------------- AOIs

def create_aoi(conn: psycopg.Connection, org_id: int, name: str, geometry: dict) -> dict:
    name = (name or "").strip()
    if not name or len(name) > 200:
        raise InvalidInput("name is required (max 200 characters)")
    try:
        geom = shape(geometry)
    except Exception as exc:  # noqa: BLE001 - any parse failure is a client error
        raise InvalidInput(f"invalid GeoJSON geometry: {exc}") from exc
    if geom.geom_type not in ("Polygon", "MultiPolygon") or geom.is_empty:
        raise InvalidInput("geometry must be a non-empty Polygon or MultiPolygon")
    minx, miny, maxx, maxy = geom.bounds
    if not (-180 <= minx <= maxx <= 180 and -90 <= miny <= maxy <= 90):
        raise InvalidInput("coordinates must be longitude/latitude (EPSG:4326)")
    row = conn.execute(
        """WITH g AS (SELECT ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326)), 3)) AS geom)
           SELECT geom, ST_Area(geom::geography) / 1e6 AS area_km2,
                  ST_Area(ST_Envelope(geom)::geography) / 1e6 AS bbox_km2 FROM g""",
        (json.dumps(mapping(geom)),),
    ).fetchone()
    if row["area_km2"] <= 0:
        raise InvalidInput("geometry has no area")
    if row["area_km2"] > MAX_AOI_KM2:
        raise InvalidInput(f"AOI is {row['area_km2']:.1f} km²; the PoC limit is {MAX_AOI_KM2:.0f} km²")
    if row["bbox_km2"] > MAX_AOI_BBOX_KM2:
        raise InvalidInput(
            f"the box around this AOI is {row['bbox_km2']:.1f} km²; the PoC limit is "
            f"{MAX_AOI_BBOX_KM2:.0f} km², because that box is what gets downloaded")
    out = conn.execute(
        """INSERT INTO aoi (org_id, name, geom, area_km2) VALUES (%s, %s, %s, %s)
           RETURNING id, name, area_km2, created_at""",
        (org_id, name, row["geom"], row["area_km2"]),
    ).fetchone()
    conn.commit()
    return out


def list_aois(conn: psycopg.Connection, org_id: int) -> list[dict]:
    return conn.execute(
        "SELECT id, name, area_km2, default_building_source, created_at FROM aoi WHERE org_id = %s ORDER BY id",
        (org_id,),
    ).fetchall()


def get_aoi(conn: psycopg.Connection, org_id: int, aoi_id: int) -> dict:
    row = conn.execute(
        """SELECT id, name, area_km2, default_building_source, created_at, ST_AsGeoJSON(geom)::json AS geometry,
                  ST_X(ST_Centroid(geom)) AS lon, ST_Y(ST_Centroid(geom)) AS lat
           FROM aoi WHERE id = %s AND org_id = %s""",
        (aoi_id, org_id),
    ).fetchone()
    if not row:
        raise NotFound("aoi not found")
    return row


# ---------------------------------------------------------------- statistics

def aoi_stats(conn: psycopg.Connection, org_id: int, aoi_id: int) -> dict:
    aoi = get_aoi(conn, org_id, aoi_id)
    area = aoi["area_km2"]
    buildings = conn.execute(
        """SELECT b.source_id, s.licence, s.licence_domain,
                  count(*) AS count,
                  sum(b.area_m2) AS footprint_m2,
                  avg(b.area_m2) AS mean_m2,
                  percentile_cont(0.5) WITHIN GROUP (ORDER BY b.area_m2) AS median_m2,
                  count(*) FILTER (WHERE b.area_m2 < 100) AS lt_100,
                  count(*) FILTER (WHERE b.area_m2 >= 100 AND b.area_m2 < 500) AS m100_500,
                  count(*) FILTER (WHERE b.area_m2 >= 500 AND b.area_m2 < 2000) AS m500_2000,
                  count(*) FILTER (WHERE b.area_m2 >= 2000) AS gte_2000,
                  count(b.height_m) AS with_height,
                  avg(b.height_m) AS mean_height_m
           FROM building b JOIN dataset_source s ON s.id = b.source_id, aoi a
           WHERE a.id = %s AND a.org_id = %s
             AND b.geom && a.geom AND ST_Intersects(a.geom, ST_PointOnSurface(b.geom))
           GROUP BY b.source_id, s.licence, s.licence_domain
           ORDER BY s.licence_domain DESC, b.source_id""",
        (aoi_id, org_id),
    ).fetchall()
    for b in buildings:
        b["density_per_km2"] = b["count"] / area
        b["built_up_ratio"] = (b["footprint_m2"] or 0) / (area * 1e6)
        b["size_classes_m2"] = {"<100": b.pop("lt_100"), "100-500": b.pop("m100_500"),
                                "500-2000": b.pop("m500_2000"), ">=2000": b.pop("gte_2000")}
    places = conn.execute(
        """SELECT coalesce(p.category, 'unknown') AS category, count(*) AS count
           FROM place p, aoi a WHERE a.id = %s AND a.org_id = %s AND ST_Intersects(a.geom, p.geom)
           GROUP BY 1 ORDER BY 2 DESC, 1""",
        (aoi_id, org_id),
    ).fetchall()
    roads = conn.execute(
        """SELECT coalesce(r.class, 'unknown') AS class,
                  sum(ST_Length(ST_Intersection(r.geom, a.geom)::geography)) / 1000 AS length_km
           FROM road r, aoi a WHERE a.id = %s AND a.org_id = %s AND ST_Intersects(a.geom, r.geom)
           GROUP BY 1 ORDER BY 2 DESC""",
        (aoi_id, org_id),
    ).fetchall()
    road_km = sum(r["length_km"] or 0 for r in roads)
    return {
        "aoi": {"id": aoi["id"], "name": aoi["name"], "area_km2": area},
        "buildings_by_source": buildings,
        "places": {"total": sum(p["count"] for p in places), "by_category": places[:25],
                   "source": "overture-places", "licence": "CDLA-Permissive-2.0"},
        "roads": {"total_km": road_km, "density_km_per_km2": road_km / area, "by_class": roads,
                  "source": "overture-roads", "licence": "ODbL-1.0"},
        "method": "Counts use each building's point-on-surface inside the AOI; areas are geodesic (PostGIS geography).",
    }


# ---------------------------------------------------------------- buildings

def buildings_geojson(conn: psycopg.Connection, org_id: int, aoi_id: int,
                      source_id: str | None = None, limit: int = 5000) -> dict:
    source_id = _source_for(get_aoi(conn, org_id, aoi_id), source_id)
    src = _check_source(conn, source_id)
    limit = max(1, min(int(limit), 50000))
    rows = conn.execute(
        """SELECT b.id, b.area_m2, b.height_m, b.confidence,
                  coalesce(v.status, 'unreviewed') AS validation_status,
                  ST_AsGeoJSON(coalesce(v.geom_after, b.geom), 7)::json AS geometry
           FROM building b
           JOIN aoi a ON a.id = %s AND a.org_id = %s
           LEFT JOIN LATERAL (
               SELECT status, geom_after FROM validation_record vr
               WHERE vr.building_id = b.id AND vr.org_id = a.org_id
               ORDER BY vr.created_at DESC, vr.id DESC LIMIT 1) v ON true
           WHERE b.source_id = %s AND b.geom && a.geom AND ST_Intersects(a.geom, ST_PointOnSurface(b.geom))
           ORDER BY b.id LIMIT %s""",
        (aoi_id, org_id, source_id, limit + 1),
    ).fetchall()
    truncated = len(rows) > limit
    feats = [{"type": "Feature", "id": r["id"], "geometry": r.pop("geometry"), "properties": r}
             for r in rows[:limit]]
    return {
        "type": "FeatureCollection",
        "features": feats,
        "truncated": truncated,
        "provenance": {"source": src["id"], "licence": src["licence"],
                       "licence_domain": src["licence_domain"], "attribution": src["attribution"]},
    }


def validate_building(conn: psycopg.Connection, org_id: int, building_id: int, status: str,
                      user_label: str, geometry: dict | None = None, note: str | None = None) -> dict:
    if status not in VALIDATION_STATUSES:
        raise InvalidInput(f"status must be one of {VALIDATION_STATUSES}")
    if not (user_label or "").strip():
        raise InvalidInput("user is required")
    if (status == "corrected") != (geometry is not None):
        raise InvalidInput("a geometry is required for 'corrected' and only for it")
    if not conn.execute("SELECT 1 FROM building WHERE id = %s", (building_id,)).fetchone():
        raise NotFound("building not found")
    geom_sql = "NULL"
    params: list[Any] = [org_id, building_id, status, user_label.strip()]
    if geometry is not None:
        try:
            g = shape(geometry)
        except Exception as exc:  # noqa: BLE001 - any parse failure is a client error
            raise InvalidInput(f"invalid GeoJSON geometry: {exc}") from exc
        if g.geom_type not in ("Polygon", "MultiPolygon") or g.is_empty or not g.is_valid:
            raise InvalidInput("corrected geometry must be a valid Polygon or MultiPolygon")
        geom_sql = "ST_Multi(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326))"
        params.append(json.dumps(mapping(g)))
    params.append(note)
    row = conn.execute(
        f"""INSERT INTO validation_record (org_id, building_id, status, user_label, geom_after, note)
            VALUES (%s, %s, %s, %s, {geom_sql}, %s)
            RETURNING id, building_id, status, user_label, created_at""",
        params,
    ).fetchone()
    conn.commit()
    return row


def building_history(conn: psycopg.Connection, org_id: int, building_id: int) -> dict:
    original = conn.execute(
        "SELECT id, source_id, area_m2, ST_AsGeoJSON(geom, 7)::json AS geometry FROM building WHERE id = %s",
        (building_id,),
    ).fetchone()
    if not original:
        raise NotFound("building not found")
    records = conn.execute(
        """SELECT id, status, user_label, note, created_at, ST_AsGeoJSON(geom_after, 7)::json AS geometry
           FROM validation_record WHERE org_id = %s AND building_id = %s ORDER BY created_at, id""",
        (org_id, building_id),
    ).fetchall()
    return {"original": original, "validations": records}


# ------------------------------------------------------------------ divisions

# A division search downloads the rectangle the user is looking at, so cap it like an ingest bbox.
MAX_DIVISION_VIEW_DEGREES = 2.0


def _view_bbox(bbox: Any) -> tuple[float, float, float, float]:
    try:
        x0, y0, x1, y1 = (float(v) for v in bbox)
    except (TypeError, ValueError):
        raise InvalidInput("bbox must be four numbers: west,south,east,north") from None
    if not (x0 < x1 and y0 < y1):
        raise InvalidInput("bbox must be west,south,east,north, with west < east and south < north")
    if not (-180 <= x0 and x1 <= 180 and -90 <= y0 and y1 <= 90):
        raise InvalidInput("bbox lies outside the world")
    if max(x1 - x0, y1 - y0) > MAX_DIVISION_VIEW_DEGREES:
        raise InvalidInput(f"this view spans more than {MAX_DIVISION_VIEW_DEGREES:.0f} degrees of "
                           "longitude or latitude; zoom in before searching")
    return x0, y0, x1, y1


def find_divisions(conn: psycopg.Connection, bbox: Any, subtype: str | None = None,
                   limit: int = 200) -> dict:
    """The named outlines covering a map view, as GeoJSON.

    Downloaded once per rectangle (recorded in ingest_coverage, shared by every organisation) and
    served from the database afterwards, so looking at the same city twice costs nothing.
    """
    x0, y0, x1, y1 = _view_bbox(bbox)
    if subtype is not None and subtype not in DIVISION_SUBTYPES:
        raise InvalidInput(f"subtype must be one of {DIVISION_SUBTYPES}")
    limit = max(1, min(int(limit), 500))
    wkt = f"POLYGON(({x0} {y0},{x1} {y0},{x1} {y1},{x0} {y1},{x0} {y0}))"
    covered = conn.execute(
        """SELECT 1 FROM ingest_coverage
           WHERE source_group = 'divisions' AND release IS NOT DISTINCT FROM %s
                 AND ST_Covers(geom, ST_GeomFromText(%s, 4326)) LIMIT 1""",
        (OVERTURE_RELEASE, wkt),
    ).fetchone()
    if not covered:
        from geo_engine.ingest import overture

        overture.ingest_divisions(conn, (x0, y0, x1, y1))
        conn.execute(
            """INSERT INTO ingest_coverage (source_group, geom, release)
               VALUES ('divisions', ST_GeomFromText(%s, 4326), %s)""",
            (wkt, OVERTURE_RELEASE),
        )
        conn.commit()
    rows = conn.execute(
        f"""SELECT id, name, subtype, country, region, area_km2, ST_AsGeoJSON(geom) AS gj
            FROM division
            WHERE subtype = ANY(%s) AND geom && ST_GeomFromText(%s, 4326)
                  AND ST_Intersects(geom, ST_GeomFromText(%s, 4326))
            ORDER BY area_km2 ASC LIMIT {limit}""",
        ([subtype] if subtype else list(DIVISION_SUBTYPES), wkt, wkt),
    ).fetchall()
    return {
        "type": "FeatureCollection",
        "attribution": "© OpenStreetMap contributors, © Overture Maps Foundation (ODbL)",
        "features": [
            {"type": "Feature", "geometry": json.loads(r["gj"]),
             "properties": {"division_id": r["id"], "name": r["name"], "subtype": r["subtype"],
                            "country": r["country"], "region": r["region"],
                            "area_km2": r["area_km2"],
                            "too_large": r["area_km2"] > MAX_AOI_KM2}}
            for r in rows
        ],
    }


def create_aoi_from_division(conn: psycopg.Connection, org_id: int, division_id: int,
                             name: str | None = None) -> dict:
    """Turn a named outline into this organisation's AOI: the engine draws the contour, not the user."""
    row = conn.execute(
        "SELECT name, area_km2, ST_AsGeoJSON(geom) AS gj FROM division WHERE id = %s",
        (division_id,),
    ).fetchone()
    if not row:
        raise NotFound("division not found; search this view again")
    # create_aoi applies MAX_AOI_KM2 and the bounding-box cap, and says so in its own words.
    return create_aoi(conn, org_id, name or row["name"], json.loads(row["gj"]))


# ---------------------------------------------------------------- territories

def create_territories(conn: psycopg.Connection, org_id: int, aoi_id: int, k: int,
                       weight: str = "buildings", source_id: str | None = None) -> dict:
    if weight not in WEIGHTS:
        raise InvalidInput(f"weight must be one of {WEIGHTS}")
    if not 1 <= int(k) <= terr.MAX_K:
        raise InvalidInput(f"k must be between 1 and {terr.MAX_K}")
    aoi = get_aoi(conn, org_id, aoi_id)
    source_id = _source_for(aoi, source_id)
    _check_source(conn, source_id)
    epsg = utm_epsg(aoi["lon"], aoi["lat"])
    to_utm = Transformer.from_crs(4326, epsg, always_xy=True)
    to_wgs = Transformer.from_crs(epsg, 4326, always_xy=True)
    aoi_utm = _reproject(shape(aoi["geometry"]), to_utm)

    if weight == "places":
        rows = conn.execute(
            """SELECT ST_X(p.geom) AS x, ST_Y(p.geom) AS y, 1.0 AS w
               FROM place p JOIN aoi a ON a.id = %s WHERE ST_Intersects(a.geom, p.geom)""",
            (aoi_id,),
        ).fetchall()
    else:
        w_expr = "1.0" if weight == "buildings" else "b.area_m2"
        rows = conn.execute(
            f"""SELECT ST_X(c) AS x, ST_Y(c) AS y, {w_expr} AS w
                FROM (SELECT ST_PointOnSurface(b.geom) AS c, b.area_m2 FROM building b
                      JOIN aoi a ON a.id = %s
                      WHERE b.source_id = %s AND b.geom && a.geom) b
                JOIN aoi a ON a.id = %s WHERE ST_Intersects(a.geom, c)""",
            (aoi_id, source_id, aoi_id),
        ).fetchall()
    if rows:
        lon = np.array([r["x"] for r in rows])
        lat = np.array([r["y"] for r in rows])
        xs, ys = to_utm.transform(lon, lat)
        pts = np.column_stack([xs, ys])
        ws = np.array([float(r["w"]) for r in rows])
    else:
        pts, ws = np.zeros((0, 2)), np.zeros(0)

    parts = terr.generate(aoi_utm, pts, ws, int(k))
    plan = conn.execute(
        """INSERT INTO territory_plan (org_id, aoi_id, k, weight, params)
           VALUES (%s, %s, %s, %s, %s) RETURNING id, created_at""",
        (org_id, aoi_id, int(k), weight, json.dumps({"source_id": source_id, "epsg": epsg,
                                                      "method": "weighted recursive bisection"})),
    ).fetchone()
    for i, part in enumerate(parts, start=1):
        geom = _as_multipolygon(_reproject(part, to_wgs))
        conn.execute(
            """WITH t AS (SELECT ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_SetSRID(ST_GeomFromText(%s), 4326)), 3)) AS g)
               INSERT INTO territory (plan_id, idx, name, geom, building_count, place_count, weight_value)
               SELECT %s, %s, %s, t.g,
                      (SELECT count(*) FROM building b WHERE b.source_id = %s AND b.geom && t.g
                          AND ST_Intersects(t.g, ST_PointOnSurface(b.geom))),
                      (SELECT count(*) FROM place p WHERE ST_Intersects(t.g, p.geom)),
                      0
               FROM t""",
            (geom.wkt, plan["id"], i, f"Territory {i}", source_id),
        )
    # weight_value per territory in the same units as the balancing weight
    for i, part in enumerate(parts, start=1):
        if len(pts):
            inside = shapely.intersects_xy(part, pts[:, 0], pts[:, 1])
            value = float(ws[inside].sum())
        else:
            value = 0.0
        conn.execute("UPDATE territory SET weight_value = %s WHERE plan_id = %s AND idx = %s",
                     (value, plan["id"], i))
    conn.commit()
    return get_territory_plan(conn, org_id, plan["id"])


# The AOI boundary and the chosen roads become one noded line network; polygonising it gives the
# blocks the roads already draw on the ground. Slivers below min_km2 are dropped, so the sectors
# do not tile the AOI exactly -- unlike create_territories, which partitions it.
_SECTOR_SQL = """
WITH a AS (
    SELECT geom FROM aoi WHERE id = %(aoi_id)s AND org_id = %(org_id)s
), edges AS (
    SELECT ST_Boundary(a.geom) AS g FROM a
    UNION ALL
    SELECT ST_CollectionExtract(ST_Intersection(r.geom, a.geom), 2)
    FROM road r, a
    WHERE r.class = ANY(%(classes)s) AND r.geom && a.geom AND ST_Intersects(r.geom, a.geom)
), noded AS (
    SELECT ST_Node(ST_Union(g)) AS g FROM edges WHERE g IS NOT NULL AND NOT ST_IsEmpty(g)
), poly AS (
    SELECT ST_Polygonize(noded.g) AS g FROM noded
), blocks AS (
    SELECT (ST_Dump(poly.g)).geom AS g FROM poly
), kept AS (
    SELECT ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_Intersection(b.g, a.geom)), 3)) AS g
    FROM blocks b, a
)
SELECT ST_AsText(g) AS wkt, ST_Area(g::geography) / 1e6 AS km2
FROM kept
WHERE NOT ST_IsEmpty(g) AND ST_Area(g::geography) / 1e6 >= %(min_km2)s
ORDER BY ST_Area(g::geography) DESC, wkt
"""


_TERRITORY_SQL = """
    WITH t AS (SELECT ST_Multi(ST_CollectionExtract(
                   ST_MakeValid(ST_SetSRID(ST_GeomFromText(%s), 4326)), 3)) AS g)
    INSERT INTO territory (plan_id, idx, name, geom, building_count, place_count, weight_value)
    SELECT %s, %s, %s, t.g,
           (SELECT count(*) FROM building b WHERE b.source_id = %s AND b.geom && t.g
               AND ST_Intersects(t.g, ST_PointOnSurface(b.geom))),
           (SELECT count(*) FROM place p WHERE ST_Intersects(t.g, p.geom)),
           %s
    FROM t
    RETURNING id
"""

_BLOCK_SQL = """
    INSERT INTO territory_block (plan_id, territory_id, idx, geom, weight_value)
    SELECT %s, %s, %s, ST_Multi(ST_CollectionExtract(
               ST_MakeValid(ST_SetSRID(ST_GeomFromText(%s), 4326)), 3)), %s
"""

# A territory is the union of the blocks it holds, so one move reshapes it from them.
_RESHAPE_SQL = """
    WITH u AS (SELECT ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_Union(geom)), 3)) AS g,
                      sum(weight_value) AS w
               FROM territory_block WHERE territory_id = %s)
    UPDATE territory SET geom = u.g, weight_value = u.w,
        building_count = (SELECT count(*) FROM building b
                          WHERE b.source_id = %s AND b.geom && u.g
                            AND ST_Intersects(u.g, ST_PointOnSurface(b.geom))),
        place_count = (SELECT count(*) FROM place p WHERE ST_Intersects(u.g, p.geom))
    FROM u WHERE territory.id = %s
"""


def _road_blocks(conn: psycopg.Connection, org_id: int, aoi_id: int, level: str,
                 min_km2: float) -> tuple[dict, list[str], list[dict]]:
    """The blocks the road network draws inside the AOI, largest first. Validates its arguments."""
    if level not in ROAD_LEVELS:
        raise InvalidInput(f"level must be one of {tuple(ROAD_LEVELS)}")
    try:
        min_km2 = float(min_km2)
    except (TypeError, ValueError):
        raise InvalidInput("min_km2 must be a number") from None
    if not 0 <= min_km2 <= MAX_AOI_KM2:
        raise InvalidInput(f"min_km2 must be between 0 and {MAX_AOI_KM2}")
    aoi = get_aoi(conn, org_id, aoi_id)  # raises NotFound for another organisation's AOI
    classes = list(ROAD_LEVELS[level])
    rows = conn.execute(_SECTOR_SQL, {"aoi_id": aoi_id, "org_id": org_id,
                                      "classes": classes, "min_km2": min_km2}).fetchall()
    if not rows:
        raise InvalidInput("no sector that size could be cut here: load the area's road network "
                           "first, or lower min_km2")
    return aoi, classes, rows


def _save_plan(conn: psycopg.Connection, org_id: int, aoi_id: int, weight: str, params: dict,
               source_id: str, items: list[tuple[str, str, float]],
               blocks: list[tuple[int, str, float]] | None = None) -> dict:
    """Write one plan and its territories. items: (name, WKT, weight_value), in order.

    blocks: (which item it belongs to, WKT, weight_value). Kept only by the grouped method, so
    that a block can be handed to another territory later.
    """
    plan = conn.execute(
        """INSERT INTO territory_plan (org_id, aoi_id, k, weight, params)
           VALUES (%s, %s, %s, %s, %s) RETURNING id, created_at""",
        (org_id, aoi_id, len(items), weight, json.dumps(params)),
    ).fetchone()
    ids = []
    for i, (name, wkt, value) in enumerate(items, start=1):
        row = conn.execute(_TERRITORY_SQL, (wkt, plan["id"], i, name, source_id,
                                           float(value))).fetchone()
        ids.append(row["id"])
    for i, (owner, wkt, value) in enumerate(blocks or [], start=1):
        conn.execute(_BLOCK_SQL, (plan["id"], ids[owner], i, wkt, float(value)))
    conn.commit()
    return get_territory_plan(conn, org_id, plan["id"])


def create_road_sectors(conn: psycopg.Connection, org_id: int, aoi_id: int, level: str = "main",
                        min_km2: float = MIN_SECTOR_KM2) -> dict:
    """Cut the AOI into the sectors its own road network draws (Overture roads, ODbL).

    Every edge of a sector is a real road, so a sector is a block a field team can walk around.
    """
    aoi, classes, rows = _road_blocks(conn, org_id, aoi_id, level, min_km2)
    if len(rows) > terr.MAX_K:
        raise InvalidInput(f"roads of level '{level}' cut this area into {len(rows)} sectors; the "
                           f"limit is {terr.MAX_K}. Pick a wider level or raise min_km2.")
    source_id = _source_for(aoi, None)
    return _save_plan(
        conn, org_id, aoi_id, "roads",
        {"method": "road blocks", "level": level, "classes": classes, "min_km2": float(min_km2),
         "source_id": source_id, "roads_source": "overture-roads", "roads_licence": "ODbL-1.0"},
        source_id,
        [(f"Sector {i}", r["wkt"], r["km2"]) for i, r in enumerate(rows, start=1)],
    )


# What a territory is balanced on. 'area' is the only one that needs no building layer loaded.
ACCOUNT_WEIGHTS = ("accounts", "account_value")
TERRITORY_WEIGHTS = ("area", "buildings", "places", *ACCOUNT_WEIGHTS)


def account_weights(conn: psycopg.Connection, aoi_id: int, geoms: list, weight: str) -> np.ndarray:
    """Give each covered account to the first matching geometry, including on a shared edge."""
    weights = np.zeros(len(geoms))
    rows = conn.execute(
        """SELECT ST_X(c.geom) AS x, ST_Y(c.geom) AS y, coalesce(c.value, 0) AS value
           FROM account c JOIN aoi a ON a.id = %s
           WHERE c.org_id = a.org_id AND c.geom && a.geom AND ST_Intersects(a.geom, c.geom)
           ORDER BY c.id""",
        (aoi_id,),
    ).fetchall()
    if not rows or not geoms:
        return weights
    points = shapely.points([r["x"] for r in rows], [r["y"] for r in rows])
    hits = shapely.STRtree(geoms).query(points, predicate="intersects")
    # STRtree does not promise an order for its matches. Input geometry order breaks ties.
    owners = np.full(len(rows), len(geoms), dtype=np.intp)
    np.minimum.at(owners, hits[0], hits[1])
    covered = owners < len(geoms)
    values = np.array([r["value"] for r in rows]) if weight == "account_value" else np.ones(len(rows))
    np.add.at(weights, owners[covered], values[covered])
    return weights


def refresh_account_weights(conn: psycopg.Connection, org_id: int, plan_id: int) -> None:
    """Reweigh final blocks after editing and roll their exact weights up to the plan's zones."""
    plan = conn.execute(
        "SELECT aoi_id, weight FROM territory_plan WHERE id = %s AND org_id = %s",
        (plan_id, org_id),
    ).fetchone()
    blocks = conn.execute(
        "SELECT id, ST_AsBinary(geom) AS wkb FROM territory_block WHERE plan_id = %s ORDER BY idx",
        (plan_id,),
    ).fetchall()
    geoms = [shapely.from_wkb(bytes(block["wkb"])) for block in blocks]
    weights = account_weights(conn, plan["aoi_id"], geoms, plan["weight"])
    conn.cursor().executemany(
        "UPDATE territory_block SET weight_value = %s WHERE id = %s",
        [(float(value), block["id"]) for value, block in zip(weights, blocks)],
    )
    conn.execute(
        """UPDATE territory AS t SET weight_value = (
               SELECT coalesce(sum(b.weight_value), 0) FROM territory_block AS b
               WHERE b.territory_id = t.id)
           WHERE t.plan_id = %s AND t.pending_since IS NULL""",
        (plan_id,),
    )


def _weigh_blocks(conn: psycopg.Connection, aoi_id: int, source_id: str, geoms: list,
                  areas: np.ndarray, weight: str) -> np.ndarray:
    if weight == "area":
        return areas
    if weight in ACCOUNT_WEIGHTS:
        return account_weights(conn, aoi_id, geoms, weight)
    if weight == "places":
        sql = """SELECT ST_X(p.geom) AS x, ST_Y(p.geom) AS y FROM place p JOIN aoi a ON a.id = %s
                 WHERE p.geom && a.geom AND ST_Intersects(a.geom, p.geom)"""
        args = (aoi_id,)
    else:
        sql = """SELECT ST_X(c) AS x, ST_Y(c) AS y FROM
                 (SELECT ST_PointOnSurface(b.geom) AS c FROM building b JOIN aoi a ON a.id = %s
                  WHERE b.source_id = %s AND b.geom && a.geom) s"""
        args = (aoi_id, source_id)
    rows = conn.execute(sql, args).fetchall()
    counts = np.zeros(len(geoms), dtype=float)
    if not rows:
        return counts
    pts = shapely.points([r["x"] for r in rows], [r["y"] for r in rows])
    hits = shapely.STRtree(geoms).query(pts, predicate="intersects")
    if hits.size:
        np.add.at(counts, hits[1], 1.0)
    return counts


def create_road_territories(conn: psycopg.Connection, org_id: int, aoi_id: int, k: int,
                            level: str = "main", weight: str = "area",
                            min_km2: float = MIN_SECTOR_KM2) -> dict:
    """k territories whose every edge is a real road: the road blocks, grouped and balanced.

    create_territories balances perfectly but cuts in straight lines, through buildings and down
    the middle of streets. This keeps the road network's own edges and evens out the weight by
    deciding which block belongs to whom, which is what a field team can actually be handed.
    """
    if weight not in TERRITORY_WEIGHTS:
        raise InvalidInput(f"weight must be one of {TERRITORY_WEIGHTS}")
    aoi, classes, rows = _road_blocks(conn, org_id, aoi_id, level, min_km2)
    geoms = [shapely.from_wkt(r["wkt"]) for r in rows]
    areas = np.array([float(r["km2"]) for r in rows])
    source_id = _source_for(aoi, None)
    weights = _weigh_blocks(conn, aoi_id, source_id, geoms, areas, weight)
    if weight in ACCOUNT_WEIGHTS and not weights.sum():
        raise InvalidInput("no accounts with a value in this area; upload your CSV to "
                           "POST /v1/accounts, or balance on the surface instead")

    centres = np.array([[g.centroid.x, g.centroid.y] for g in geoms])
    # A degree of longitude is shorter than one of latitude away from the equator; the seeds are
    # chosen by distance, so square the axes up before measuring.
    centres[:, 0] *= float(np.cos(np.radians(centres[:, 1].mean())))

    tree = shapely.STRtree(geoms)
    adjacency: list[set[int]] = [set() for _ in geoms]
    for i, g in enumerate(geoms):
        for j in tree.query(g, predicate="intersects"):
            if int(j) != i:
                adjacency[i].add(int(j))
                adjacency[int(j)].add(i)
    try:
        parts = terr.group_blocks(centres, weights, adjacency, int(k))
    except ValueError as exc:
        raise InvalidInput(str(exc)) from exc

    items = []
    owners = np.empty(len(geoms), dtype=int)
    for i, part in enumerate(parts):
        merged = shapely.union_all([geoms[b] for b in part])
        items.append((f"Territory {i + 1}", merged.wkt, float(weights[part].sum())))
        owners[part] = i
    return _save_plan(
        conn, org_id, aoi_id, weight,
        {"method": "road blocks grouped", "level": level, "classes": classes,
         "min_km2": float(min_km2), "blocks": len(geoms), "source_id": source_id,
         "roads_source": "overture-roads", "roads_licence": "ODbL-1.0"},
        source_id, items,
        [(int(owner), geom.wkt, float(value)) for owner, geom, value in zip(owners, geoms, weights)],
    )


def get_territory_plan(conn: psycopg.Connection, org_id: int, plan_id: int) -> dict:
    plan = conn.execute(
        """SELECT id, aoi_id, k, weight, params, name, saved_at, updated_at, created_at
           FROM territory_plan WHERE id = %s AND org_id = %s""",
        (plan_id, org_id),
    ).fetchone()
    if not plan:
        raise NotFound("territory plan not found")
    rows = conn.execute(
        """SELECT t.id, t.idx, t.name, t.assignee, t.assignee_id, m.color AS assignee_color,
                  t.building_count, t.place_count, t.weight_value,
                  ST_NumGeometries(t.geom) AS pieces,
                  ST_Area(t.geom::geography) / 1e6 AS area_km2, ST_AsGeoJSON(t.geom, 7)::json AS geometry
           FROM territory t LEFT JOIN team_member m ON m.id = t.assignee_id
           WHERE t.plan_id = %s AND t.pending_since IS NULL ORDER BY t.idx""",
        (plan_id,),
    ).fetchall()
    values = [r["weight_value"] for r in rows]
    plan["balance_max_deviation"] = terr.balance_ratio(values)
    plan["territories"] = {
        "type": "FeatureCollection",
        "features": [{"type": "Feature", "id": r["id"], "geometry": r.pop("geometry"), "properties": r}
                     for r in rows],
    }
    # shortcut: every block of the plan is sent; cap it if a street-level cut ever exceeds a few
    # thousand, which is also where the map would start to crawl.
    blocks = conn.execute(
        """SELECT id, idx, territory_id, weight_value,
                  ST_AsGeoJSON(geom, 6)::json AS geometry
           FROM territory_block WHERE plan_id = %s ORDER BY idx""",
        (plan_id,),
    ).fetchall()
    plan["blocks"] = {
        "type": "FeatureCollection",
        "features": [{"type": "Feature", "id": r["id"], "geometry": r.pop("geometry"), "properties": r}
                     for r in blocks],
    } if blocks else None
    return plan


def list_territory_plans(conn: psycopg.Connection, org_id: int, aoi_id: int) -> list[dict]:
    get_aoi(conn, org_id, aoi_id)
    return conn.execute(
        """SELECT id, k, weight, name, saved_at, updated_at, created_at,
                  params->>'method' AS method
           FROM territory_plan WHERE org_id = %s AND aoi_id = %s ORDER BY id""",
        (org_id, aoi_id),
    ).fetchall()


# ---------------------------------------------------------------- exports and tiles

def export_attribution(conn: psycopg.Connection, source_ids: list[str]) -> str:
    rows = conn.execute(
        "SELECT id, attribution, licence, licence_domain FROM dataset_source WHERE id = ANY(%s) ORDER BY id",
        (source_ids,),
    ).fetchall()
    lines = ["Data sources and licences", ""]
    for r in rows:
        lines.append(f"- {r['attribution']} — {r['licence']} ({r['id']})")
        if r["licence_domain"] == "odbl":
            lines.append("  This layer is ODbL: a derived database you publish must be offered under ODbL.")
    return "\n".join(lines) + "\n"


def building_tile(conn: psycopg.Connection, z: int, x: int, y: int,
                  source_id: str = DEFAULT_BUILDING_SOURCE) -> bytes:
    if not (0 <= z <= 22 and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
        raise InvalidInput("tile out of range")
    if z < 13:
        return b""
    _check_source(conn, source_id)
    row = conn.execute(
        """WITH bounds AS (SELECT ST_TileEnvelope(%s, %s, %s) AS env),
                mvt AS (
                  SELECT b.id, round(b.area_m2::numeric, 1) AS area_m2,
                         ST_AsMVTGeom(ST_Transform(b.geom, 3857), bounds.env, 4096, 64, true) AS geom
                  FROM building b, bounds
                  WHERE b.source_id = %s AND b.geom && ST_Transform(bounds.env, 4326))
           SELECT ST_AsMVT(mvt, 'buildings', 4096, 'geom') AS tile FROM mvt""",
        (z, x, y, source_id),
    ).fetchone()
    return bytes(row["tile"] or b"")



def rename_territory(conn: psycopg.Connection, org_id: int, territory_id: int,
                     name: str | None = None, assignee: str | None = None) -> dict:
    """Name a territory and say who runs it. Returns the whole plan, so one call refreshes a table."""
    row = conn.execute(
        """SELECT t.plan_id FROM territory t JOIN territory_plan p ON p.id = t.plan_id
           WHERE t.id = %s AND p.org_id = %s""",
        (territory_id, org_id),
    ).fetchone()
    if not row:
        raise NotFound("territory not found")
    sets, args = [], []
    if name is not None:
        if not name.strip():
            raise InvalidInput("name cannot be empty")
        sets.append("name = %s")
        args.append(name.strip()[:200])
    if assignee is not None:
        # A name typed on a zone joins the team, so the zone keeps its owner's colour instead of
        # being quietly detached from them. Empty clears the owner.
        from geo_engine import planning                # imported here: planning imports service

        member = planning.member_by_name(conn, org_id, assignee)
        sets += ["assignee_id = %s", "assignee = %s"]
        args += [member["id"] if member else None, member["name"] if member else None]
    if not sets:
        raise InvalidInput("nothing to change: pass name or assignee")
    conn.execute(f"UPDATE territory SET {', '.join(sets)} WHERE id = %s", (*args, territory_id))
    conn.commit()
    return get_territory_plan(conn, org_id, row["plan_id"])


EXPORT_FORMATS = ("geojson", "kml", "csv")


def _kml_ring(ring: list) -> str:
    return "<LinearRing><coordinates>%s</coordinates></LinearRing>" % " ".join(
        f"{x},{y},0" for x, y in ring)


def _kml_polygon(rings: list) -> str:
    holes = "".join(f"<innerBoundaryIs>{_kml_ring(r)}</innerBoundaryIs>" for r in rings[1:])
    return f"<Polygon><outerBoundaryIs>{_kml_ring(rings[0])}</outerBoundaryIs>{holes}</Polygon>"


def _as_kml(title: str, credit: str, features: list[dict]) -> str:
    """No styles: Google My Maps colours an imported layer itself, and by any column."""
    marks = []
    for f in features:
        p = f["properties"]
        body = "".join(_kml_polygon(rings) for rings in f["geometry"]["coordinates"])
        desc = (f"{p['area_km2']:.2f} km2, {p['building_count']} buildings, "
                f"{p['place_count']} places")
        if p.get("assignee"):
            desc = f"{p['assignee']} - {desc}"
        marks.append(f"<Placemark><name>{escape(p['name'])}</name>"
                     f"<description>{escape(desc)}</description>"
                     f"<MultiGeometry>{body}</MultiGeometry></Placemark>")
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<kml xmlns="http://www.opengis.net/kml/2.2"><Document>'
            f"<name>{escape(title)}</name><description>{escape(credit)}</description>"
            + "".join(marks) + "</Document></kml>")


def _as_csv(credit: str, features: list[dict]) -> str:
    sources = "; ".join(line[2:] for line in credit.splitlines() if line.startswith("- "))
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["idx", "name", "assignee", "area_km2", "buildings", "places", "weight_value",
                "sources"])
    for f in features:
        p = f["properties"]
        w.writerow([p["idx"], p["name"], p.get("assignee") or "", round(p["area_km2"], 3),
                    p["building_count"], p["place_count"], p["weight_value"], sources])
    return buf.getvalue()


def export_plan(conn: psycopg.Connection, org_id: int, plan_id: int,
                fmt: str = "geojson") -> tuple[str, str, bytes]:
    """One ready-to-open file: (filename, media type, bytes).

    The attribution travels inside the file, not beside it, because a territory map gets
    forwarded on its own.
    """
    if fmt not in EXPORT_FORMATS:
        raise InvalidInput(f"unknown format {fmt!r}; pick from {EXPORT_FORMATS}")
    plan = get_territory_plan(conn, org_id, plan_id)
    params = plan["params"] or {}
    ids = [i for i in (params.get("source_id"), params.get("roads_source")) if i]
    credit = export_attribution(conn, ids)
    features = plan["territories"]["features"]
    stem = f"territories-plan-{plan_id}"
    if fmt == "geojson":
        body = json.dumps({**plan["territories"], "attribution": credit}, default=str)
        return f"{stem}.geojson", "application/geo+json", body.encode()
    if fmt == "kml":
        return (f"{stem}.kml", "application/vnd.google-earth.kml+xml",
                _as_kml(stem, credit, features).encode())
    return f"{stem}.csv", "text/csv", _as_csv(credit, features).encode()


def move_block(conn: psycopg.Connection, org_id: int, block_id: int, territory_id: int) -> dict:
    """Hand one road block to another territory, and reshape both from their blocks.

    A move that leaves a territory in two pieces is reported, not refused: the manager knows
    the ground, and a split territory is sometimes the right answer.
    """
    row = conn.execute(
        """SELECT b.plan_id, b.territory_id AS from_id, p.params
           FROM territory_block b JOIN territory_plan p ON p.id = b.plan_id
           WHERE b.id = %s AND p.org_id = %s""",
        (block_id, org_id),
    ).fetchone()
    if not row:
        raise NotFound("block not found")
    if not conn.execute("SELECT 1 FROM territory WHERE id = %s AND plan_id = %s",
                        (territory_id, row["plan_id"])).fetchone():
        raise NotFound("that territory is not in this plan")
    if territory_id == row["from_id"]:
        raise InvalidInput("the block is already in that territory")
    held = conn.execute("SELECT count(*) AS n FROM territory_block WHERE territory_id = %s",
                        (row["from_id"],)).fetchone()["n"]
    if held <= 1:
        raise InvalidInput("that is the territory's last block; a territory cannot be emptied")
    conn.execute("UPDATE territory_block SET territory_id = %s WHERE id = %s",
                 (territory_id, block_id))
    source_id = (row["params"] or {}).get("source_id") or DEFAULT_BUILDING_SOURCE
    for tid in (row["from_id"], territory_id):
        conn.execute(_RESHAPE_SQL, (tid, source_id, tid))
    conn.commit()
    return get_territory_plan(conn, org_id, row["plan_id"])


MAX_ACCOUNTS = 50_000
# What a CRM export calls each column. Headers are matched lowercase, with spaces and hyphens
# turned into underscores, so "Account Name" and "account-name" both land.
_LAT_NAMES = ("lat", "latitude", "y")
_LON_NAMES = ("lon", "lng", "long", "longitude", "x")
_NAME_NAMES = ("name", "account", "account_name", "company", "company_name", "customer",
               "client", "raison_sociale")
_VALUE_NAMES = ("value", "revenue", "amount", "arr", "mrr", "sales", "turnover", "ca",
                "chiffre_affaires", "potential")


def _norm_header(text: str | None) -> str:
    return (text or "").strip().lower().replace(" ", "_").replace("-", "_")


def _column(fields: list[str], names: tuple[str, ...]) -> int | None:
    for n in names:
        if n in fields:
            return fields.index(n)
    return None


def _number(text: str | None) -> float | None:
    """Tolerates a French export: "1 234,56 EUR" is a number, and so is "1,234.56"."""
    if text is None:
        return None
    s = text.strip().replace("\u00a0", "").replace(" ", "")
    for sign in "\u20ac$\u00a3%":
        s = s.replace(sign, "")
    if not s:
        return None
    s = s.replace(",", ".") if "," in s and "." not in s else s.replace(",", "")
    try:
        return float(s)
    except ValueError:
        return None


def load_accounts(conn: psycopg.Connection, org_id: int, raw: bytes) -> dict:
    """Replace the organisation's account list with the rows of a CSV.

    Replace, not add: a sales team re-exports its whole book from the CRM, and merging two
    exports would need a key only the CRM has. Latitude and longitude are required, because
    turning an address into a point needs a geocoder this PoC has no licence for.
    """
    text = raw.decode("utf-8-sig", errors="replace")
    if not text.strip():
        raise InvalidInput("the file is empty")
    try:
        dialect: Any = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel          # one column, or a header the sniffer cannot read
    reader = csv.reader(io.StringIO(text), dialect)
    fields = [_norm_header(h) for h in next(reader, [])]
    i_lat, i_lon = _column(fields, _LAT_NAMES), _column(fields, _LON_NAMES)
    if i_lat is None or i_lon is None:
        raise InvalidInput(
            "the CSV needs a latitude column (lat, latitude) and a longitude one (lon, lng, "
            f"longitude). This file has: {', '.join(f for f in fields if f) or 'no header'}")
    i_name, i_value = _column(fields, _NAME_NAMES), _column(fields, _VALUE_NAMES)

    def cell(row: list[str], i: int | None) -> str | None:
        return row[i] if i is not None and i < len(row) else None

    rows, problems = [], []
    for line, row in enumerate(reader, start=2):
        if not any(c.strip() for c in row):
            continue
        lat, lon = _number(cell(row, i_lat)), _number(cell(row, i_lon))
        if lat is None or lon is None:
            problems.append(f"line {line}: the latitude or longitude is not a number")
        elif not (-90 <= lat <= 90 and -180 <= lon <= 180):
            problems.append(f"line {line}: {lat}, {lon} is not a place on Earth")
        else:
            name = (cell(row, i_name) or "").strip() or f"Account {line}"
            rows.append((org_id, name[:200], _number(cell(row, i_value)), lon, lat))
            if len(rows) > MAX_ACCOUNTS:
                raise InvalidInput(f"more than {MAX_ACCOUNTS} rows; split the file")
    if not rows:
        raise InvalidInput("no usable row: " + ("; ".join(problems[:3]) or "only a header"))

    replaced = conn.execute("DELETE FROM account WHERE org_id = %s", (org_id,)).rowcount
    conn.cursor().executemany(
        """INSERT INTO account (org_id, name, value, geom)
           VALUES (%s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326))""",
        rows,
    )
    conn.commit()
    return {
        "loaded": len(rows),
        "replaced": replaced,
        "skipped": len(problems),
        "problems": problems[:3],
        "with_value": sum(1 for r in rows if r[2] is not None),
        # Echoed back, so a wrong column is caught before it skews a whole plan.
        "columns": {"latitude": fields[i_lat], "longitude": fields[i_lon],
                    "name": fields[i_name] if i_name is not None else None,
                    "value": fields[i_value] if i_value is not None else None},
    }


def account_summary(conn: psycopg.Connection, org_id: int) -> dict:
    return conn.execute(
        """SELECT count(*) AS count, count(value) AS with_value, sum(value) AS total_value,
                  ST_AsGeoJSON(ST_Extent(geom)::geometry)::json AS extent
           FROM account WHERE org_id = %s""",
        (org_id,),
    ).fetchone()
