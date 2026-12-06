"""Vector-first benchmark (NFR-1: 100 km² AOI analysed in < 5 min on a CPU VPS).

Measures, for one bounding box: ingest (Microsoft + Overture), AOI creation, statistics and
territory generation. Prints JSON. Usage:
  python scripts/bench_vector.py --bbox 55.30,25.18,55.40,25.27 --country AE --org-id 1
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import time

from shapely.geometry import box, mapping

from geo_engine import service
from geo_engine.db import connect
from geo_engine.ingest import microsoft, overture


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--bbox", required=True)
    p.add_argument("--country", required=True, choices=["AE", "DZ"])
    p.add_argument("--org-id", type=int, required=True)
    p.add_argument("--k", type=int, default=10)
    a = p.parse_args()
    bbox = tuple(float(v) for v in a.bbox.split(","))
    out: dict = {"cpu_count": os.cpu_count(), "machine": platform.machine(), "bbox": bbox}
    with connect() as conn:
        t = time.perf_counter()
        out["ms_buildings"] = microsoft.ingest(conn, bbox, a.country)
        out["ingest_microsoft_s"] = round(time.perf_counter() - t, 1)
        t = time.perf_counter()
        out["overture"] = overture.ingest(conn, bbox)
        out["ingest_overture_s"] = round(time.perf_counter() - t, 1)

        t0 = time.perf_counter()
        aoi = service.create_aoi(conn, a.org_id, f"bench {a.bbox}", mapping(box(*bbox)))
        out["area_km2"] = round(aoi["area_km2"], 1)
        t = time.perf_counter()
        stats = service.aoi_stats(conn, a.org_id, aoi["id"])
        out["stats_s"] = round(time.perf_counter() - t, 2)
        out["buildings_in_aoi"] = {s["source_id"]: s["count"] for s in stats["buildings_by_source"]}
        t = time.perf_counter()
        plan = service.create_territories(conn, a.org_id, aoi["id"], a.k)
        out["territories_s"] = round(time.perf_counter() - t, 2)
        out["territory_balance_max_deviation"] = round(plan["balance_max_deviation"], 3)
        out["analysis_total_s"] = round(time.perf_counter() - t0, 2)
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
