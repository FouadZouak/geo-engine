"""Sectors cut along the road network: the AOI is split by real roads, not by straight cuts."""
import pytest
from fastapi.testclient import TestClient

from geo_engine import auth

# Same square as test_api.py: 55.370..55.380 lon, 25.280..25.288 lat (about 0.9 km2).
AOI = {"type": "Polygon", "coordinates": [[[55.370, 25.280], [55.380, 25.280], [55.380, 25.288],
                                            [55.370, 25.288], [55.370, 25.280]]]}

# A cross of primary roads, both reaching past the AOI so they cut it clean through.
ROADS = [
    ("r-vertical", "primary", "LINESTRING(55.375 25.278, 55.375 25.290)"),
    ("r-horizontal", "primary", "LINESTRING(55.368 25.284, 55.382 25.284)"),
    # A residential road in the north-west quadrant only: invisible at the 'main' level.
    ("r-small", "residential", "LINESTRING(55.370 25.286, 55.375 25.286)"),
]


@pytest.fixture(scope="module")
def setup(db_url):
    from geo_engine.db import connect

    with connect(db_url) as conn:
        org = auth.create_organisation(conn, "org-sectors")
        other = auth.create_organisation(conn, "org-sectors-other")
        conn.cursor().executemany(
            """INSERT INTO road (source_id, source_feature_id, licence_domain, class, geom)
               VALUES ('overture-roads', %s, 'odbl', %s, ST_Multi(ST_GeomFromText(%s, 4326)))""",
            ROADS,
        )
        keys = {"key": auth.create_api_key(conn, org), "other": auth.create_api_key(conn, other)}
    from geo_engine.api import app

    return {"client": TestClient(app), **keys}


def h(key):
    return {"X-API-Key": key}


def _aoi(c, key, name="Sector AOI"):
    r = c.post("/v1/aois", json={"name": name, "geometry": AOI}, headers=h(key))
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_cross_of_roads_cuts_the_aoi_in_four(setup):
    c, key = setup["client"], setup["key"]
    aoi_id = _aoi(c, key)
    r = c.post(f"/v1/aois/{aoi_id}/sectors", json={"level": "main"}, headers=h(key))
    assert r.status_code == 201, r.text
    plan = r.json()
    assert plan["k"] == 4
    assert plan["weight"] == "roads"
    assert plan["params"]["level"] == "main"
    feats = plan["territories"]["features"]
    assert len(feats) == 4
    # The four quadrants together cover the AOI, give or take rounding on the cut lines.
    total = sum(f["properties"]["weight_value"] for f in feats)
    assert 0.85 < total < 0.95, total
    for f in feats:
        assert f["geometry"]["type"] in ("Polygon", "MultiPolygon")
        assert f["properties"]["weight_value"] > 0.01


def test_a_wider_level_ignores_the_smaller_roads(setup):
    """'motorway' sees neither the primary cross nor the residential street: one sector."""
    c, key = setup["client"], setup["key"]
    aoi_id = _aoi(c, key, "Motorway level")
    r = c.post(f"/v1/aois/{aoi_id}/sectors", json={"level": "motorway"}, headers=h(key))
    assert r.status_code == 201, r.text
    assert r.json()["k"] == 1


def test_a_narrower_level_adds_the_residential_cut(setup):
    """The residential road splits one quadrant in two: five sectors instead of four."""
    c, key = setup["client"], setup["key"]
    aoi_id = _aoi(c, key, "Street level")
    r = c.post(f"/v1/aois/{aoi_id}/sectors", json={"level": "street"}, headers=h(key))
    assert r.status_code == 201, r.text
    assert r.json()["k"] == 5


def test_min_km2_drops_the_slivers(setup):
    c, key = setup["client"], setup["key"]
    aoi_id = _aoi(c, key, "Min area")
    r = c.post(f"/v1/aois/{aoi_id}/sectors", json={"level": "street", "min_km2": 0.2},
               headers=h(key))
    assert r.status_code == 201, r.text
    # Only the three untouched quadrants clear 0.2 km2; the two halves of the fourth do not.
    assert r.json()["k"] == 3


