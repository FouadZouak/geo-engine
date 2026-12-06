"""On-demand ingest jobs: coverage cache, partial failure, default layer, one active job per AOI."""
import pytest
from shapely.geometry import box, mapping

from geo_engine import auth, jobs, service

BBOX = (-0.20, 5.55, -0.19, 5.56)  # Accra, Ghana: outside the three pilot cities


def _square(lon, lat, d=0.0001):
    return f"POLYGON(({lon} {lat},{lon + d} {lat},{lon + d} {lat + d},{lon} {lat + d},{lon} {lat}))"


@pytest.fixture()
def fake_adapters(monkeypatch):
    calls = []

    def google(conn, bbox):
        calls.append("google")
        rows = [("google-open-buildings-v3", f"g{bbox[0]}-{i}", _square(bbox[0] + 0.001 + i * 0.0003, bbox[1] + 0.002))
                for i in range(5)]
        conn.cursor().executemany(
            """INSERT INTO building (source_id, source_feature_id, licence_domain, geom, area_m2)
               VALUES (%s, %s, 'permissive', ST_Multi(ST_GeomFromText(%s, 4326)), 100)
               ON CONFLICT DO NOTHING""", rows)
        conn.commit()
        return {"google-open-buildings-v3": len(rows)}

    def ms(conn, bbox):
        calls.append("ms")
        return {"ms-buildings": 0}

    def overture(conn, bbox):
        calls.append("overture")
        raise RuntimeError("network down")

    monkeypatch.setattr(jobs, "ADAPTERS", {"ms": (ms, "r1"), "google": (google, "v3"), "overture": (overture, "o1")})
    return calls


def test_a_job_runs_only_the_groups_it_was_asked_for(conn, db_url, fake_adapters):
    """Cutting sectors needs the roads and nothing else, so a job must be able to skip the rest."""
    org = auth.create_organisation(conn, "jobs-groups")
    aoi = service.create_aoi(conn, org, "Accra groups", mapping(box(-0.30, 5.55, -0.29, 5.56)))
    job, created = jobs.enqueue(conn, org, aoi["id"], ["google"])
    assert created and job["groups"] == ["google"]
    jobs.run(job["id"], db_url)
    assert fake_adapters == ["google"]  # ms and overture were never called
    assert set(jobs.latest(conn, org, aoi["id"])["steps"]) == {"google"}


def test_an_unknown_group_is_refused_before_anything_runs(conn):
    org = auth.create_organisation(conn, "jobs-bad-group")
    aoi = service.create_aoi(conn, org, "Accra bad", mapping(box(-0.40, 5.55, -0.39, 5.56)))
    with pytest.raises(ValueError, match="unknown source groups"):
        jobs.enqueue(conn, org, aoi["id"], ["nope"])
    assert jobs.latest(conn, org, aoi["id"]) is None


def test_job_runs_caches_and_picks_default(conn, db_url, fake_adapters):
    org = auth.create_organisation(conn, "jobs-org")
    aoi = service.create_aoi(conn, org, "Accra", mapping(box(*BBOX)))
    job, created = jobs.enqueue(conn, org, aoi["id"])
    assert created and job["status"] == "queued"
    again, created2 = jobs.enqueue(conn, org, aoi["id"])
    assert not created2 and again["id"] == job["id"]  # one active job per AOI

    out = jobs.run(job["id"], db_url)
    assert out["status"] == "done"  # overture failed, the others worked
    assert out["steps"]["overture"]["status"] == "failed"
    assert out["default_building_source"] == "google-open-buildings-v3"  # MS empty here
    conn.commit()
    row = jobs.latest(conn, org, aoi["id"])
    assert row["status"] == "done" and "overture" in row["error"]
    assert service.get_aoi(conn, org, aoi["id"])["default_building_source"] == "google-open-buildings-v3"

    # a second AOI inside the first: ms and google come from the cache, overture is retried
    fake_adapters.clear()
    inner = service.create_aoi(conn, org, "Accra centre", mapping(box(-0.198, 5.552, -0.192, 5.558)))
    job2, _ = jobs.enqueue(conn, org, inner["id"])
    out2 = jobs.run(job2["id"], db_url)
    assert fake_adapters == ["overture"]
    assert out2["steps"]["ms"]["status"] == "cached" and out2["steps"]["google"]["status"] == "cached"

    # the default layer is used when no source is given
    fc = service.buildings_geojson(conn, org, aoi["id"])
    assert fc["provenance"]["source"] == "google-open-buildings-v3" and len(fc["features"]) == 5


