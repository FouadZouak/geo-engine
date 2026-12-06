"""Overture Maps (bbox queries with DuckDB over the public S3 GeoParquet release; nothing is mirrored).

- places    -> permissive domain, kept only when every contributing record is under a permissive licence
- buildings -> ODbL domain (separate layer, ADR-007); OSM-primary buildings also loaded as an
               evaluation reference ('overture-osm-buildings')
- segments  -> ODbL domain (roads)
- divisions -> ODbL domain (named outlines: neighbourhoods, boroughs, localities). Downloaded for
               a map view rather than for an AOI, so ingest_divisions() stands apart from ingest().
"""
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlparse

import duckdb
import psycopg

from geo_engine.ingest.common import DATA_DIR, cached_download
from geo_engine.sources import DIVISION_SUBTYPES, OVERTURE_RELEASE, SOURCES

S3_ROOT = f"s3://overturemaps-us-west-2/release/{OVERTURE_RELEASE}"
PERMISSIVE_LICENCES = {"CDLA-Permissive-2.0", "CDLA-Permissive-1.0", "CC0-1.0", "CC-BY-4.0", "Apache-2.0", "MIT"}


def _load_extension(con: duckdb.DuckDBPyConnection, name: str) -> None:
    try:
        con.execute(f"LOAD {name}")
        return
    except duckdb.Error:
        pass
    version = duckdb.__version__
    url = f"https://extensions.duckdb.org/v{version}/linux_amd64/{name}.duckdb_extension.gz"
    gz = cached_download(url, f"duckdb-ext/v{version}/{name}.duckdb_extension.gz")
    plain = gz.with_suffix("")
    if not plain.exists():
        import gzip
        import shutil

        with gzip.open(gz, "rb") as src, plain.open("wb") as dst:
            shutil.copyfileobj(src, dst)
    con.execute(f"INSTALL '{plain}'")
    con.execute(f"LOAD {name}")


def connect_duckdb() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    _load_extension(con, "httpfs")
    _load_extension(con, "spatial")
    con.execute("SET s3_region='us-west-2'")
    # The release bucket is public: force anonymous access even if AWS_* variables are set.
    con.execute("SET s3_access_key_id=''; SET s3_secret_access_key=''; SET s3_session_token=''")
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if proxy:
        p = urlparse(proxy)
        con.execute(f"SET http_proxy='{p.hostname}:{p.port}'")
    ca = os.environ.get("SSL_CERT_FILE") or os.environ.get("AWS_CA_BUNDLE")
    if ca and Path(ca).exists():
        con.execute(f"SET ca_cert_file='{ca}'")
    return con


def _bbox_filter(bbox: tuple[float, float, float, float]) -> str:
    x0, y0, x1, y1 = (float(v) for v in bbox)
    return f"bbox.xmin <= {x1} AND bbox.xmax >= {x0} AND bbox.ymin <= {y1} AND bbox.ymax >= {y0}"


def fetch_buildings(con, bbox) -> list[tuple]:
    sql = f"""
        SELECT id, sources[1].dataset AS primary_dataset, height, ST_AsWKB(geometry) AS wkb
        FROM read_parquet('{S3_ROOT}/theme=buildings/type=building/*')
        WHERE {_bbox_filter(bbox)}
    """
    return con.execute(sql).fetchall()


def fetch_places(con, bbox) -> list[tuple]:
    sql = f"""
        SELECT id, names."primary", basic_category, confidence,
               list_transform(sources, lambda s: s.license) AS licences, ST_X(geometry), ST_Y(geometry)
        FROM read_parquet('{S3_ROOT}/theme=places/type=place/*')
        WHERE {_bbox_filter(bbox)}
    """
    return con.execute(sql).fetchall()


def fetch_roads(con, bbox) -> list[tuple]:
    sql = f"""
        SELECT id, class, ST_AsWKB(geometry)
        FROM read_parquet('{S3_ROOT}/theme=transportation/type=segment/*')
        WHERE subtype = 'road' AND {_bbox_filter(bbox)}
    """
    return con.execute(sql).fetchall()


def fetch_divisions(con, bbox, subtypes: tuple[str, ...]) -> list[tuple]:
    unknown = [s for s in subtypes if s not in DIVISION_SUBTYPES]
    if unknown:  # the values are interpolated below, so never take one from the caller unchecked
        raise ValueError(f"unknown division subtypes: {unknown}")
    wanted = ", ".join(f"'{s}'" for s in subtypes)
    sql = f"""
        -- English name when Overture has one (sales teams read the map in a shared language),
        -- otherwise the local name: Dubai's outlines are named in Arabic first.
        SELECT id, coalesce(names.common['en'], names."primary") AS name, subtype, country, region,
               ST_AsWKB(geometry) AS wkb
        FROM read_parquet('{S3_ROOT}/theme=divisions/type=division_area/*')
        WHERE class = 'land' AND subtype IN ({wanted}) AND names."primary" IS NOT NULL
          AND {_bbox_filter(bbox)}
    """
    return con.execute(sql).fetchall()


