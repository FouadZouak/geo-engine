import io
import json
import zipfile

import psycopg
import pytest
from fastapi.testclient import TestClient

from geo_engine import auth

AOI = {"type": "Polygon", "coordinates": [[[55.370, 25.280], [55.380, 25.280], [55.380, 25.288],
                                            [55.370, 25.288], [55.370, 25.280]]]}


def _square(lon, lat, d=0.0001):
    return f"POLYGON(({lon} {lat},{lon + d} {lat},{lon + d} {lat + d},{lon} {lat + d},{lon} {lat}))"


@pytest.fixture(scope="module")
def setup(db_url):
    from geo_engine.db import connect

    with connect(db_url) as conn:
        org_a = auth.create_organisation(conn, "org-a")
        org_b = auth.create_organisation(conn, "org-b")
        key_a = auth.create_api_key(conn, org_a)
        key_b = auth.create_api_key(conn, org_b)
        key_ro = auth.create_api_key(conn, org_a, ("read",))
        rows = []
        for i in range(20):
            for j in range(16):
                lon, lat = 55.3702 + i * 0.0005, 25.2802 + j * 0.0005
                rows.append(("ms-buildings", f"t{i}-{j}", _square(lon, lat)))
                rows.append(("overture-osm-buildings", f"o{i}-{j}", _square(lon, lat)))
        conn.cursor().executemany(
            """INSERT INTO building (source_id, source_feature_id, licence_domain, geom, area_m2)
               SELECT %s, %s, s.licence_domain, ST_Multi(ST_GeomFromText(%s, 4326)), 110
               FROM dataset_source s WHERE s.id = %s""",
            [(s, f, w, s) for s, f, w in rows],
        )
        conn.execute("""INSERT INTO place (source_id, source_feature_id, licence_domain, name, category, geom)
                        VALUES ('overture-places', 'p1', 'permissive', 'Café', 'cafe',
                                ST_SetSRID(ST_MakePoint(55.3751, 25.2841), 4326))""")
    from geo_engine.api import app

    return {"client": TestClient(app), "a": key_a, "b": key_b, "ro": key_ro}


def h(key):
    return {"X-API-Key": key}


def test_health_and_auth(setup):
    c = setup["client"]
    assert c.get("/v1/health").json() == {"status": "ok"}
    assert c.get("/v1/aois").status_code == 401
    assert c.get("/v1/aois", headers=h("ge_bad_key")).status_code == 401


def test_full_flow_and_isolation(setup):
    c, a, b = setup["client"], setup["a"], setup["b"]
    r = c.post("/v1/aois", json={"name": "Test AOI", "geometry": AOI}, headers=h(a))
    assert r.status_code == 201, r.text
    aoi_id = r.json()["id"]
    assert 0.8 < r.json()["area_km2"] < 0.95

    stats = c.get(f"/v1/aois/{aoi_id}/stats", headers=h(a)).json()
    ms = next(s for s in stats["buildings_by_source"] if s["source_id"] == "ms-buildings")
    assert ms["count"] == 320 and ms["licence"] == "CDLA-Permissive-2.0"
    assert stats["places"]["total"] == 1

    fc = c.get(f"/v1/aois/{aoi_id}/buildings", headers=h(a)).json()
    assert len(fc["features"]) == 320 and fc["provenance"]["licence_domain"] == "permissive"

    plan = c.post(f"/v1/aois/{aoi_id}/territories", json={"k": 4}, headers=h(a)).json()
    counts = [f["properties"]["building_count"] for f in plan["territories"]["features"]]
    assert len(counts) == 4 and sum(counts) == 320
    assert plan["balance_max_deviation"] <= 0.10

    # tenant isolation
    assert c.get(f"/v1/aois/{aoi_id}", headers=h(b)).status_code == 404
    assert c.get(f"/v1/aois/{aoi_id}/stats", headers=h(b)).status_code == 404
    assert c.get(f"/v1/territory-plans/{plan['id']}", headers=h(b)).status_code == 404
    assert c.get("/v1/aois", headers=h(b)).json() == []

    z = zipfile.ZipFile(io.BytesIO(c.get(f"/v1/aois/{aoi_id}/export", headers=h(a)).content))
    assert "CDLA-Permissive-2.0" in z.read("ATTRIBUTION.txt").decode()
    assert len(json.loads(z.read("buildings.geojson"))["features"]) == 320


