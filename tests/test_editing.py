"""Cutting a zone in two, sharing zones out evenly, versions and comparison, share links."""
import pytest
from fastapi.testclient import TestClient

from geo_engine import auth

# Its own corner of the map (lon 55.91-55.92): other test modules use other places.
AOI = {"type": "Polygon", "coordinates": [[[55.910, 25.280], [55.920, 25.280], [55.920, 25.288],
                                            [55.910, 25.288], [55.910, 25.280]]]}
ROADS = [
    ("ed-vertical", "primary", "LINESTRING(55.915 25.278, 55.915 25.290)"),
    ("ed-horizontal", "primary", "LINESTRING(55.908 25.284, 55.922 25.284)"),
]


def h(key):
    return {"X-API-Key": key}


@pytest.fixture(scope="module")
def setup(db_url):
    from geo_engine.db import connect

    with connect(db_url) as conn:
        org = auth.create_organisation(conn, "org-editing")
        other = auth.create_organisation(conn, "org-editing-other")
        conn.cursor().executemany(
            """INSERT INTO road (source_id, source_feature_id, licence_domain, class, geom)
               VALUES ('overture-roads', %s, 'odbl', %s, ST_Multi(ST_GeomFromText(%s, 4326)))""",
            ROADS,
        )
        keys = {"key": auth.create_api_key(conn, org), "other": auth.create_api_key(conn, other),
                "ro": auth.create_api_key(conn, org, ("read",))}
    from geo_engine.api import app

    c = TestClient(app)
    team = [c.post("/v1/team", json={"name": n}, headers=h(keys["key"])).json() for n in ("Ana", "Ben")]
    return {"c": c, "team": team, **keys}


@pytest.fixture
def plan(setup):
    c, key = setup["c"], setup["key"]
    aoi = c.post("/v1/aois", json={"name": "Editing AOI", "geometry": AOI}, headers=h(key)).json()
    r = c.post(f"/v1/aois/{aoi['id']}/sectors", json={"level": "main"}, headers=h(key))
    assert r.status_code == 201 and r.json()["k"] == 4, r.text
    return r.json()


def zones(plan):
    return plan["territories"]["features"]


def test_split_then_save(setup, plan):
    c, key = setup["c"], setup["key"]
    first = zones(plan)[0]
    xs = [p[0] for p in first["geometry"]["coordinates"][0][0]]
    mid = (min(xs) + max(xs)) / 2
    line = {"type": "LineString", "coordinates": [[mid, 25.270], [mid, 25.300]]}
    r = c.post(f"/v1/territory-plans/{plan['id']}/split", json={"members": [first["id"]], "line": line},
               headers=h(key))
    assert r.status_code == 201, r.text
    pieces = r.json()["pieces"]["features"]
    assert len(pieces) == 2
    assert {p["properties"]["name"][-1] for p in pieces} == {"A", "B"}
    total = sum(p["properties"]["area_km2"] for p in pieces)
    assert total == pytest.approx(first["properties"]["area_km2"], rel=1e-3)
    # the pieces wait outside the plan until it is saved
    assert len(zones(c.get(f"/v1/territory-plans/{plan['id']}", headers=h(key)).json())) == 4
    body = {"name": "With a cut", "zones": [
        {"members": [p["id"]], "name": p["properties"]["name"]} for p in pieces
    ] + [{"members": [z["id"]], "name": z["properties"]["name"]} for z in zones(plan)[1:]]}
    saved = c.put(f"/v1/territory-plans/{plan['id']}", json=body, headers=h(key))
    assert saved.status_code == 200, saved.text
    assert saved.json()["k"] == 5 and saved.json()["changes"]["deleted"] == 1
    assert sorted(f["id"] for f in zones(saved.json())) == sorted([p["id"] for p in pieces] + [z["id"] for z in zones(plan)[1:]])


