"""Microsoft Global ML Building Footprints (CDLA-Permissive-2.0) for a bounding box.

Files are partitioned by region and zoom-9 quadkey; each line is a GeoJSON feature. Worldwide: a
quadkey is matched in every region (a border tile can appear under two regions; duplicates are
removed by the unique key on insert).
"""
from __future__ import annotations

import csv
import gzip
import json
from typing import Iterator

import mercantile
import psycopg
from shapely.geometry import box, shape

from geo_engine.ingest.common import cached_download, feature_key, insert_buildings

LINKS_URL = "https://minedbuildings.z5.web.core.windows.net/global-buildings/dataset-links.csv"


def quadkeys(bbox: tuple[float, float, float, float]) -> set[str]:
    return {mercantile.quadkey(t) for t in mercantile.tiles(*bbox, zooms=9)}


def file_urls(bbox: tuple[float, float, float, float]) -> list[str]:
    links = cached_download(LINKS_URL, "microsoft/dataset-links.csv")
    wanted = quadkeys(bbox)
    with links.open(newline="", encoding="utf-8") as fh:
        return sorted({r["Url"] for r in csv.DictReader(fh) if r["QuadKey"].zfill(9) in wanted})


def iter_features(bbox: tuple[float, float, float, float]) -> Iterator[dict]:
    clip = box(*bbox)
    for url in file_urls(bbox):
        path = cached_download(url, "microsoft/" + url.split("global-buildings/", 1)[1])
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            for line in fh:
                feat = json.loads(line)
                geom = feat["geometry"]
                if not shape(geom).intersects(clip):
                    continue
                props = feat.get("properties") or {}
                height = props.get("height")
                conf = props.get("confidence")
                coords = json.dumps(geom["coordinates"], separators=(",", ":"))
                yield {
                    "fid": feature_key(coords),
                    "geom": json.dumps(geom),
                    "height": height if height is not None and height >= 0 else None,
                    "confidence": conf if conf is not None and conf >= 0 else None,
                }


def ingest(conn: psycopg.Connection, bbox: tuple[float, float, float, float]) -> int:
    return insert_buildings(conn, "ms-buildings", iter_features(bbox))
