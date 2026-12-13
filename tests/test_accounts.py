"""The customer's own account list: uploaded as a CSV, then used to balance the territories."""
import pytest
from fastapi.testclient import TestClient

from geo_engine import auth

# 55.670..55.680 lon, 25.280..25.288 lat, cut into 2 columns x 3 rows by three roads.
AOI = {"type": "Polygon", "coordinates": [[[55.670, 25.280], [55.680, 25.280], [55.680, 25.288],
                                            [55.670, 25.288], [55.670, 25.280]]]}
ROADS = [
    ("a-vertical", "primary", "LINESTRING(55.675 25.278, 55.675 25.290)"),
    ("a-south", "primary", "LINESTRING(55.668 25.2827, 55.682 25.2827)"),
    ("a-north", "primary", "LINESTRING(55.668 25.2853, 55.682 25.2853)"),
]
# One account per block, so six accounts split evenly into two territories of three.
POINTS = [(55.672, 25.281), (55.678, 25.281), (55.672, 25.284),
          (55.678, 25.284), (55.672, 25.287), (55.678, 25.287)]
CSV = "name,lat,lon,revenue\n" + "\n".join(
    f"Client {i},{lat},{lon},{1000 * (i + 1)}" for i, (lon, lat) in enumerate(POINTS))
CSV_HEADERS = {"Content-Type": "text/csv"}


@pytest.fixture(scope="module")
def setup(db_url):
    from geo_engine.db import connect

    with connect(db_url) as conn:
        org = auth.create_organisation(conn, "org-accounts")
        other = auth.create_organisation(conn, "org-accounts-other")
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


def upload(setup, text, key=None):
    return setup["client"].post("/v1/accounts", content=text,
                                headers={**h(key or setup["key"]), **CSV_HEADERS})


@pytest.fixture
def accounts(setup):
    """The six accounts, reloaded for each test: an upload replaces the whole list."""
    r = upload(setup, CSV)
    assert r.status_code == 201, r.text
    return r.json()


def _aoi(setup, key=None):
    c = setup["client"]
    r = c.post("/v1/aois", json={"name": "Account AOI", "geometry": AOI},
               headers=h(key or setup["key"]))
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_a_plain_csv_is_read(accounts):
    assert accounts["loaded"] == 6
    assert accounts["skipped"] == 0
    assert accounts["with_value"] == 6
    assert accounts["columns"] == {"latitude": "lat", "longitude": "lon",
                                   "name": "name", "value": "revenue"}


def test_a_french_export_is_read(setup):
    """Semicolons, a comma for the decimal point, spaces for the thousands, and a currency sign."""
    text = ("Raison sociale;Latitude;Longitude;CA\n"
            "Société A;25,281;55,672;1 234,56 €\n"
            "Société B;25.284;55.672;2 000\n")
    r = upload(setup, text)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["loaded"] == 2
    assert body["with_value"] == 2
    assert body["columns"]["name"] == "raison_sociale"
    assert body["columns"]["value"] == "ca"
    assert setup["client"].get("/v1/accounts", headers=h(setup["key"])).json()["total_value"] \
        == pytest.approx(3234.56)


def test_a_csv_without_coordinates_is_refused(setup):
    r = upload(setup, "company,city,revenue\nAcme,Dubai,1000\n")
    assert r.status_code == 422
    error = r.json()["error"]
    assert "latitude" in error
    assert "company, city, revenue" in error     # the header is quoted back


def test_unusable_rows_are_skipped_and_reported(setup):
    text = ("name,lat,lon\nGood,25.281,55.672\nNoNumber,north,55.672\n"
            "OffEarth,125.0,55.672\n\n")
    r = upload(setup, text)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["loaded"] == 1
    assert body["skipped"] == 2
    assert "line 3" in body["problems"][0]
    assert "not a place on Earth" in body["problems"][1]


def test_a_file_with_only_a_header_is_refused(setup):
    r = upload(setup, "name,lat,lon\n")
    assert r.status_code == 422
    assert "only a header" in r.json()["error"]


def test_an_empty_file_is_refused(setup):
    r = upload(setup, "")
    assert r.status_code == 422
    assert "empty" in r.json()["error"]


def test_a_second_upload_replaces_the_first(setup, accounts):
    r = upload(setup, "name,lat,lon\nOnly one,25.281,55.672\n")
    assert r.status_code == 201, r.text
    assert r.json()["loaded"] == 1
    assert r.json()["replaced"] == 6
    assert setup["client"].get("/v1/accounts", headers=h(setup["key"])).json()["count"] == 1


def test_the_summary_counts_what_was_loaded(setup, accounts):
    body = setup["client"].get("/v1/accounts", headers=h(setup["key"])).json()
    assert body["count"] == 6
    assert body["with_value"] == 6
    assert body["total_value"] == pytest.approx(21000)
    assert body["extent"]["type"] == "Polygon"


