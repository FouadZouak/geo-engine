"""On-demand ingest jobs: load open data for any area drawn on the map.

A job loads, for the AOI's bounding box, each source group that is not already covered:
  ms        Microsoft footprints (worldwide, matched by zoom-9 quadkey)
  google    Google Open Buildings v3 (Africa, South/South-East Asia, Latin America; skipped where absent)
  overture  Overture buildings, places and roads (worldwide)
Loaded rectangles are recorded in ingest_coverage and shared by all organisations, so the same
place is never downloaded twice. One failing source does not stop the others. After loading, the
AOI's default building layer is the permissive layer with the most buildings inside it.

Jobs run in a background thread of the API process, one at a time (PoC: no external queue).
"""
from __future__ import annotations

import json
import threading
import time
from typing import Callable

import psycopg

from geo_engine.db import connect
from geo_engine.sources import OVERTURE_RELEASE, SOURCES

Bbox = tuple[float, float, float, float]

PERMISSIVE_BUILDING_SOURCES = ("ms-buildings", "google-open-buildings-v3")
FALLBACK_BUILDING_SOURCE = "overture-buildings"
# A job downloads the AOI's bounding box. This caps that box in degrees, which is the figure
# handed to the loaders: it also catches an AOI saved before service.MAX_AOI_BBOX_KM2 existed,
# and one whose box wraps the antimeridian, where the area in m2 is not what the loaders see.
MAX_BBOX_DEGREES = 4.0
_RUN_LOCK = threading.Lock()


def _ms(conn: psycopg.Connection, bbox: Bbox) -> dict:
    from geo_engine.ingest import microsoft
    return {"ms-buildings": microsoft.ingest(conn, bbox)}


def _google(conn: psycopg.Connection, bbox: Bbox) -> dict:
    from geo_engine.ingest import google_ob
    return {"google-open-buildings-v3": google_ob.ingest(conn, bbox)}


def _overture(conn: psycopg.Connection, bbox: Bbox) -> dict:
    from geo_engine.ingest import overture
    return overture.ingest(conn, bbox)


def _roads(conn: psycopg.Connection, bbox: Bbox) -> dict:
    from geo_engine.ingest import overture
    return overture.ingest_roads(conn, bbox)


# group -> (loader, release recorded with the coverage). Replaced in tests.
ADAPTERS: dict[str, tuple[Callable[[psycopg.Connection, Bbox], dict], str | None]] = {
    "ms": (_ms, SOURCES["ms-buildings"].release),
    "google": (_google, SOURCES["google-open-buildings-v3"].release),
    "overture": (_overture, OVERTURE_RELEASE),
    "roads": (_roads, OVERTURE_RELEASE),
}
# What a job loads when it is not told otherwise: every building layer, places and roads.
DEFAULT_GROUPS = ("ms", "google", "overture")
# What the territory tools need on their own: a much smaller download.
ROAD_GROUPS = ("roads",)

JOB_COLUMNS = "id, aoi_id, status, groups, steps, error, created_at, started_at, finished_at"


def enqueue(conn: psycopg.Connection, org_id: int, aoi_id: int,
            groups: tuple[str, ...] | list[str] | None = None) -> tuple[dict, bool]:
    """Create a queued job for the AOI, or return the one already queued/running. Returns (job, created).

    Two simultaneous requests for the same AOI race here: the partial unique index
    ingest_job_one_active decides which one wins, and the loser reads the winner's job
    instead of raising a UniqueViolation. The loser also keeps the winner's groups, so asking
    for everything while a roads-only job runs returns that job: start it again when it ends.
    """
    if groups:
        wanted = list(groups)
        unknown = [g for g in wanted if g not in ADAPTERS]
        if unknown:
            raise ValueError(f"unknown source groups: {unknown}; pick from {tuple(ADAPTERS)}")
    else:
        # Every default group this build actually has: ADAPTERS is replaced in tests, and a
        # default that names a loader which is not there must not fail the whole job.
        wanted = [g for g in DEFAULT_GROUPS if g in ADAPTERS]
    if not wanted:
        raise ValueError("no source group to load")
    for _ in range(3):
        active = conn.execute(
            f"SELECT {JOB_COLUMNS} FROM ingest_job WHERE aoi_id = %s AND org_id = %s AND status IN ('queued', 'running')",
            (aoi_id, org_id),
        ).fetchone()
        if active:
            return active, False
        job = conn.execute(
            f"""INSERT INTO ingest_job (org_id, aoi_id, groups) VALUES (%s, %s, %s)
                ON CONFLICT DO NOTHING RETURNING {JOB_COLUMNS}""",
            (org_id, aoi_id, wanted),
        ).fetchone()
        conn.commit()
        if job:
            return job, True
    last = conn.execute(
        f"SELECT {JOB_COLUMNS} FROM ingest_job WHERE aoi_id = %s AND org_id = %s AND status IN ('queued', 'running')",
        (aoi_id, org_id),
    ).fetchone()
    if last:
        return last, False
    raise RuntimeError(f"could not create an ingest job for AOI {aoi_id}; start it again")


