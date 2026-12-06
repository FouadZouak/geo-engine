"""Who runs a zone, said by name: there is one owner, and they are always a team member."""
import csv
import io

import pytest
from fastapi.testclient import TestClient

from geo_engine import auth

AOI = {"type": "Polygon", "coordinates": [[[55.770, 25.280], [55.780, 25.280], [55.780, 25.288],
                                            [55.770, 25.288], [55.770, 25.280]]]}
ROADS = [
    ("o-vertical", "primary", "LINESTRING(55.775 25.278, 55.775 25.290)"),
    ("o-horizontal", "primary", "LINESTRING(55.768 25.284, 55.782 25.284)"),
]


@pytest.fixture(scope="module")
def setup(db_url):
    from geo_engine.db import connect

    with connect(db_url) as conn:
        org = auth.create_organisation(conn, "org-owner")
        other = auth.create_organisation(conn, "org-owner-other")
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


def _plan(setup, key=None):
    c, key = setup["client"], key or setup["key"]
    aoi = c.post("/v1/aois", json={"name": "Owner AOI", "geometry": AOI}, headers=h(key))
    assert aoi.status_code == 201, aoi.text
    r = c.post(f"/v1/aois/{aoi.json()['id']}/sectors", json={"level": "main"}, headers=h(key))
    assert r.status_code == 201, r.text
    return r.json()


@pytest.fixture
def plan(setup):
    return _plan(setup)


def zone(plan, idx=0):
    return plan["territories"]["features"][idx]


def props(body, idx=0):
    return body["territories"]["features"][idx]["properties"]


def test_a_name_typed_on_a_zone_joins_the_team(setup, plan):
    c, key = setup["client"], setup["key"]
    r = c.patch(f"/v1/territories/{zone(plan)['id']}", json={"assignee": "Yasmine Haddad"},
                headers=h(key))
    assert r.status_code == 200, r.text
    p = props(r.json())
    assert p["assignee"] == "Yasmine Haddad"
    assert p["assignee_id"] is not None          # the zone is linked, not left as free text
    assert p["assignee_color"].startswith("#")   # so the map can colour it by salesperson

    team = c.get("/v1/team", headers=h(key)).json()
    assert [m["name"] for m in team if m["name"] == "Yasmine Haddad"]
    assert next(m["id"] for m in team if m["name"] == "Yasmine Haddad") == p["assignee_id"]


def test_the_same_person_is_never_added_twice(setup, plan):
    c, key = setup["client"], setup["key"]
    first, second = zone(plan, 0), zone(plan, 1)
    a = c.patch(f"/v1/territories/{first['id']}", json={"assignee": "Karim Bensalah"},
                headers=h(key))
    assert a.status_code == 200, a.text
    before = len(c.get("/v1/team", headers=h(key)).json())

    # The same person, typed carelessly: lower case and a stray space.
    b = c.patch(f"/v1/territories/{second['id']}", json={"assignee": " karim bensalah "},
                headers=h(key))
    assert b.status_code == 200, b.text
    assert len(c.get("/v1/team", headers=h(key)).json()) == before
    one, two = props(b.json(), 0), props(b.json(), 1)
    assert one["assignee_id"] == two["assignee_id"]
    assert two["assignee"] == "Karim Bensalah"   # stored as the team spells it, not as typed


def test_typing_the_name_of_the_assigned_person_keeps_the_link(setup, plan):
    """The defect this fixes: free text used to detach a zone from its salesperson in silence."""
    c, key = setup["client"], setup["key"]
    member = c.post("/v1/team", json={"name": "Sarah Nour"}, headers=h(key))
    assert member.status_code == 201, member.text
    member_id = member.json()["id"]
    target = zone(plan)["id"]
    assert c.put(f"/v1/territories/{target}/assignee", json={"assignee_id": member_id},
                 headers=h(key)).status_code == 200

    r = c.patch(f"/v1/territories/{target}", json={"assignee": "Sarah Nour"}, headers=h(key))
    assert r.status_code == 200, r.text
    assert props(r.json())["assignee_id"] == member_id
    assert props(r.json())["assignee_color"] == member.json()["color"]


def test_an_empty_assignee_takes_the_zone_back(setup, plan):
    c, key = setup["client"], setup["key"]
    target = zone(plan)["id"]
    c.patch(f"/v1/territories/{target}", json={"assignee": "Nadia Cherif"}, headers=h(key))
    r = c.patch(f"/v1/territories/{target}", json={"assignee": "   "}, headers=h(key))
    assert r.status_code == 200, r.text
    p = props(r.json())
    assert p["assignee"] is None
    assert p["assignee_id"] is None
    assert p["assignee_color"] is None


def test_the_export_names_the_salesperson(setup, plan):
    c, key = setup["client"], setup["key"]
    c.patch(f"/v1/territories/{zone(plan)['id']}", json={"assignee": "Omar Fahmy"}, headers=h(key))
    r = c.get(f"/v1/territory-plans/{plan['id']}/export?format=csv", headers=h(key))
    assert r.status_code == 200, r.text
    rows = list(csv.DictReader(io.StringIO(r.text)))
    assert rows[0]["assignee"] == "Omar Fahmy"


def test_a_name_is_resolved_inside_the_caller_s_own_team(setup):
    """Two organisations may employ a Sarah; neither borrows the other's."""
    c = setup["client"]
    mine, theirs = _plan(setup), _plan(setup, key=setup["other"])
    a = c.patch(f"/v1/territories/{zone(mine)['id']}", json={"assignee": "Sarah Nour"},
                headers=h(setup["key"]))
    b = c.patch(f"/v1/territories/{zone(theirs)['id']}", json={"assignee": "Sarah Nour"},
                headers=h(setup["other"]))
    assert a.status_code == 200 and b.status_code == 200, (a.text, b.text)
    assert props(a.json())["assignee_id"] != props(b.json())["assignee_id"]
    assert [m["name"] for m in c.get("/v1/team", headers=h(setup["other"])).json()] == ["Sarah Nour"]


def test_taking_someone_off_the_team_leaves_their_zones_unassigned(setup, plan):
    c, key = setup["client"], setup["key"]
    target = zone(plan)["id"]
    r = c.patch(f"/v1/territories/{target}", json={"assignee": "Leila Mansour"}, headers=h(key))
    member_id = props(r.json())["assignee_id"]

    gone = c.delete(f"/v1/team/{member_id}", headers=h(key))
    assert gone.status_code == 200, gone.text
    assert gone.json()["zones_unassigned"] >= 1
    after = c.get(f"/v1/territory-plans/{plan['id']}", headers=h(key)).json()
    me = next(f for f in after["territories"]["features"] if f["id"] == target)
    assert me["properties"]["assignee_id"] is None
    assert me["properties"]["assignee"] is None    # no name left behind pointing at nobody
