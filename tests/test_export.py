"""Naming a territory, giving it an owner, and getting the plan out as a file."""
import csv
import io
import xml.etree.ElementTree as ET

import pytest
from fastapi.testclient import TestClient

from geo_engine import auth

AOI = {"type": "Polygon", "coordinates": [[[55.470, 25.280], [55.480, 25.280], [55.480, 25.288],
                                            [55.470, 25.288], [55.470, 25.280]]]}
ROADS = [
    ("x-vertical", "primary", "LINESTRING(55.475 25.278, 55.475 25.290)"),
    ("x-horizontal", "primary", "LINESTRING(55.468 25.284, 55.482 25.284)"),
]
KML_NS = {"k": "http://www.opengis.net/kml/2.2"}


@pytest.fixture(scope="module")
def setup(db_url):
    from geo_engine.db import connect

    with connect(db_url) as conn:
        org = auth.create_organisation(conn, "org-export")
        other = auth.create_organisation(conn, "org-export-other")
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


@pytest.fixture
def plan(setup):
    """A fresh 4-sector plan, so each test can rename without disturbing the others."""
    c, key = setup["client"], setup["key"]
    aoi = c.post("/v1/aois", json={"name": "Export AOI", "geometry": AOI}, headers=h(key))
    assert aoi.status_code == 201, aoi.text
    r = c.post(f"/v1/aois/{aoi.json()['id']}/sectors", json={"level": "main"}, headers=h(key))
    assert r.status_code == 201, r.text
    return r.json()


def test_a_new_territory_has_no_owner(plan):
    assert all(f["properties"]["assignee"] is None for f in plan["territories"]["features"])


def test_name_and_owner_are_saved(setup, plan):
    c, key = setup["client"], setup["key"]
    first = plan["territories"]["features"][0]["id"]
    r = c.patch(f"/v1/territories/{first}", json={"name": "North Dubai", "assignee": "Sarah"},
                headers=h(key))
    assert r.status_code == 200, r.text
    props = r.json()["territories"]["features"][0]["properties"]
    assert props["name"] == "North Dubai"
    assert props["assignee"] == "Sarah"


def test_an_empty_owner_clears_it(setup, plan):
    c, key = setup["client"], setup["key"]
    tid = plan["territories"]["features"][0]["id"]
    c.patch(f"/v1/territories/{tid}", json={"assignee": "Sarah"}, headers=h(key))
    r = c.patch(f"/v1/territories/{tid}", json={"assignee": "  "}, headers=h(key))
    assert r.status_code == 200, r.text
    assert r.json()["territories"]["features"][0]["properties"]["assignee"] is None


def test_the_name_cannot_be_blanked(setup, plan):
    c, key = setup["client"], setup["key"]
    tid = plan["territories"]["features"][0]["id"]
    r = c.patch(f"/v1/territories/{tid}", json={"name": "   "}, headers=h(key))
    assert r.status_code == 422
    assert "empty" in r.json()["error"]


def test_a_patch_that_changes_nothing_is_refused(setup, plan):
    c, key = setup["client"], setup["key"]
    tid = plan["territories"]["features"][0]["id"]
    r = c.patch(f"/v1/territories/{tid}", json={}, headers=h(key))
    assert r.status_code == 422


def test_another_org_cannot_rename(setup, plan):
    c = setup["client"]
    tid = plan["territories"]["features"][0]["id"]
    r = c.patch(f"/v1/territories/{tid}", json={"name": "Mine now"}, headers=h(setup["other"]))
    assert r.status_code == 404


def test_an_unknown_territory_is_404(setup):
    r = setup["client"].patch("/v1/territories/999999", json={"name": "x"}, headers=h(setup["key"]))
    assert r.status_code == 404


def test_geojson_export_carries_the_attribution(setup, plan):
    c, key = setup["client"], setup["key"]
    r = c.get(f"/v1/territory-plans/{plan['id']}/export?format=geojson", headers=h(key))
    assert r.status_code == 200, r.text
    assert "geojson" in r.headers["content-disposition"]
    body = r.json()
    assert body["type"] == "FeatureCollection"
    assert len(body["features"]) == 4
    assert "ODbL" in body["attribution"]


def test_kml_export_is_valid_xml_with_one_placemark_per_territory(setup, plan):
    c, key = setup["client"], setup["key"]
    tid = plan["territories"]["features"][0]["id"]
    c.patch(f"/v1/territories/{tid}", json={"name": "West & North", "assignee": "Sarah"},
            headers=h(key))
    r = c.get(f"/v1/territory-plans/{plan['id']}/export?format=kml", headers=h(key))
    assert r.status_code == 200, r.text
    doc = ET.fromstring(r.text)
    marks = doc.findall(".//k:Placemark", KML_NS)
    assert len(marks) == 4
    names = [m.find("k:name", KML_NS).text for m in marks]
    assert "West & North" in names                      # the ampersand survived escaping
    assert marks[0].find("k:description", KML_NS).text.startswith("Sarah - ")
    assert doc.find(".//k:Polygon//k:coordinates", KML_NS).text.count(",0") >= 4
    assert "ODbL" in doc.find(".//k:Document/k:description", KML_NS).text


def test_csv_export_has_one_row_per_territory(setup, plan):
    c, key = setup["client"], setup["key"]
    tid = plan["territories"]["features"][0]["id"]
    c.patch(f"/v1/territories/{tid}", json={"assignee": "Sarah"}, headers=h(key))
    r = c.get(f"/v1/territory-plans/{plan['id']}/export?format=csv", headers=h(key))
    assert r.status_code == 200, r.text
    rows = list(csv.DictReader(io.StringIO(r.text)))
    assert len(rows) == 4
    assert rows[0]["assignee"] == "Sarah"
    assert float(rows[0]["area_km2"]) > 0
    assert "ODbL" in rows[0]["sources"]


def test_an_unknown_format_is_refused(setup, plan):
    r = setup["client"].get(f"/v1/territory-plans/{plan['id']}/export?format=shapefile",
                            headers=h(setup["key"]))
    assert r.status_code == 422


def test_another_org_cannot_export(setup, plan):
    r = setup["client"].get(f"/v1/territory-plans/{plan['id']}/export", headers=h(setup["other"]))
    assert r.status_code == 404