def latest(conn: psycopg.Connection, org_id: int, aoi_id: int) -> dict | None:
    return conn.execute(
        f"SELECT {JOB_COLUMNS} FROM ingest_job WHERE aoi_id = %s AND org_id = %s ORDER BY id DESC LIMIT 1",
        (aoi_id, org_id),
    ).fetchone()


def mark_interrupted(conn: psycopg.Connection) -> int:
    """At start-up: a job left queued/running by a previous process will never finish."""
    cur = conn.execute(
        """UPDATE ingest_job SET status = 'failed', error = 'interrupted by a restart; start it again',
                  finished_at = now() WHERE status IN ('queued', 'running')"""
    )
    conn.commit()
    return cur.rowcount


def _covered(conn: psycopg.Connection, group: str, bbox_wkt: str, release: str | None) -> bool:
    """Covered only by rectangles loaded from the release we are about to load: a new release of
    a source must be downloaded again instead of staying cached for ever.

    'roads' is also covered by 'overture', which loads the same segments alongside the buildings;
    the reverse is not true.
    """
    groups = ["roads", "overture"] if group == "roads" else [group]
    row = conn.execute(
        """SELECT coalesce(ST_Covers(ST_Union(geom), ST_GeomFromText(%s, 4326)), false) AS ok
           FROM ingest_coverage WHERE source_group = ANY(%s) AND release IS NOT DISTINCT FROM %s
                 AND geom && ST_GeomFromText(%s, 4326)""",
        (bbox_wkt, groups, release, bbox_wkt),
    ).fetchone()
    return bool(row["ok"])


# Where the free (permissive) layers hold fewer than half the buildings Overture holds (much of
# Europe, Lyon for one), the map opens on Overture instead: ODbL, credited on the map, and it
# counts the buildings a salesperson will actually walk past.
OVERTURE_PREFERRED_RATIO = 2.0


def choose_default_source(conn: psycopg.Connection, aoi_id: int) -> str:
    rows = conn.execute(
        """SELECT b.source_id, count(*) AS n FROM building b JOIN aoi a ON a.id = %s
           WHERE b.source_id = ANY(%s) AND b.geom && a.geom AND ST_Intersects(a.geom, ST_PointOnSurface(b.geom))
           GROUP BY b.source_id""",
        (aoi_id, list(PERMISSIVE_BUILDING_SOURCES) + [FALLBACK_BUILDING_SOURCE]),
    ).fetchall()
    counts = {r["source_id"]: r["n"] for r in rows}
    permissive = [r for r in rows if r["source_id"] in PERMISSIVE_BUILDING_SOURCES]
    best = max(permissive, key=lambda r: (r["n"], r["source_id"] == "ms-buildings"), default=None)
    overture = counts.get(FALLBACK_BUILDING_SOURCE, 0)
    if not best or best["n"] == 0 or overture >= OVERTURE_PREFERRED_RATIO * best["n"]:
        return FALLBACK_BUILDING_SOURCE
    return best["source_id"]


def _save_steps(conn: psycopg.Connection, job_id: int, steps: dict) -> None:
    conn.execute("UPDATE ingest_job SET steps = %s WHERE id = %s", (json.dumps(steps), job_id))
    conn.commit()


