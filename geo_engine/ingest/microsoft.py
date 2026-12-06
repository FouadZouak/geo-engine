"""Microsoft Global ML Building Footprints (CDLA-Permissive-2.0) for a bounding box.

Files are partitioned by country and zoom-9 quadkey; each line is a GeoJSON feature.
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
COUNTRY_REGION = {"AE": "UnitedArabEmirates", "DZ": "Algeria"}


def quadkeys(bbox: tuple[float, float, float, float]) -> set[str]:
    return {mercantile.quadkey(t) for t in mercantile.tiles(*bbox, zooms=9)}


def file_urls(bbox: tuple[float, float, float, float], country: str) -> list[str]:
    links = cached_download(LINKS_URL, "microsoft/dataset-links.csv")
    wanted = quadkeys(bbox)
    region = COUNTRY_REGION[country]
    with links.open(newline="", encoding="utf-8") as fh:
        return [r["Url"] for r in csv.DictReader(fh) if r["Location"] == region and r["QuadKey"] in wanted]


def iter_features(bbox: tuple[float, float, float, float], country: str) -> Iterator[dict]:
    clip = box(*bbox)
    for url in file_urls(bbox, country):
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


def ingest(conn: psycopg.Connection, bbox: tuple[float, float, float, float], country: str) -> int:
    return insert_buildings(conn, "ms-buildings", iter_features(bbox, country))
