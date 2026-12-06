"""Command line: python -m geo_engine.cli <command>

  migrate                       apply SQL migrations and register dataset sources
  create-org NAME               create an organisation and print a new API key (read+write)
  ingest [--aoi KEY] [--only ms,google,overture]
  ingest-aoi AOI_ID              load open data for any saved AOI (same job as the API runs)
  pilot-aois --org-id N         save the three pilot AOIs for an organisation
  evaluate [--aoi KEY] [--out DIR]
  licence-check                 fail if any feature's domain differs from its source's
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict
from pathlib import Path

from shapely.geometry import box, mapping

from geo_engine import auth, service
from geo_engine.aois import PILOT_AOIS
from geo_engine.db import connect, migrate
from geo_engine.sources import register_sources


def cmd_migrate(_: argparse.Namespace) -> int:
    with connect() as conn:
        applied = migrate(conn)
        register_sources(conn)
    print(json.dumps({"applied": applied}))
    return 0


def cmd_create_org(a: argparse.Namespace) -> int:
    with connect() as conn:
        org_id = auth.create_organisation(conn, a.name)
        key = auth.create_api_key(conn, org_id)
    print(json.dumps({"org_id": org_id, "api_key": key}))
    return 0


def cmd_create_user(a: argparse.Namespace) -> int:
    """An account for an existing organisation, e.g. to sign in with the key's data in the browser."""
    import getpass

    from geo_engine import users

    password = a.password or getpass.getpass("Password (8+ characters, empty for a temporary one): ")
    with connect() as conn:
        out = users.add_user(conn, a.org_id, a.email, a.name, a.role, password or None)
    print(json.dumps({"user_id": out["user"]["id"], "email": out["user"]["email"],
                      "temporary_password": out.get("temporary_password")}))
    return 0


def _selected(aoi_key: str | None):
    if aoi_key:
        return [PILOT_AOIS[aoi_key]]
    return list(PILOT_AOIS.values())


def cmd_ingest(a: argparse.Namespace) -> int:
    from geo_engine.ingest import google_ob, microsoft, overture

    only = set((a.only or "ms,google,overture").split(","))
    report = {}
    with connect() as conn:
        for aoi in _selected(a.aoi):
            r: dict = {}
            if "ms" in only:
                t = time.perf_counter()
                r["ms-buildings"] = microsoft.ingest(conn, aoi.bbox)
                r["ms_seconds"] = round(time.perf_counter() - t, 1)
            if "google" in only and aoi.country != "AE":  # no Google OB coverage in the UAE
                t = time.perf_counter()
                r["google-open-buildings-v3"] = google_ob.ingest(conn, aoi.bbox)
                r["google_seconds"] = round(time.perf_counter() - t, 1)
            if "overture" in only:
                t = time.perf_counter()
                r.update(overture.ingest(conn, aoi.bbox))
                r["overture_seconds"] = round(time.perf_counter() - t, 1)
            report[aoi.key] = r
            print(json.dumps({aoi.key: r}), flush=True)
        conn.execute("UPDATE dataset_source SET retrieved_at = now() WHERE id IN ('ms-buildings', 'google-open-buildings-v3')")
    return 0


def cmd_ingest_aoi(a: argparse.Namespace) -> int:
    from geo_engine import jobs

    with connect() as conn:
        row = conn.execute("SELECT org_id FROM aoi WHERE id = %s", (a.aoi_id,)).fetchone()
        if not row:
            print(json.dumps({"error": "aoi not found"}))
            return 1
        job, _ = jobs.enqueue(conn, row["org_id"], a.aoi_id)
    out = jobs.run(job["id"])
    print(json.dumps(out, indent=2, default=str))
    return 0 if out.get("status") == "done" else 1


def cmd_pilot_aois(a: argparse.Namespace) -> int:
    out = []
    with connect() as conn:
        for aoi in PILOT_AOIS.values():
            out.append(service.create_aoi(conn, a.org_id, aoi.name, mapping(box(*aoi.bbox))))
    print(json.dumps(out, default=str))
    return 0


