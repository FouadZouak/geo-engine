"""A manager's edits: team, assignment, merge, delete, rename and save."""
import pytest
from fastapi.testclient import TestClient

from geo_engine import auth

AOI = {"type": "Polygon", "coordinates": [[[55.870, 25.280], [55.880, 25.280], [55.880, 25.288],
                                            [55.870, 25.288], [55.870, 25.280]]]}
ROADS = [
    ("pl-vertical", "primary", "LINESTRING(55.875 25.278, 55.875 25.290)"),
    ("pl-horizontal", "primary", "LINESTRING(55.868 25.284, 55.882 25.284)"),
]


def h(key):
    return {"X-API-Key": key}


@pytest.fixture(scope="module")
def setup(db_url):
    from geo_engine.db import connect

    with connect(db_url) as conn:
        org = auth.create_organisation(conn, "org-planning")
        other = auth.create_organisation(conn, "org-planning-other")
        conn.cursor().executemany(
            """INSERT INTO road (source_id, source_feature_id, licence_domain, class, geom)
               VALUES ('overture-roads', %s, 'odbl', %s, ST_Multi(ST_GeomFromText(%s, 4326)))""",
            ROADS,
        )
        keys = {"key": auth.create_api_key(conn, org), "other": auth.create_api_key(conn, other),
                "ro": auth.create_api_key(conn, org, ("read",))}
    from geo_engine.api import app

    return {"c": TestClient(app), **keys}


@pytest.fixture
def plan(setup):
    c, key = setup["c"], setup["key"]
    aoi = c.post("/v1/aois", json={"name": "Planning AOI", "geometry": AOI}, headers=h(key)).json()
    r = c.post(f"/v1/aois/{aoi['id']}/sectors", json={"level": "main"}, headers=h(key))
    assert r.status_code == 201, r.text
    assert r.json()["k"] == 4
    return r.json()


def ids(plan):
    return [f["id"] for f in plan["territories"]["features"]]


def test_team_add_list_remove_and_isolation(setup):
    c, key, other = setup["c"], setup["key"], setup["other"]
    a = c.post("/v1/team", json={"name": "Sarah", "email": "sarah@example.com"}, headers=h(key))
    assert a.status_code == 201 and a.json()["color"].startswith("#")
    assert c.post("/v1/team", json={"name": "sarah"}, headers=h(key)).status_code == 422  # same name
    assert c.post("/v1/team", json={"name": "Bad", "email": "nope"}, headers=h(key)).status_code == 422
    assert c.post("/v1/team", json={"name": "Ro"}, headers=h(setup["ro"])).status_code == 403
    assert [m["name"] for m in c.get("/v1/team", headers=h(key)).json()] == ["Sarah"]
    assert c.get("/v1/team", headers=h(other)).json() == []
    assert c.delete(f"/v1/team/{a.json()['id']}", headers=h(other)).status_code == 404
    assert c.delete(f"/v1/team/{a.json()['id']}", headers=h(key)).status_code == 200


def test_assign_a_zone_then_remove_the_person(setup, plan):
    c, key = setup["c"], setup["key"]
    omar = c.post("/v1/team", json={"name": "Omar"}, headers=h(key)).json()
    first = ids(plan)[0]
    p = c.put(f"/v1/territories/{first}/assignee", json={"assignee_id": omar["id"]}, headers=h(key)).json()
    props = p["territories"]["features"][0]["properties"]
    assert props["assignee"] == "Omar" and props["assignee_color"] == omar["color"]
    # another organisation's person cannot be given the zone, nor can they touch it
    stranger = c.post("/v1/team", json={"name": "Stranger"}, headers=h(setup["other"])).json()
    assert c.put(f"/v1/territories/{first}/assignee", json={"assignee_id": stranger["id"]},
                 headers=h(key)).status_code == 422
    assert c.put(f"/v1/territories/{first}/assignee", json={"assignee_id": None},
                 headers=h(setup["other"])).status_code == 404
    gone = c.delete(f"/v1/team/{omar['id']}", headers=h(key)).json()
    assert gone["zones_unassigned"] == 1
    p = c.get(f"/v1/territory-plans/{plan['id']}", headers=h(key)).json()
    assert p["territories"]["features"][0]["properties"]["assignee"] is None


def test_merge_delete_rename_and_save(setup, plan):
    c, key = setup["c"], setup["key"]
    lina = c.post("/v1/team", json={"name": "Lina"}, headers=h(key)).json()
    t1, t2, t3, t4 = ids(plan)
    area = {f["id"]: f["properties"]["area_km2"] for f in plan["territories"]["features"]}
    body = {"name": "Dubai Q1", "zones": [
        {"members": [t3], "name": "South", "assignee_id": None},
        {"members": [t1, t2], "name": "North", "assignee_id": lina["id"]},
    ]}  # t4 is deleted
    r = c.put(f"/v1/territory-plans/{plan['id']}", json=body, headers=h(key))
    assert r.status_code == 200, r.text
    saved = r.json()
    assert saved["name"] == "Dubai Q1" and saved["saved_at"] and saved["k"] == 2
    assert saved["changes"] == {"merged": 1, "deleted": 1, "zones": 2}
    feats = saved["territories"]["features"]
    assert [f["properties"]["name"] for f in feats] == ["South", "North"]
    assert [f["properties"]["idx"] for f in feats] == [1, 2]
    north = feats[1]
    assert north["id"] == t1 and north["properties"]["assignee"] == "Lina"
    assert north["properties"]["area_km2"] == pytest.approx(area[t1] + area[t2], rel=1e-3)
    listed = c.get(f"/v1/aois/{saved['aoi_id']}/territories", headers=h(key)).json()
    assert any(p["id"] == plan["id"] and p["name"] == "Dubai Q1" for p in listed)


