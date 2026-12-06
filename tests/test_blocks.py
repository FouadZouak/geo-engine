"""Handing one road block to another territory, and reshaping both from their blocks."""
import pytest
from fastapi.testclient import TestClient

from geo_engine import auth

# 55.570..55.580 lon, 25.280..25.288 lat, cut into 2 columns x 3 rows by three roads.
AOI = {"type": "Polygon", "coordinates": [[[55.570, 25.280], [55.580, 25.280], [55.580, 25.288],
                                            [55.570, 25.288], [55.570, 25.280]]]}
ROADS = [
    ("m-vertical", "primary", "LINESTRING(55.575 25.278, 55.575 25.290)"),
    ("m-south", "primary", "LINESTRING(55.568 25.2827, 55.582 25.2827)"),
    ("m-north", "primary", "LINESTRING(55.568 25.2853, 55.582 25.2853)"),
]


@pytest.fixture(scope="module")
def setup(db_url):
    from geo_engine.db import connect

    with connect(db_url) as conn:
        org = auth.create_organisation(conn, "org-blocks")
        other = auth.create_organisation(conn, "org-blocks-other")
        conn.cursor().executemany(
            """INSERT INTO road (source_id, source_feature_id, licence_domain, class, geom)
               VALUES ('overture-roads', %s, 'odbl', %s, ST_Multi(ST_GeomFromText(%s, 4326)))""",
            ROADS,
        )
        keys = {"key": auth.create_api_key(conn, org),
                "other": auth.create_api_key(conn, other),
                "readonly": auth.create_api_key(conn, org, scopes=("read",))}
    from geo_engine.api import app

    return {"client": TestClient(app), **keys}


def h(key):
    return {"X-API-Key": key}


def _plan(setup, k=2, path="road-territories", body=None):
    c, key = setup["client"], setup["key"]
    aoi = c.post("/v1/aois", json={"name": "Block AOI", "geometry": AOI}, headers=h(key))
    assert aoi.status_code == 201, aoi.text
    r = c.post(f"/v1/aois/{aoi.json()['id']}/{path}",
               json=body if body is not None else {"k": k, "level": "main", "weight": "area"},
               headers=h(key))
    assert r.status_code == 201, r.text
    return r.json()


@pytest.fixture
def plan(setup):
    return _plan(setup)


def test_a_grouped_plan_keeps_its_six_blocks(plan):
    assert plan["params"]["blocks"] == 6
    feats = plan["blocks"]["features"]
    assert len(feats) == 6
    owners = {f["properties"]["territory_id"] for f in feats}
    assert owners == {f["id"] for f in plan["territories"]["features"]}
    assert all(f["properties"]["weight_value"] > 0 for f in feats)


def test_every_territory_starts_in_one_piece(plan):
    assert [f["properties"]["pieces"] for f in plan["territories"]["features"]] == [1, 1]


def test_a_plan_cut_in_straight_lines_has_no_blocks(setup):
    p = _plan(setup, path="sectors", body={"level": "main"})
    assert p["blocks"] is None


def test_moving_a_block_reshapes_both_territories(setup, plan):
    c, key = setup["client"], setup["key"]
    a, b = plan["territories"]["features"]
    before = {f["id"]: f["properties"]["weight_value"] for f in (a, b)}
    moved = next(f for f in plan["blocks"]["features"] if f["properties"]["territory_id"] == a["id"])

    r = c.patch(f"/v1/territory-blocks/{moved['id']}", json={"territory_id": b["id"]},
                headers=h(key))
    assert r.status_code == 200, r.text
    after = r.json()
    holders = {f["id"]: f["properties"]["territory_id"] for f in after["blocks"]["features"]}
    assert holders[moved["id"]] == b["id"]

    weights = {f["id"]: f["properties"]["weight_value"] for f in after["territories"]["features"]}
    assert weights[a["id"]] < before[a["id"]]
    assert weights[b["id"]] > before[b["id"]]
    # Nothing is created or lost: the blocks still cover the same ground.
    assert sum(weights.values()) == pytest.approx(sum(before.values()), rel=1e-6)
    # The areas follow the new shapes, not the old ones.
    areas = {f["id"]: f["properties"]["area_km2"] for f in after["territories"]["features"]}
    assert areas[b["id"]] > areas[a["id"]]


def test_a_block_cannot_go_where_it_already_is(setup, plan):
    c, key = setup["client"], setup["key"]
    block = plan["blocks"]["features"][0]
    r = c.patch(f"/v1/territory-blocks/{block['id']}",
                json={"territory_id": block["properties"]["territory_id"]}, headers=h(key))
    assert r.status_code == 422
    assert "already" in r.json()["error"]


def test_the_last_block_of_a_territory_cannot_be_moved(setup):
    """With one block each, every move would empty a territory."""
    c, key = setup["client"], setup["key"]
    p = _plan(setup, k=6)
    block = p["blocks"]["features"][0]
    target = next(f["id"] for f in p["territories"]["features"]
                  if f["id"] != block["properties"]["territory_id"])
    r = c.patch(f"/v1/territory-blocks/{block['id']}", json={"territory_id": target},
                headers=h(key))
    assert r.status_code == 422
    assert "emptied" in r.json()["error"]


def test_a_territory_of_another_plan_is_refused(setup, plan):
    c, key = setup["client"], setup["key"]
    elsewhere = _plan(setup)
    block = plan["blocks"]["features"][0]
    r = c.patch(f"/v1/territory-blocks/{block['id']}",
                json={"territory_id": elsewhere["territories"]["features"][0]["id"]},
                headers=h(key))
    assert r.status_code == 404
    assert "not in this plan" in r.json()["error"]


def test_an_unknown_block_is_404(setup):
    r = setup["client"].patch("/v1/territory-blocks/999999", json={"territory_id": 1},
                              headers=h(setup["key"]))
    assert r.status_code == 404


def test_another_org_cannot_move_a_block(setup, plan):
    c = setup["client"]
    block = plan["blocks"]["features"][0]
    other = next(f["id"] for f in plan["territories"]["features"]
                 if f["id"] != block["properties"]["territory_id"])
    r = c.patch(f"/v1/territory-blocks/{block['id']}", json={"territory_id": other},
                headers=h(setup["other"]))
    assert r.status_code == 404


def test_a_read_only_key_cannot_move_a_block(setup, plan):
    """Scopes still apply: moving a block rewrites the plan."""
    block = plan["blocks"]["features"][0]
    target = next(f["id"] for f in plan["territories"]["features"]
                  if f["id"] != block["properties"]["territory_id"])
    r = setup["client"].patch(f"/v1/territory-blocks/{block['id']}",
                              json={"territory_id": target}, headers=h(setup["readonly"]))
    assert r.status_code == 403