def test_another_org_sees_none_of_them(setup, accounts):
    body = setup["client"].get("/v1/accounts", headers=h(setup["other"])).json()
    assert body["count"] == 0
    assert body["extent"] is None


def test_a_read_only_key_cannot_upload(setup):
    assert upload(setup, CSV, key=setup["readonly"]).status_code == 403


@pytest.mark.parametrize(("weight", "expected"), [("accounts", 1), ("account_value", 100)])
def test_shared_boundary_account_counted_once_after_split_merge_and_reopen(setup, weight, expected):
    c, headers = setup["client"], h(setup["key"])
    csv = "name,lat,lon,revenue\nOn the road,25.284,55.675,100\nOutside,25.290,55.675,500"
    assert upload(setup, csv).status_code == 201
    created = c.post(f"/v1/aois/{_aoi(setup)}/road-territories",
                     json={"k": 1, "level": "main", "weight": weight}, headers=headers)
    assert created.status_code == 201, created.text
    plan = created.json()
    path = f"/v1/territory-plans/{plan['id']}"

    def weights(features):
        return [f["properties"]["weight_value"] for f in features]

    def assert_plan_weights(payload):
        zones = payload["territories"]["features"]
        blocks = payload["blocks"]["features"]
        assert sum(weights(zones)) == expected
        assert sum(weights(blocks)) == expected
        assert weights(blocks).count(expected) == 1
        for zone in zones:
            owned = [b for b in blocks if b["properties"]["territory_id"] == zone["id"]]
            assert zone["properties"]["weight_value"] == sum(weights(owned))

    assert_plan_weights(plan)
    # The account is also exactly on the new cut, so it touches four blocks after cutting.
    line = {"type": "LineString", "coordinates": [[55.66, 25.284], [55.69, 25.284]]}
    original = plan["territories"]["features"][0]["id"]
    split = c.post(f"{path}/split", json={"members": [original], "line": line}, headers=headers)
    assert split.status_code == 201, split.text
    pieces = split.json()["pieces"]["features"]
    assert sorted(weights(pieces)) == [0, expected]
    piece_ids = [p["id"] for p in pieces]
    saved = c.put(path, json={"name": "Split plan", "zones": [
        {"members": [p["id"]], "name": p["properties"]["name"]} for p in pieces
    ]}, headers=headers)
    assert saved.status_code == 200, saved.text
    assert_plan_weights(saved.json())
    assert weights(saved.json()["territories"]["features"]) == weights(pieces)

    merged = c.put(path, json={"name": "Merged plan", "zones": [
        {"members": piece_ids, "name": "Merged zone"}
    ]}, headers=headers)
    assert merged.status_code == 200, merged.text
    assert_plan_weights(merged.json())
    reopened = c.get(path, headers=headers)
    assert reopened.status_code == 200, reopened.text
    assert_plan_weights(reopened.json())


def test_territories_balance_on_the_number_of_accounts(setup, accounts):
    c, key = setup["client"], setup["key"]
    r = c.post(f"/v1/aois/{_aoi(setup)}/road-territories",
               json={"k": 2, "level": "main", "weight": "accounts"}, headers=h(key))
    assert r.status_code == 201, r.text
    plan = r.json()
    assert plan["weight"] == "accounts"
    weights = [f["properties"]["weight_value"] for f in plan["territories"]["features"]]
    assert sum(weights) == 6                     # every account counted once, none invented
    assert weights == [3.0, 3.0]                 # one account per block, so a perfect split
    assert plan["balance_max_deviation"] == pytest.approx(0.0)


def test_territories_balance_on_what_the_accounts_are_worth(setup, accounts):
    c, key = setup["client"], setup["key"]
    r = c.post(f"/v1/aois/{_aoi(setup)}/road-territories",
               json={"k": 2, "level": "main", "weight": "account_value"}, headers=h(key))
    assert r.status_code == 201, r.text
    weights = [f["properties"]["weight_value"] for f in r.json()["territories"]["features"]]
    assert sum(weights) == pytest.approx(21000)  # 1000 + 2000 + ... + 6000
    assert min(weights) > 0


def test_an_area_without_accounts_is_refused(setup):
    """The other org has an AOI over the same roads, but no accounts of its own."""
    c, key = setup["client"], setup["other"]
    r = c.post(f"/v1/aois/{_aoi(setup, key)}/road-territories",
               json={"k": 2, "level": "main", "weight": "accounts"}, headers=h(key))
    assert r.status_code == 422
    assert "no accounts" in r.json()["error"]


def test_an_unknown_weight_is_refused(setup):
    r = setup["client"].post(f"/v1/aois/{_aoi(setup)}/road-territories",
                             json={"k": 2, "weight": "vibes"}, headers=h(setup["key"]))
    assert r.status_code == 422
