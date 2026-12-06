"""Named outlines: the engine supplies the contour of a neighbourhood, the user does not draw it.

The download itself is replaced here: tests never reach the network (conftest sets no credentials
and the Overture bucket is remote). What is tested is everything around it -- the coverage cache,
the GeoJSON shape, the size guard, and turning an outline into an AOI.
"""
import pytest
from fastapi.testclient import TestClient

from geo_engine import auth

VIEW = "55.370,25.280,55.380,25.288"

# A small neighbourhood inside the view, and one far past MAX_AOI_KM2 that also covers it.
FAKE_DIVISIONS = [
    ("ovt-deira", "Deira", "neighborhood", "AE", "AE-DU",
     "POLYGON((55.372 25.281,55.378 25.281,55.378 25.287,55.372 25.287,55.372 25.281))"),
    ("ovt-greater", "Greater Dubai", "neighborhood", "AE", "AE-DU",
     "POLYGON((55.0 25.0,55.6 25.0,55.6 25.6,55.0 25.6,55.0 25.0))"),
]


@pytest.fixture(scope="module")
def setup(db_url):
    from geo_engine.db import connect

    with connect(db_url) as conn:
        org = auth.create_organisation(conn, "org-divisions")
        keys = {"key": auth.create_api_key(conn, org)}
    from geo_engine.api import app

    return {"client": TestClient(app), **keys}


@pytest.fixture()
def fake_download(monkeypatch, db_url):
    """Stand in for the Overture download, and count how often it is reached."""
    calls = []

    def fake(conn, bbox, subtypes=None):
        calls.append(tuple(bbox))
        conn.cursor().executemany(
            """INSERT INTO division (source_id, source_feature_id, licence_domain, name, subtype,
                                     country, region, geom, area_km2)
               SELECT 'overture-divisions', %s, 'odbl', %s, %s, %s, %s, g,
                      ST_Area(g::geography) / 1e6
               FROM (SELECT ST_Multi(ST_GeomFromText(%s, 4326)) AS g) s
               ON CONFLICT (source_id, source_feature_id) DO NOTHING""",
            FAKE_DIVISIONS,
        )
        conn.commit()
        return {"overture-divisions": len(FAKE_DIVISIONS)}

    from geo_engine.ingest import overture

    monkeypatch.setattr(overture, "ingest_divisions", fake)
    return calls


def h(key):
    return {"X-API-Key": key}


def test_search_downloads_once_then_serves_from_the_database(setup, fake_download):
    c, key = setup["client"], setup["key"]
    r = c.get(f"/v1/divisions?bbox={VIEW}&subtype=neighborhood", headers=h(key))
    assert r.status_code == 200, r.text
    fc = r.json()
    assert fc["type"] == "FeatureCollection"
    assert "OpenStreetMap" in fc["attribution"] and "ODbL" in fc["attribution"]
    names = [f["properties"]["name"] for f in fc["features"]]
    assert names == ["Deira", "Greater Dubai"]  # smallest first: the most precise choice on top
    assert fc["features"][0]["geometry"]["type"] in ("Polygon", "MultiPolygon")
    assert len(fake_download) == 1

    # The same view again is served from the coverage cache, with no second download.
    r2 = c.get(f"/v1/divisions?bbox={VIEW}&subtype=neighborhood", headers=h(key))
    assert r2.status_code == 200
    assert len(fake_download) == 1


def test_an_outline_too_big_for_an_aoi_is_flagged_and_refused(setup, fake_download):
    c, key = setup["client"], setup["key"]
    fc = c.get(f"/v1/divisions?bbox={VIEW}&subtype=neighborhood", headers=h(key)).json()
    by_name = {f["properties"]["name"]: f["properties"] for f in fc["features"]}
    assert by_name["Deira"]["too_large"] is False
    assert by_name["Greater Dubai"]["too_large"] is True

    r = c.post("/v1/aois/from-division",
               json={"division_id": by_name["Greater Dubai"]["division_id"]}, headers=h(key))
    assert r.status_code == 422, r.text
    assert "km" in r.json()["error"]


def test_a_named_outline_becomes_an_aoi(setup, fake_download):
    c, key = setup["client"], setup["key"]
    fc = c.get(f"/v1/divisions?bbox={VIEW}&subtype=neighborhood", headers=h(key)).json()
    deira = next(f["properties"] for f in fc["features"] if f["properties"]["name"] == "Deira")

    r = c.post("/v1/aois/from-division", json={"division_id": deira["division_id"]}, headers=h(key))
    assert r.status_code == 201, r.text
    aoi = r.json()
    assert aoi["name"] == "Deira"  # the outline's own name, with nothing to type
    assert 0.3 < aoi["area_km2"] < 0.5
    assert "ingest_job" not in aoi  # saving an area downloads nothing until asked

    # And a name of our own is kept instead.
    r2 = c.post("/v1/aois/from-division",
                json={"division_id": deira["division_id"], "name": "My patch"}, headers=h(key))
    assert r2.status_code == 201
    assert r2.json()["name"] == "My patch"


def test_unknown_division_is_a_404(setup, fake_download):
    c, key = setup["client"], setup["key"]
    r = c.post("/v1/aois/from-division", json={"division_id": 10_000_000}, headers=h(key))
    assert r.status_code == 404


@pytest.mark.parametrize("bbox, why", [
    ("55.370,25.280,55.380", "four numbers"),
    ("a,b,c,d", "four numbers"),
    ("55.380,25.280,55.370,25.288", "west < east"),
    ("50,20,56,26", "degrees"),          # 6 degrees wide: past MAX_DIVISION_VIEW_DEGREES
    ("-200,25.280,55.380,25.288", "outside the world"),
])
def test_a_bad_view_is_refused_before_any_download(setup, fake_download, bbox, why):
    c, key = setup["client"], setup["key"]
    r = c.get(f"/v1/divisions?bbox={bbox}", headers=h(key))
    assert r.status_code == 422, r.text
    assert why in r.json()["error"], r.text
    assert fake_download == []