def test_bad_saves_change_nothing(setup, plan):
    c, key = setup["c"], setup["key"]
    t1, t2, *_ = ids(plan)
    url = f"/v1/territory-plans/{plan['id']}"
    bad = [
        {"name": "X", "zones": [{"members": [t1], "name": "A"}, {"members": [t1], "name": "B"}]},
        {"name": "X", "zones": [{"members": [999999], "name": "A"}]},
        {"name": "X", "zones": [{"members": [t1], "name": "A", "assignee_id": 999999}]},
        {"name": "X", "zones": []},
        {"name": "", "zones": [{"members": [t1], "name": "A"}]},
        {"name": "X", "zones": [{"members": [t1], "name": "   "}]},
    ]
    for b in bad:
        assert c.put(url, json=b, headers=h(key)).status_code == 422, b
    assert c.put(url, json={"name": "X", "zones": [{"members": [t1], "name": "A"}]},
                 headers=h(setup["other"])).status_code == 404
    assert c.put(url, json={"name": "X", "zones": [{"members": [t1], "name": "A"}]},
                 headers=h(setup["ro"])).status_code == 403
    p = c.get(url, headers=h(key)).json()
    assert p["k"] == 4 and p["name"] is None and len(p["territories"]["features"]) == 4


def test_merging_a_grouped_plan_keeps_its_blocks(setup):
    c, key = setup["c"], setup["key"]
    aoi = c.post("/v1/aois", json={"name": "Blocks AOI", "geometry": AOI}, headers=h(key)).json()
    p = c.post(f"/v1/aois/{aoi['id']}/road-territories", json={"k": 2, "level": "main"}, headers=h(key))
    assert p.status_code == 201, p.text
    p = p.json()
    t1, t2 = ids(p)
    saved = c.put(f"/v1/territory-plans/{p['id']}", json={"name": "One zone", "zones": [
        {"members": [t1, t2], "name": "Everything"}]}, headers=h(key)).json()
    assert {b["properties"]["territory_id"] for b in saved["blocks"]["features"]} == {t1}
    assert len(saved["blocks"]["features"]) == 4


def test_delete_plan(setup, plan):
    c, key = setup["c"], setup["key"]
    assert c.delete(f"/v1/territory-plans/{plan['id']}", headers=h(setup["other"])).status_code == 404
    assert c.delete(f"/v1/territory-plans/{plan['id']}", headers=h(key)).status_code == 200
    assert c.get(f"/v1/territory-plans/{plan['id']}", headers=h(key)).status_code == 404


def test_zones_from_named_neighbourhoods(setup, monkeypatch):
    from geo_engine.ingest import overture

    def fake(conn, bbox, subtypes=None):
        conn.cursor().executemany(
            """INSERT INTO division (source_id, source_feature_id, licence_domain, name, subtype, geom, area_km2)
               SELECT 'overture-divisions', %s, 'odbl', %s, 'neighborhood', g, ST_Area(g::geography) / 1e6
               FROM (SELECT ST_Multi(ST_GeomFromText(%s, 4326)) AS g) s
               ON CONFLICT (source_id, source_feature_id) DO NOTHING""",
            [("pl-west", "Al West", "POLYGON((55.860 25.270,55.875 25.270,55.875 25.295,55.860 25.295,55.860 25.270))"),
             ("pl-east", "Al East", "POLYGON((55.875 25.270,55.878 25.270,55.878 25.295,55.875 25.295,55.875 25.270))")])
        conn.commit()
        return {"overture-divisions": 2}

    monkeypatch.setattr(overture, "ingest_divisions", fake)
    c, key = setup["c"], setup["key"]
    aoi = c.post("/v1/aois", json={"name": "Hoods AOI", "geometry": AOI}, headers=h(key)).json()
    r = c.post(f"/v1/aois/{aoi['id']}/neighbourhood-zones", json={"subtype": "neighborhood"}, headers=h(key))
    assert r.status_code == 201, r.text
    names = [f["properties"]["name"] for f in r.json()["territories"]["features"]]
    assert names == ["Al East", "Al West", "Rest of the area"]  # 55.878–55.880 is named by nobody
    total = sum(f["properties"]["area_km2"] for f in r.json()["territories"]["features"])
    assert total == pytest.approx(aoi["area_km2"], rel=1e-3)
    assert c.post(f"/v1/aois/{aoi['id']}/neighbourhood-zones", json={"subtype": "planet"},
                  headers=h(key)).status_code == 422
    assert c.post(f"/v1/aois/{aoi['id']}/neighbourhood-zones", json={},
                  headers=h(setup["other"])).status_code == 404


def test_union_preview_saves_nothing(setup, plan):
    c, key = setup["c"], setup["key"]
    t1, t2, *_ = ids(plan)
    url = f"/v1/territory-plans/{plan['id']}/union-preview"
    r = c.post(url, json={"members": [t1, t2]}, headers=h(key))
    assert r.status_code == 200, r.text
    assert r.json()["geometry"]["type"] == "MultiPolygon" and r.json()["pieces"] == 1
    assert c.post(url, json={"members": [t1, 999999]}, headers=h(key)).status_code == 422
    assert c.post(url, json={"members": [t1]}, headers=h(setup["other"])).status_code == 404
    assert c.post(url, json={"members": [t1]}, headers=h(setup["ro"])).status_code == 200
    assert c.get(f"/v1/territory-plans/{plan['id']}", headers=h(key)).json()["k"] == 4