def ingest_divisions(conn: psycopg.Connection, bbox: tuple[float, float, float, float],
                     subtypes: tuple[str, ...] = DIVISION_SUBTYPES) -> dict[str, int]:
    """Load the named outlines covering bbox. Replaced in tests, which never reach the network."""
    con = connect_duckdb()
    rows = fetch_divisions(con, bbox, subtypes)
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO division (source_id, source_feature_id, licence_domain, name, subtype,
                                     country, region, geom, area_km2)
               SELECT 'overture-divisions', %s, 'odbl', %s, %s, %s, %s, g, ST_Area(g::geography) / 1e6
               FROM (SELECT ST_Multi(ST_CollectionExtract(
                        ST_MakeValid(ST_SetSRID(ST_GeomFromWKB(%s), 4326)), 3)) AS g) s
               WHERE NOT ST_IsEmpty(g)
               ON CONFLICT (source_id, source_feature_id) DO UPDATE SET name = EXCLUDED.name""",
            [(r[0], r[1], r[2], r[3], r[4], bytes(r[5])) for r in rows],
        )
    conn.execute("UPDATE dataset_source SET retrieved_at = now() WHERE id = 'overture-divisions'")
    conn.commit()
    return {"overture-divisions": len(rows)}


_ROAD_SQL = """
    INSERT INTO road (source_id, source_feature_id, licence_domain, class, geom)
    SELECT 'overture-roads', %s, 'odbl', %s, ST_Multi(ST_SetSRID(ST_GeomFromWKB(%s), 4326))
    ON CONFLICT (source_id, source_feature_id) DO NOTHING
"""


def _insert_roads(cur, roads: list[tuple]) -> int:
    cur.executemany(_ROAD_SQL, [(r[0], r[1], bytes(r[2])) for r in roads])
    return len(roads)


def ingest_roads(conn: psycopg.Connection, bbox: tuple[float, float, float, float]) -> dict[str, int]:
    """Roads only. Cutting sectors needs nothing else, and this skips the building layers."""
    con = connect_duckdb()
    with conn.cursor() as cur:
        n = _insert_roads(cur, fetch_roads(con, bbox))
    conn.execute("UPDATE dataset_source SET retrieved_at = now() WHERE id = 'overture-roads'")
    conn.commit()
    return {"overture-roads": n}


def ingest(conn: psycopg.Connection, bbox: tuple[float, float, float, float]) -> dict[str, int]:
    con = connect_duckdb()
    counts = {"overture-buildings": 0, "overture-osm-buildings": 0, "overture-places": 0,
              "overture-places-skipped-licence": 0, "overture-roads": 0}
    b_sql = """
        INSERT INTO building (source_id, source_feature_id, licence_domain, geom, area_m2, height_m)
        SELECT %s, %s, %s, g, ST_Area(g::geography), %s
        FROM (SELECT ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_SetSRID(ST_GeomFromWKB(%s), 4326)), 3)) AS g) s
        WHERE NOT ST_IsEmpty(g)
        ON CONFLICT (source_id, source_feature_id) DO NOTHING
    """
    with conn.cursor() as cur:
        rows = fetch_buildings(con, bbox)
        dom = SOURCES["overture-buildings"].licence_domain
        cur.executemany(b_sql, [("overture-buildings", r[0], dom, r[2], bytes(r[3])) for r in rows])
        counts["overture-buildings"] = len(rows)
        osm = [r for r in rows if r[1] == "OpenStreetMap"]
        cur.executemany(b_sql, [("overture-osm-buildings", r[0], dom, r[2], bytes(r[3])) for r in osm])
        counts["overture-osm-buildings"] = len(osm)

        places = []
        for pid, name, cat, conf, licences, x, y in fetch_places(con, bbox):
            if not licences or any(lic not in PERMISSIVE_LICENCES for lic in licences):
                counts["overture-places-skipped-licence"] += 1
                continue
            places.append((pid, name, cat, conf, x, y))
        cur.executemany(
            """INSERT INTO place (source_id, source_feature_id, licence_domain, name, category, confidence, geom)
               VALUES ('overture-places', %s, 'permissive', %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326))
               ON CONFLICT (source_id, source_feature_id) DO NOTHING""",
            places,
        )
        counts["overture-places"] = len(places)

        counts["overture-roads"] = _insert_roads(cur, fetch_roads(con, bbox))
    conn.execute("UPDATE dataset_source SET retrieved_at = now() WHERE id LIKE 'overture-%%'")
    conn.commit()
    return counts


__all__ = ["ingest", "connect_duckdb", "DATA_DIR"]