def test_bad_level_and_other_tenant_are_refused(setup):
    c, key = setup["client"], setup["key"]
    aoi_id = _aoi(c, key, "Refusals")
    assert c.post(f"/v1/aois/{aoi_id}/sectors", json={"level": "nope"}, headers=h(key)).status_code == 422
    assert c.post(f"/v1/aois/{aoi_id}/sectors", json={"level": "main"},
                  headers=h(setup["other"])).status_code == 404


# ---------------------------------------------- the road blocks grouped into k territories

def test_blocks_are_grouped_into_the_number_of_territories_asked_for(setup):
    """Two salespeople, four blocks: two territories of two, each bordered by real roads."""
    c, key = setup["client"], setup["key"]
    aoi_id = _aoi(c, key, "Team of two")
    r = c.post(f"/v1/aois/{aoi_id}/road-territories", json={"k": 2, "level": "main"}, headers=h(key))
    assert r.status_code == 201, r.text
    plan = r.json()
    assert plan["k"] == 2
    assert plan["params"]["method"] == "road blocks grouped"
    assert plan["params"]["blocks"] == 4  # the cross of roads cut the area into four
    feats = plan["territories"]["features"]
    assert len(feats) == 2
    assert plan["balance_max_deviation"] == pytest.approx(0.0, abs=1e-6)  # two blocks each
    total = sum(f["properties"]["weight_value"] for f in feats)
    assert 0.85 < total < 0.95, total  # the whole AOI, nothing lost between territories
    for f in feats:
        assert f["geometry"]["type"] in ("Polygon", "MultiPolygon")


def test_one_territory_per_block_is_allowed(setup):
    c, key = setup["client"], setup["key"]
    aoi_id = _aoi(c, key, "Team of four")
    r = c.post(f"/v1/aois/{aoi_id}/road-territories", json={"k": 4}, headers=h(key))
    assert r.status_code == 201, r.text
    assert r.json()["k"] == 4


def test_more_territories_than_blocks_is_refused_with_the_number_available(setup):
    c, key = setup["client"], setup["key"]
    aoi_id = _aoi(c, key, "Team too big")
    r = c.post(f"/v1/aois/{aoi_id}/road-territories", json={"k": 5}, headers=h(key))
    assert r.status_code == 422, r.text
    assert "at most 4" in r.json()["error"]


def test_a_narrower_level_gives_more_blocks_to_share_out(setup):
    """The same area and the same team, cut finer: five blocks instead of four to balance with."""
    c, key = setup["client"], setup["key"]
    aoi_id = _aoi(c, key, "Finer cut")
    r = c.post(f"/v1/aois/{aoi_id}/road-territories", json={"k": 2, "level": "street"}, headers=h(key))
    assert r.status_code == 201, r.text
    assert r.json()["params"]["blocks"] == 5
    assert r.json()["k"] == 2


def test_balancing_on_buildings_works_with_none_loaded(setup):
    """No building layer here, so every block weighs nothing: fall back to sharing their number."""
    c, key = setup["client"], setup["key"]
    aoi_id = _aoi(c, key, "No buildings")
    r = c.post(f"/v1/aois/{aoi_id}/road-territories", json={"k": 2, "weight": "buildings"},
               headers=h(key))
    assert r.status_code == 201, r.text
    assert r.json()["weight"] == "buildings"
    assert r.json()["balance_max_deviation"] == pytest.approx(0.0, abs=1e-6)


def test_bad_weight_and_other_tenant_are_refused(setup):
    c, key = setup["client"], setup["key"]
    aoi_id = _aoi(c, key, "Team refusals")
    assert c.post(f"/v1/aois/{aoi_id}/road-territories", json={"k": 2, "weight": "vibes"},
                  headers=h(key)).status_code == 422
    assert c.post(f"/v1/aois/{aoi_id}/road-territories", json={"k": 2},
                  headers=h(setup["other"])).status_code == 404