def cmd_evaluate(a: argparse.Namespace) -> int:
    from geo_engine.evaluate import compare, estimate_shift

    results = {}
    pairs = [("ms-buildings", "overture-osm-buildings"),
             ("google-open-buildings-v3", "overture-osm-buildings"),
             ("ms-buildings", "google-open-buildings-v3")]
    with connect() as conn:
        for aoi in _selected(a.aoi):
            results[aoi.key] = {}
            for cand, ref in pairs:
                if aoi.country == "AE" and "google" in cand + ref:
                    continue
                t = time.perf_counter()
                res = asdict(compare(conn, aoi.bbox, cand, ref, utm_epsg=aoi.utm_epsg))
                res["seconds"] = round(time.perf_counter() - t, 1)
                results[aoi.key][f"{cand} vs {ref}"] = res
                shift = estimate_shift(conn, aoi.bbox, cand, ref, aoi.utm_epsg)
                res = asdict(compare(conn, aoi.bbox, cand, ref, shift_m=shift, utm_epsg=aoi.utm_epsg))
                results[aoi.key][f"{cand} vs {ref} (offset removed)"] = res
    text = json.dumps(results, indent=2)
    if a.out:
        Path(a.out).mkdir(parents=True, exist_ok=True)
        (Path(a.out) / "evaluation.json").write_text(text, encoding="utf-8")
    print(text)
    return 0


def cmd_licence_check(_: argparse.Namespace) -> int:
    with connect() as conn:
        bad = conn.execute(
            """SELECT 'building' AS t, count(*) AS n FROM building b JOIN dataset_source s ON s.id = b.source_id
                 WHERE b.licence_domain <> s.licence_domain
               UNION ALL
               SELECT 'place', count(*) FROM place p JOIN dataset_source s ON s.id = p.source_id
                 WHERE p.licence_domain <> s.licence_domain
               UNION ALL
               SELECT 'road', count(*) FROM road r JOIN dataset_source s ON s.id = r.source_id
                 WHERE r.licence_domain <> s.licence_domain"""
        ).fetchall()
        counts = conn.execute(
            """SELECT 'building' AS layer, licence_domain, source_id, count(*) AS n FROM building GROUP BY 2, 3
               UNION ALL SELECT 'place', licence_domain, source_id, count(*) FROM place GROUP BY 2, 3
               UNION ALL SELECT 'road', licence_domain, source_id, count(*) FROM road GROUP BY 2, 3
               ORDER BY 1, 2, 3"""
        ).fetchall()
    mismatches = sum(r["n"] for r in bad)
    print(json.dumps({"mismatches": mismatches, "layers": counts}, indent=2))
    return 1 if mismatches else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="geo-engine")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate").set_defaults(fn=cmd_migrate)
    s = sub.add_parser("create-org")
    s.add_argument("name")
    s.set_defaults(fn=cmd_create_org)
    s = sub.add_parser("create-user", help="an email/password account in an organisation")
    s.add_argument("--org-id", type=int, required=True)
    s.add_argument("--email", required=True)
    s.add_argument("--name", required=True)
    s.add_argument("--role", choices=("manager", "viewer"), default="manager")
    s.add_argument("--password", help="omit to be asked, or leave empty for a temporary one")
    s.set_defaults(fn=cmd_create_user)
    s = sub.add_parser("ingest")
    s.add_argument("--aoi", choices=sorted(PILOT_AOIS))
    s.add_argument("--only")
    s.set_defaults(fn=cmd_ingest)
    s = sub.add_parser("ingest-aoi")
    s.add_argument("aoi_id", type=int)
    s.set_defaults(fn=cmd_ingest_aoi)
    s = sub.add_parser("pilot-aois")
    s.add_argument("--org-id", type=int, required=True)
    s.set_defaults(fn=cmd_pilot_aois)
    s = sub.add_parser("evaluate")
    s.add_argument("--aoi", choices=sorted(PILOT_AOIS))
    s.add_argument("--out")
    s.set_defaults(fn=cmd_evaluate)
    sub.add_parser("licence-check").set_defaults(fn=cmd_licence_check)
    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