def test_all_sources_failing_marks_job_failed(conn, db_url, monkeypatch):
    def boom(conn, bbox):
        raise OSError("offline")

    monkeypatch.setattr(jobs, "ADAPTERS", {"ms": (boom, None), "overture": (boom, None)})
    org = auth.create_organisation(conn, "jobs-org-2")
    aoi = service.create_aoi(conn, org, "Nowhere", mapping(box(140.0, -30.0, 140.01, -29.99)))
    job, _ = jobs.enqueue(conn, org, aoi["id"])
    out = jobs.run(job["id"], db_url)
    assert out["status"] == "failed" and out["default_building_source"] == "overture-buildings"
    assert jobs.run(job["id"], db_url) == {"skipped": "job is not queued"}


def test_interrupted_jobs_are_closed(conn):
    org = auth.create_organisation(conn, "jobs-org-3")
    aoi = service.create_aoi(conn, org, "Lima", mapping(box(-77.05, -12.06, -77.04, -12.05)))
    jobs.enqueue(conn, org, aoi["id"])
    assert jobs.mark_interrupted(conn) >= 1
    assert jobs.latest(conn, org, aoi["id"])["status"] == "failed"


def test_ingest_endpoints(conn, fake_adapters):
    from fastapi.testclient import TestClient

    from geo_engine.api import app

    org = auth.create_organisation(conn, "jobs-api")
    key = auth.create_api_key(conn, org)
    other = auth.create_api_key(conn, auth.create_organisation(conn, "jobs-api-other"))
    c = TestClient(app)
    geom = mapping(box(36.80, -1.30, 36.81, -1.29))  # Nairobi
    aoi = c.post("/v1/aois", json={"name": "Nairobi", "geometry": geom}, headers={"X-API-Key": key}).json()
    assert "ingest_job" not in aoi  # saving an area downloads nothing until asked
    assert c.get(f"/v1/aois/{aoi['id']}/ingest", headers={"X-API-Key": key}).status_code == 404
    r = c.post(f"/v1/aois/{aoi['id']}/ingest", headers={"X-API-Key": key})
    assert r.status_code == 202
    st = c.get(f"/v1/aois/{aoi['id']}/ingest", headers={"X-API-Key": key}).json()
    assert st["status"] == "done" and st["steps"]["google"]["status"] == "done"
    assert c.get(f"/v1/aois/{aoi['id']}/ingest", headers={"X-API-Key": other}).status_code == 404
    assert c.post(f"/v1/aois/{aoi['id']}/ingest", headers={"X-API-Key": other}).status_code == 404
    bad = c.post(f"/v1/aois/{aoi['id']}/ingest", json={"groups": ["nope"]}, headers={"X-API-Key": key})
    assert bad.status_code == 422 and "unknown source groups" in bad.json()["error"]
    assert c.get(f"/v1/aois/{aoi['id']}", headers={"X-API-Key": key}).json()["default_building_source"] \
        == "google-open-buildings-v3"


def test_overture_is_the_default_where_the_free_layers_miss_most_buildings(conn):
    """Lyon: Microsoft holds a fraction of the buildings Overture holds, so the map opens on Overture."""
    org = auth.create_organisation(conn, "jobs-lyon")
    aoi = service.create_aoi(conn, org, "Lyon", mapping(box(4.830, 45.760, 4.832, 45.762)))

    def add(source, domain, n, start):
        for i in range(n):
            x = 4.8302 + (start + i) * 0.00005
            conn.execute(
                """INSERT INTO building (source_id, source_feature_id, licence_domain, geom, area_m2)
                   VALUES (%s, %s, %s, ST_Multi(ST_MakeEnvelope(%s, 45.7605, %s, 45.7606, 4326)), 50)""",
                (source, f"lyon-{source}-{start + i}", domain, x, x + 0.00002))

    add("ms-buildings", "permissive", 3, 0)
    add("overture-buildings", "odbl", 10, 0)
    assert jobs.choose_default_source(conn, aoi["id"]) == "overture-buildings"
    add("ms-buildings", "permissive", 3, 3)  # 6 against 10: the free layer is good enough
    assert jobs.choose_default_source(conn, aoi["id"]) == "ms-buildings"
    conn.rollback()