def test_a_line_that_misses_is_refused_and_others_cannot_cut(setup, plan):
    c, key = setup["c"], setup["key"]
    first = zones(plan)[0]["id"]
    miss = {"type": "LineString", "coordinates": [[56.5, 25.0], [56.6, 25.1]]}
    r = c.post(f"/v1/territory-plans/{plan['id']}/split", json={"members": [first], "line": miss}, headers=h(key))
    assert r.status_code == 422 and "does not cut" in r.json()["error"]
    bad = {"type": "Point", "coordinates": [55.91, 25.28]}
    assert c.post(f"/v1/territory-plans/{plan['id']}/split", json={"members": [first], "line": bad},
                  headers=h(key)).status_code == 422
    line = {"type": "LineString", "coordinates": [[55.912, 25.27], [55.912, 25.30]]}
    assert c.post(f"/v1/territory-plans/{plan['id']}/split", json={"members": [first], "line": line},
                  headers=h(setup["other"])).status_code == 404
    assert c.post(f"/v1/territory-plans/{plan['id']}/split", json={"members": [first], "line": line},
                  headers=h(setup["ro"])).status_code == 403


def test_rebalance_shares_zones_between_people(setup, plan):
    c, key = setup["c"], setup["key"]
    ana, ben = setup["team"]
    body = {"zones": [{"members": [z["id"]], "value": z["properties"]["area_km2"],
                       "assignee_id": ana["id"]} for z in zones(plan)],
            "member_ids": [ana["id"], ben["id"]]}
    r = c.post(f"/v1/territory-plans/{plan['id']}/rebalance", json=body, headers=h(setup["ro"]))
    assert r.status_code == 200, r.text
    out = r.json()
    assert sorted(out["assignments"].count(m) for m in (ana["id"], ben["id"])) == [2, 2]
    assert out["max_deviation_after"] < out["max_deviation_before"]
    assert out["moved"] == 2  # Ana keeps half of what she had
    # more people than zones, or a stranger's person, is refused
    many = {**body, "member_ids": [ana["id"], ben["id"]] + [
        c.post("/v1/team", json={"name": f"Extra {i}"}, headers=h(key)).json()["id"] for i in range(3)]}
    assert c.post(f"/v1/territory-plans/{plan['id']}/rebalance", json=many, headers=h(key)).status_code == 422
    for m in many["member_ids"][2:]:
        c.delete(f"/v1/team/{m}", headers=h(key))
    stranger = c.post("/v1/team", json={"name": "Stranger"}, headers=h(setup["other"])).json()
    assert c.post(f"/v1/territory-plans/{plan['id']}/rebalance",
                  json={**body, "member_ids": [stranger["id"]]}, headers=h(key)).status_code == 422