def run(job_id: int, db_url: str | None = None) -> dict:
    """Execute one job to the end. Safe to call from a background thread."""
    with _RUN_LOCK, connect(db_url) as conn:
        job = conn.execute(
            """UPDATE ingest_job SET status = 'running', started_at = now()
               WHERE id = %s AND status = 'queued' RETURNING id, aoi_id, groups""",
            (job_id,),
        ).fetchone()
        conn.commit()
        if not job:
            return {"skipped": "job is not queued"}
        try:
            box = conn.execute(
                """SELECT ST_XMin(e) AS x0, ST_YMin(e) AS y0, ST_XMax(e) AS x1, ST_YMax(e) AS y1, ST_AsText(e) AS wkt
                   FROM (SELECT ST_Envelope(geom) AS e FROM aoi WHERE id = %s) s""",
                (job["aoi_id"],),
            ).fetchone()
            bbox: Bbox = (box["x0"], box["y0"], box["x1"], box["y1"])
            span = max(bbox[2] - bbox[0], bbox[3] - bbox[1])
            if span > MAX_BBOX_DEGREES:
                msg = (f"the box around this AOI spans {span:.1f} degrees; the limit is "
                       f"{MAX_BBOX_DEGREES:.0f}. Nothing was downloaded: use smaller areas.")
                _fail(conn, job_id, msg)
                return {"status": "failed", "error": msg, "steps": {}}
            steps: dict = {}
            for group in job["groups"]:
                if group not in ADAPTERS:  # a group removed from the code after the job was queued
                    steps[group] = {"status": "failed", "error": "this source group no longer exists"}
                    _save_steps(conn, job_id, steps)
                    continue
                loader, release = ADAPTERS[group]
                t = time.perf_counter()
                if _covered(conn, group, box["wkt"], release):
                    steps[group] = {"status": "cached"}
                    _save_steps(conn, job_id, steps)
                    continue
                steps[group] = {"status": "running"}
                _save_steps(conn, job_id, steps)
                try:
                    counts = loader(conn, bbox)
                    conn.execute(
                        "INSERT INTO ingest_coverage (source_group, geom, release) VALUES (%s, ST_GeomFromText(%s, 4326), %s)",
                        (group, box["wkt"], release),
                    )
                    conn.commit()
                    steps[group] = {"status": "done", "counts": counts, "seconds": round(time.perf_counter() - t, 1)}
                except Exception as exc:  # noqa: BLE001 - one source failing must not stop the others
                    conn.rollback()
                    steps[group] = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:500]}
                _save_steps(conn, job_id, steps)

            failed = [g for g, s in steps.items() if s["status"] == "failed"]
            default = choose_default_source(conn, job["aoi_id"])
            conn.execute("UPDATE aoi SET default_building_source = %s WHERE id = %s", (default, job["aoi_id"]))
            status = "failed" if len(failed) == len(steps) else "done"
            error = ("sources not loaded: " + ", ".join(failed)) if failed else None
            conn.execute(
                "UPDATE ingest_job SET status = %s, error = %s, finished_at = now() WHERE id = %s",
                (status, error, job_id),
            )
            conn.commit()
            return {"status": status, "steps": steps, "default_building_source": default}
        except Exception as exc:  # noqa: BLE001 - the job is already 'running' in the database
            # Without this the job stays 'running' for ever and every later request for this
            # AOI finds it "active" and schedules nothing.
            _fail(conn, job_id, f"{type(exc).__name__}: {exc}")
            raise


def _fail(conn: psycopg.Connection, job_id: int, message: str) -> None:
    """Record a job failure on its own transaction, so a job never stays 'running' for ever.

    If this fails too the connection itself is gone: mark_interrupted closes the job at the next
    start-up, and a caller that was handling an exception re-raises it.
    """
    try:
        conn.rollback()
        conn.execute(
            "UPDATE ingest_job SET status = 'failed', error = %s, finished_at = now() WHERE id = %s",
            (message[:500], job_id),
        )
        conn.commit()
    except Exception:  # noqa: BLE001 - nothing left to do here; see the docstring
        pass
