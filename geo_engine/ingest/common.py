"""Shared ingest helpers: cached downloads and batched inserts with licence domain taken from the catalogue."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Iterable

import httpx
import psycopg

from geo_engine.sources import SOURCES

DATA_DIR = Path(os.environ.get("GEO_ENGINE_DATA", Path(__file__).resolve().parents[2] / "data"))
CA_BUNDLE = os.environ.get("SSL_CERT_FILE") or os.environ.get("REQUESTS_CA_BUNDLE")


def http_client() -> httpx.Client:
    return httpx.Client(timeout=httpx.Timeout(120.0, connect=30.0), follow_redirects=True,
                        verify=CA_BUNDLE if CA_BUNDLE else True)


def cached_download(url: str, rel_path: str) -> Path:
    """Download url to DATA_DIR/rel_path once; reuse afterwards."""
    target = DATA_DIR / rel_path
    if target.exists() and target.stat().st_size > 0:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".part")
    with http_client() as client, client.stream("GET", url) as resp:
        resp.raise_for_status()
        with tmp.open("wb") as fh:
            for chunk in resp.iter_bytes(1 << 20):
                fh.write(chunk)
    tmp.replace(target)
    return target


def feature_key(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:20]


BUILDING_SQL = """
INSERT INTO building (source_id, source_feature_id, licence_domain, geom, area_m2, height_m, confidence)
SELECT %(source_id)s, %(fid)s, %(domain)s, g, ST_Area(g::geography), %(height)s, %(confidence)s
FROM (SELECT ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_SetSRID({geom_fn}(%(geom)s), 4326)), 3)) AS g) s
WHERE NOT ST_IsEmpty(g)
ON CONFLICT (source_id, source_feature_id) DO NOTHING
"""


def insert_buildings(conn: psycopg.Connection, source_id: str, rows: Iterable[dict],
                     geom_format: str = "geojson") -> int:
    """rows: dicts with fid, geom (GeoJSON or WKT string), height, confidence."""
    domain = SOURCES[source_id].licence_domain
    geom_fn = {"geojson": "ST_GeomFromGeoJSON", "wkt": "ST_GeomFromText", "wkb": "ST_GeomFromWKB"}[geom_format]
    sql = BUILDING_SQL.format(geom_fn=geom_fn)
    batch: list[dict] = []
    total = 0
    with conn.cursor() as cur:
        for row in rows:
            batch.append({"source_id": source_id, "domain": domain, **row})
            if len(batch) >= 2000:
                cur.executemany(sql, batch)
                total += len(batch)
                batch.clear()
        if batch:
            cur.executemany(sql, batch)
            total += len(batch)
    conn.commit()
    return total