def test_copy_compare_and_share(setup, plan):
    c, key = setup["c"], setup["key"]
    ana, ben = setup["team"]
    zs = zones(plan)
    q1 = {"name": "Q1", "zones": [{"members": [z["id"]], "name": z["properties"]["name"],
                                   "assignee_id": ana["id"] if i < 2 else ben["id"]} for i, z in enumerate(zs)]}
    assert c.put(f"/v1/territory-plans/{plan['id']}", json=q1, headers=h(key)).status_code == 200
    copy = c.post(f"/v1/territory-plans/{plan['id']}/copy", json={"name": "Q2"}, headers=h(key))
    assert copy.status_code == 201, copy.text
    q2 = copy.json()
    assert q2["name"] == "Q2" and q2["k"] == 4 and q2["saved_at"]
    assert [z["properties"]["assignee_id"] for z in zones(q2)] == [ana["id"], ana["id"], ben["id"], ben["id"]]
    # in Q2 Ben takes one of Ana's zones
    edit = {"name": "Q2", "zones": [{"members": [z["id"]], "name": z["properties"]["name"],
                                     "assignee_id": ana["id"] if i < 1 else ben["id"]}
                                    for i, z in enumerate(zones(q2))]}
    assert c.put(f"/v1/territory-plans/{q2['id']}", json=edit, headers=h(key)).status_code == 200
    diff = c.get(f"/v1/territory-plans/{q2['id']}/compare/{plan['id']}", headers=h(setup["ro"])).json()
    moved_km2 = zs[1]["properties"]["area_km2"]
    assert diff["same_area"] and diff["changed_km2"] == pytest.approx(moved_km2, rel=1e-3)
    people = {p["name"]: p for p in diff["people"]}
    assert people["Ben"]["gained_km2"] == pytest.approx(moved_km2, rel=1e-3)
    assert people["Ana"]["lost_km2"] == pytest.approx(moved_km2, rel=1e-3)
    assert people["Ana"]["before_zones"] == 2 and people["Ana"]["after_zones"] == 1
    feat = diff["changes"]["features"][0]["properties"]
    assert feat["from"] == "Ana" and feat["to"] == "Ben"
    assert c.get(f"/v1/territory-plans/{q2['id']}/compare/{plan['id']}",
                 headers=h(setup["other"])).status_code == 404

    # a link for Ben shows his zones only, to anyone, and nothing once revoked
    link = c.post(f"/v1/territory-plans/{q2['id']}/share", json={"member_id": ben["id"]}, headers=h(key))
    assert link.status_code == 201, link.text
    token = link.json()["token"]
    view = c.get(f"/v1/shared/{token}")
    assert view.status_code == 200
    v = view.json()
    assert v["member"]["name"] == "Ben" and len(v["zones"]["features"]) == 3
    assert "assignee_id" not in v["zones"]["features"][0]["properties"]
    assert "OpenStreetMap" in v["attribution"]
    assert c.get(f"/s/{token}").status_code == 200
    kml = c.get(f"/v1/shared/{token}/kml")
    assert kml.status_code == 200 and b"<kml" in kml.content
    whole = c.post(f"/v1/territory-plans/{q2['id']}/share", json={"member_id": None}, headers=h(key)).json()
    assert len(c.get(f"/v1/shared/{whole['token']}").json()["zones"]["features"]) == 4
    listed = c.get(f"/v1/territory-plans/{q2['id']}/share", headers=h(key)).json()
    assert [l["member"] for l in listed] == ["Ben", None] and "token" not in listed[0]
    assert c.delete(f"/v1/share-links/{link.json()['id']}", headers=h(setup["other"])).status_code == 404
    assert c.delete(f"/v1/share-links/{link.json()['id']}", headers=h(key)).status_code == 200
    assert c.get(f"/v1/shared/{token}").status_code == 404
    assert c.get("/v1/shared/sh_made-up").status_code == 404
    # a draft never saved cannot be shared
    aoi = c.post("/v1/aois", json={"name": "Draft AOI", "geometry": AOI}, headers=h(key)).json()
    draft = c.post(f"/v1/aois/{aoi['id']}/sectors", json={"level": "main"}, headers=h(key)).json()
    assert c.post(f"/v1/territory-plans/{draft['id']}/share", json={}, headers=h(key)).status_code == 422


def test_a_cut_zone_hands_its_road_blocks_to_its_pieces(setup):
    c, key = setup["c"], setup["key"]
    aoi = c.post("/v1/aois", json={"name": "Blocks AOI", "geometry": AOI}, headers=h(key)).json()
    plan = c.post(f"/v1/aois/{aoi['id']}/road-territories", json={"k": 2, "level": "main"}, headers=h(key))
    assert plan.status_code == 201, plan.text
    plan = plan.json()
    a, b = zones(plan)
    line = {"type": "LineString", "coordinates": [[55.9125, 25.27], [55.9125, 25.30]]}
    pieces = c.post(f"/v1/territory-plans/{plan['id']}/split", json={"members": [a["id"], b["id"]], "line": line},
                    headers=h(key)).json()["pieces"]["features"]
    assert len(pieces) == 2
    body = {"name": "Cut blocks", "zones": [{"members": [p["id"]], "name": p["properties"]["name"]} for p in pieces]}
    saved = c.put(f"/v1/territory-plans/{plan['id']}", json=body, headers=h(key)).json()
    owners = {blk["properties"]["territory_id"] for blk in saved["blocks"]["features"]}
    assert owners == {p["id"] for p in pieces}
    area = sum(z["properties"]["area_km2"] for z in zones(plan))
    assert sum(z["properties"]["area_km2"] for z in zones(saved)) == pytest.approx(area, rel=1e-3)
    # the weights follow the area of what each piece holds
    assert sum(blk["properties"]["weight_value"] for blk in saved["blocks"]["features"]) == pytest.approx(area, rel=1e-2)
