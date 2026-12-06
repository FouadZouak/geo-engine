"""Footprint completeness: compare a candidate layer with a reference layer inside a bounding box.

Matching: one-to-one greedy on IoU (highest first); a match needs IoU >= threshold (SpaceNet rule, 0.5).
Also reports a looser "coverage recall": share of reference buildings at least half covered by the
candidate layer — useful where two layers split attached buildings differently (Algiers).

Layers can be misregistered (different imagery, different tracing). `estimate_shift` measures the
median offset between overlapping pairs; `compare(..., shift_m=...)` removes it before matching.
Results are stratified by reference building size. With OSM as reference this measures agreement,
not truth: only hand labels on licensed imagery give ground truth (doc 15).
"""
from __future__ import annotations

from dataclasses import dataclass, field

import psycopg

from geo_engine.aois import bbox_wkt

SIZE_CLASSES = [("<100", 0, 100), ("100-500", 100, 500), ("500-2000", 500, 2000), (">=2000", 2000, float("inf"))]


@dataclass
class LayerComparison:
    candidate: str
    reference: str
    iou_threshold: float
    candidate_count: int
    reference_count: int
    matched: int
    precision: float
    recall: float
    f1: float
    coverage_recall: float
    mean_matched_iou: float
    shift_m: tuple[float, float] = (0.0, 0.0)
    by_size: dict[str, dict] = field(default_factory=dict)


def _size_class(area: float) -> str:
    for name, lo, hi in SIZE_CLASSES:
        if lo <= area < hi:
            return name
    return SIZE_CLASSES[-1][0]


def _load_layers(conn: psycopg.Connection, bbox, candidate: str, reference: str,
                 shift_m: tuple[float, float], utm_epsg: int) -> None:
    """Temp tables ev_c / ev_r (indexed). Candidate geometries are translated by -shift_m (metres)."""
    params = {"env": bbox_wkt(bbox), "cand": candidate, "ref": reference,
              "dx": -shift_m[0], "dy": -shift_m[1], "epsg": utm_epsg}
    conn.execute("DROP TABLE IF EXISTS ev_c; DROP TABLE IF EXISTS ev_r")
    in_env = ("geom && ST_GeomFromText(%(env)s, 4326) "
              "AND ST_Intersects(ST_GeomFromText(%(env)s, 4326), ST_PointOnSurface(geom))")
    conn.execute(
        f"""CREATE TEMP TABLE ev_c AS
            SELECT id, area_m2, ST_Transform(ST_Translate(ST_Transform(geom, %(epsg)s), %(dx)s, %(dy)s), 4326) AS geom
            FROM building WHERE source_id = %(cand)s AND {in_env}""",
        params,
    )
    conn.execute(
        f"CREATE TEMP TABLE ev_r AS SELECT id, area_m2, geom FROM building WHERE source_id = %(ref)s AND {in_env}",
        params,
    )
    conn.execute("CREATE INDEX ON ev_c USING gist (geom); CREATE INDEX ON ev_r USING gist (geom); ANALYZE ev_c; ANALYZE ev_r")


def estimate_shift(conn: psycopg.Connection, bbox: tuple[float, float, float, float],
                   candidate: str, reference: str, utm_epsg: int) -> tuple[float, float]:
    """Median centroid offset (metres, candidate minus reference) over overlapping pairs with IoU > 0.2."""
    _load_layers(conn, bbox, candidate, reference, (0.0, 0.0), utm_epsg)
    row = conn.execute(
        """
        WITH p AS (
            SELECT ST_Transform(ST_Centroid(c.geom), %(epsg)s) AS cc, ST_Transform(ST_Centroid(r.geom), %(epsg)s) AS rc,
                   ST_Area(ST_Intersection(c.geom, r.geom)::geography)
                     / NULLIF(ST_Area(ST_Union(c.geom, r.geom)::geography), 0) AS iou
            FROM ev_c c JOIN ev_r r ON c.geom && r.geom AND ST_Intersects(c.geom, r.geom))
        SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY ST_X(cc) - ST_X(rc)) AS dx,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY ST_Y(cc) - ST_Y(rc)) AS dy
        FROM p WHERE iou > 0.2
        """,
        {"epsg": utm_epsg},
    ).fetchone()
    return (float(row["dx"] or 0.0), float(row["dy"] or 0.0))


def compare(conn: psycopg.Connection, bbox: tuple[float, float, float, float],
            candidate: str, reference: str, iou_threshold: float = 0.5,
            shift_m: tuple[float, float] = (0.0, 0.0), utm_epsg: int = 32640) -> LayerComparison:
    """shift_m: offset removed from the candidate before matching (see estimate_shift)."""
    _load_layers(conn, bbox, candidate, reference, shift_m, utm_epsg)
    n_c = conn.execute("SELECT count(*) AS n FROM ev_c").fetchone()["n"]
    refs = conn.execute("SELECT id, area_m2 FROM ev_r").fetchall()
    pairs = conn.execute(
        """SELECT c.id AS cid, r.id AS rid,
                  ST_Area(ST_Intersection(c.geom, r.geom)::geography)
                    / NULLIF(ST_Area(ST_Union(c.geom, r.geom)::geography), 0) AS iou
           FROM ev_c c JOIN ev_r r ON c.geom && r.geom AND ST_Intersects(c.geom, r.geom)"""
    ).fetchall()
    coverage = conn.execute(
        """SELECT r.id,
                  coalesce((SELECT ST_Area(ST_Intersection(r.geom, ST_Union(c.geom))::geography)
                            FROM ev_c c WHERE c.geom && r.geom AND ST_Intersects(c.geom, r.geom)), 0)
                    / NULLIF(r.area_m2, 0) AS covered
           FROM ev_r r"""
    ).fetchall()
    conn.execute("DROP TABLE IF EXISTS ev_c; DROP TABLE IF EXISTS ev_r")

    ranked = sorted((p for p in pairs if p["iou"] is not None and p["iou"] >= iou_threshold),
                    key=lambda p: (-p["iou"], p["cid"], p["rid"]))
    used_c: set[int] = set()
    used_r: dict[int, float] = {}
    for p in ranked:
        if p["cid"] in used_c or p["rid"] in used_r:
            continue
        used_c.add(p["cid"])
        used_r[p["rid"]] = p["iou"]

    n_r, m = len(refs), len(used_r)
    precision = m / n_c if n_c else 0.0
    recall = m / n_r if n_r else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    covered = {r["id"]: (r["covered"] or 0) for r in coverage}

    by_size: dict[str, dict] = {name: {"reference": 0, "matched": 0, "covered": 0} for name, _, _ in SIZE_CLASSES}
    for r in refs:
        s = by_size[_size_class(r["area_m2"])]
        s["reference"] += 1
        s["matched"] += r["id"] in used_r
        s["covered"] += covered.get(r["id"], 0) >= 0.5
    for s in by_size.values():
        s["recall"] = s["matched"] / s["reference"] if s["reference"] else None
        s["coverage_recall"] = s["covered"] / s["reference"] if s["reference"] else None

    return LayerComparison(
        candidate=candidate, reference=reference, iou_threshold=iou_threshold,
        candidate_count=n_c, reference_count=n_r, matched=m,
        precision=precision, recall=recall, f1=f1,
        coverage_recall=(sum(v >= 0.5 for v in covered.values()) / n_r) if n_r else 0.0,
        mean_matched_iou=(sum(used_r.values()) / m) if m else 0.0,
        shift_m=(round(shift_m[0], 2), round(shift_m[1], 2)),
        by_size=by_size,
    )