def test_validation_keeps_original_and_is_per_tenant(setup):
    c, a, b = setup["client"], setup["a"], setup["b"]
    aoi_id = c.get("/v1/aois", headers=h(a)).json()[0]["id"]
    bid = c.get(f"/v1/aois/{aoi_id}/buildings?limit=1", headers=h(a)).json()["features"][0]["id"]
    new_geom = {"type": "Polygon", "coordinates": [[[55.3702, 25.2802], [55.3704, 25.2802], [55.3704, 25.2804],
                                                    [55.3702, 25.2804], [55.3702, 25.2802]]]}
    r = c.post(f"/v1/buildings/{bid}/validations", headers=h(a),
               json={"status": "corrected", "user": "tester", "geometry": new_geom})
    assert r.status_code == 201, r.text
    assert c.post(f"/v1/buildings/{bid}/validations", headers=h(a),
                  json={"status": "corrected", "user": "tester"}).status_code == 422
    hist = c.get(f"/v1/buildings/{bid}/history", headers=h(a)).json()
    assert hist["original"]["area_m2"] == 110 and len(hist["validations"]) == 1
    assert c.get(f"/v1/buildings/{bid}/history", headers=h(b)).json()["validations"] == []
    feat = c.get(f"/v1/aois/{aoi_id}/buildings?limit=1", headers=h(a)).json()["features"][0]
    assert feat["properties"]["validation_status"] == "corrected"


def test_read_only_key_cannot_write(setup):
    c = setup["client"]
    r = c.post("/v1/aois", json={"name": "x", "geometry": AOI}, headers=h(setup["ro"]))
    assert r.status_code == 403


def test_invalid_inputs(setup):
    c, a = setup["client"], setup["a"]
    big = {"type": "Polygon", "coordinates": [[[54, 24], [56, 24], [56, 26], [54, 26], [54, 24]]]}
    assert c.post("/v1/aois", json={"name": "too big", "geometry": big}, headers=h(a)).status_code == 422
    point = {"type": "Point", "coordinates": [55.37, 25.28]}
    assert c.post("/v1/aois", json={"name": "pt", "geometry": point}, headers=h(a)).status_code == 422
    aoi_id = c.get("/v1/aois", headers=h(a)).json()[0]["id"]
    assert c.post(f"/v1/aois/{aoi_id}/territories", json={"k": 3, "weight": "magic"},
                  headers=h(a)).status_code == 422
    assert c.get(f"/v1/aois/{aoi_id}/buildings?source=nope", headers=h(a)).status_code == 422


def test_vector_tile(setup):
    c = setup["client"]
    # z16 tile containing 55.375 E, 25.284 N
    import mercantile

    t = mercantile.tile(55.375, 25.284, 16)
    r = c.get(f"/v1/tiles/buildings/{t.z}/{t.x}/{t.y}.mvt", headers=h(setup["a"]))
    assert r.status_code == 200 and len(r.content) > 100


def test_licence_guard_rejects_wrong_domain(conn):
    with pytest.raises(psycopg.errors.RaiseException):
        conn.execute("""INSERT INTO building (source_id, source_feature_id, licence_domain, geom, area_m2)
                        VALUES ('overture-buildings', 'x', 'permissive',
                                ST_Multi(ST_GeomFromText('POLYGON((0 0,0 1,1 1,1 0,0 0))', 4326)), 1)""")
    conn.rollback()


def test_evaluate_detects_shift(setup, conn):
    from geo_engine.evaluate import compare, estimate_shift

    bbox = (55.370, 25.280, 55.380, 25.288)
    same = compare(conn, bbox, "ms-buildings", "overture-osm-buildings")
    assert same.recall == 1.0 and same.precision == 1.0
    conn.execute("""UPDATE building SET geom = ST_Translate(geom, 0, 0.00006)
                    WHERE source_id = 'ms-buildings' AND source_feature_id LIKE 't%%'""")
    shifted = compare(conn, bbox, "ms-buildings", "overture-osm-buildings")
    assert shifted.recall < 0.5
    dx, dy = estimate_shift(conn, bbox, "ms-buildings", "overture-osm-buildings", 32640)
    assert 5 < dy < 8 and abs(dx) < 1
    fixed = compare(conn, bbox, "ms-buildings", "overture-osm-buildings", shift_m=(dx, dy))
    assert fixed.recall > 0.95
    conn.rollback()
