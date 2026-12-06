"""Sign-up, sign-in, sessions, roles and a company's accounts."""
import pytest
from fastapi.testclient import TestClient

from geo_engine import users


@pytest.fixture(scope="module")
def c(db_url):
    from geo_engine.api import app

    return TestClient(app)


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_password_hash_round_trip():
    stored = users.hash_password("correct horse")
    assert stored.startswith("scrypt$") and "correct horse" not in stored
    assert users.check_password("correct horse", stored)
    assert not users.check_password("wrong horse", stored)
    assert not users.check_password("x", "not-a-hash")


def test_signup_login_me_logout(c):
    r = c.post("/v1/auth/signup", json={"organisation": "Acme Sales", "name": "Nadia",
                                        "email": "nadia@acme.test", "password": "s3cret-pass"})
    assert r.status_code == 201, r.text
    token = r.json()["token"]
    assert token.startswith("gs_") and r.json()["user"]["role"] == "manager"
    me = c.get("/v1/me", headers=bearer(token)).json()
    assert me["organisation"]["name"] == "Acme Sales" and me["user"]["email"] == "nadia@acme.test"
    assert me["scopes"] == ["read", "write"]
    # the session works on any endpoint, like an API key
    assert c.get("/v1/aois", headers=bearer(token)).status_code == 200
    # same email again, same company name again
    assert c.post("/v1/auth/signup", json={"organisation": "Other", "name": "N", "email": "NADIA@acme.test",
                                           "password": "s3cret-pass"}).status_code == 422
    assert c.post("/v1/auth/signup", json={"organisation": "Acme Sales", "name": "N", "email": "n2@acme.test",
                                           "password": "s3cret-pass"}).status_code == 422
    assert c.post("/v1/auth/signup", json={"organisation": "Short", "name": "N", "email": "s@acme.test",
                                           "password": "short"}).status_code == 422
    # sign in, case-insensitive email; wrong password says nothing about which part was wrong
    bad = c.post("/v1/auth/login", json={"email": "nadia@acme.test", "password": "nope-nope"})
    assert bad.status_code == 422 and bad.json()["error"] == "wrong email or password"
    unknown = c.post("/v1/auth/login", json={"email": "ghost@acme.test", "password": "nope-nope"})
    assert unknown.json()["error"] == "wrong email or password"
    ok = c.post("/v1/auth/login", json={"email": "Nadia@Acme.test", "password": "s3cret-pass"})
    assert ok.status_code == 200
    t2 = ok.json()["token"]
    assert c.post("/v1/auth/logout", headers=bearer(t2)).status_code == 200
    assert c.get("/v1/me", headers=bearer(t2)).status_code == 401
    assert c.get("/v1/me", headers=bearer(token)).status_code == 200  # the other session lives on
    assert c.get("/v1/me", headers=bearer("gs_forged")).status_code == 401


def test_roles_and_accounts_of_a_company(c):
    boss = c.post("/v1/auth/signup", json={"organisation": "Beta Co", "name": "Boss",
                                           "email": "boss@beta.test", "password": "boss-pass-1"}).json()["token"]
    other = c.post("/v1/auth/signup", json={"organisation": "Gamma Co", "name": "G",
                                            "email": "g@gamma.test", "password": "gamma-pass"}).json()["token"]
    made = c.post("/v1/users", json={"email": "viewer@beta.test", "name": "Vera", "role": "viewer"},
                  headers=bearer(boss))
    assert made.status_code == 201, made.text
    temp = made.json()["temporary_password"]
    assert len(temp) >= 8
    assert c.post("/v1/users", json={"email": "x@beta.test", "name": "X", "role": "king"},
                  headers=bearer(boss)).status_code == 422
    vera = c.post("/v1/auth/login", json={"email": "viewer@beta.test", "password": temp}).json()["token"]
    # a viewer reads, never writes
    assert c.get("/v1/team", headers=bearer(vera)).status_code == 200
    assert c.post("/v1/team", json={"name": "Nope"}, headers=bearer(vera)).status_code == 403
    assert c.post("/v1/users", json={"email": "y@beta.test", "name": "Y"}, headers=bearer(vera)).status_code == 403
    # companies never see each other
    assert [u["email"] for u in c.get("/v1/users", headers=bearer(boss)).json()] == ["boss@beta.test", "viewer@beta.test"]
    assert [u["email"] for u in c.get("/v1/users", headers=bearer(other)).json()] == ["g@gamma.test"]
    vera_id = made.json()["user"]["id"]
    assert c.delete(f"/v1/users/{vera_id}", headers=bearer(other)).status_code == 404
    # a manager cannot remove themselves, nor the last manager
    me = c.get("/v1/me", headers=bearer(boss)).json()["user"]["id"]
    assert c.delete(f"/v1/users/{me}", headers=bearer(boss)).status_code == 422
    # password change
    assert c.put("/v1/me/password", json={"current": temp, "new": "veras-own-pass"},
                 headers=bearer(vera)).status_code == 200
    assert c.post("/v1/auth/login", json={"email": "viewer@beta.test", "password": "veras-own-pass"}).status_code == 200
    assert c.put("/v1/me/password", json={"current": "wrong-one", "new": "whatever-123"},
                 headers=bearer(vera)).status_code == 422
    # removing her ends her sessions
    assert c.delete(f"/v1/users/{vera_id}", headers=bearer(boss)).status_code == 200
    assert c.get("/v1/me", headers=bearer(vera)).status_code == 401


def test_too_many_wrong_passwords_lock_the_email(c, monkeypatch):
    monkeypatch.setattr(users, "_failures", {})
    c.post("/v1/auth/signup", json={"organisation": "Delta Co", "name": "D",
                                    "email": "d@delta.test", "password": "delta-pass"})
    for _ in range(users.MAX_FAILURES):
        assert c.post("/v1/auth/login", json={"email": "d@delta.test", "password": "bad-pass"}).status_code == 422
    locked = c.post("/v1/auth/login", json={"email": "d@delta.test", "password": "delta-pass"})
    assert locked.status_code == 429


def test_signup_can_be_closed(c, monkeypatch):
    monkeypatch.setenv("GEO_ALLOW_SIGNUP", "0")
    assert c.get("/v1/auth/config").json() == {"signup": False}
    r = c.post("/v1/auth/signup", json={"organisation": "Closed", "name": "C",
                                        "email": "c@closed.test", "password": "closed-pass"})
    assert r.status_code == 403
