"""Google Open Buildings v3 polygons (used under the CC BY 4.0 option) for a bounding box.

Files are partitioned by S2 level-4 cell. Coverage: Africa, South/South-East Asia, Latin America;
the UAE is not covered (the Dubai cell returns 404 — checked 2026-12-06).
"""
from __future__ import annotations

import csv
import gzip
import sys
from typing import Iterator

import httpx
import psycopg
import s2sphere

from geo_engine.ingest.common import cached_download, insert_buildings

BASE = "https://storage.googleapis.com/open-buildings-data/v3/polygons_s2_level_4_gzip/{token}_buildings.csv.gz"


def s2_tokens(bbox: tuple[float, float, float, float]) -> set[str]:
    x0, y0, x1, y1 = bbox
    tokens = set()
    for lat in (y0, y1):
        for lon in (x0, x1):
            cell = s2sphere.CellId.from_lat_lng(s2sphere.LatLng.from_degrees(lat, lon)).parent(4)
            tokens.add(cell.to_token())
    return tokens


def iter_features(bbox: tuple[float, float, float, float]) -> Iterator[dict]:
    x0, y0, x1, y1 = bbox
    csv.field_size_limit(sys.maxsize)
    for token in sorted(s2_tokens(bbox)):
        try:
            path = cached_download(BASE.format(token=token), f"google-ob/{token}_buildings.csv.gz")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                continue  # cell not covered
            raise
        with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
            for r in csv.DictReader(fh):
                lat, lon = float(r["latitude"]), float(r["longitude"])
                if not (x0 <= lon <= x1 and y0 <= lat <= y1):
                    continue
                yield {
                    "fid": r["full_plus_code"],
                    "geom": r["geometry"],
                    "height": None,
                    "confidence": float(r["confidence"]),
                }


def ingest(conn: psycopg.Connection, bbox: tuple[float, float, float, float]) -> int:
    return insert_buildings(conn, "google-open-buildings-v3", iter_features(bbox), geom_format="wkt")
