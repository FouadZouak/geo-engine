"""Tests run against a throw-away database `geo_test` on the server in DATABASE_URL (default: local socket :5433)."""
from __future__ import annotations

import os

import psycopg
import pytest

ADMIN_URL = os.environ.get("TEST_ADMIN_URL", "postgresql://postgres@/postgres?host=/tmp&port=5433")
TEST_URL = os.environ.get("TEST_DATABASE_URL", "postgresql://postgres@/geo_test?host=/tmp&port=5433")


@pytest.fixture(scope="session")
def db_url():
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute("DROP DATABASE IF EXISTS geo_test WITH (FORCE)")
        admin.execute("CREATE DATABASE geo_test")
    os.environ["DATABASE_URL"] = TEST_URL
    os.environ["GEO_ENGINE_AUTO_INGEST"] = "0"  # never download in tests
    from geo_engine.db import connect, migrate
    from geo_engine.sources import register_sources

    with connect(TEST_URL) as conn:
        migrate(conn)
        register_sources(conn)
    yield TEST_URL
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute("DROP DATABASE IF EXISTS geo_test WITH (FORCE)")


@pytest.fixture()
def conn(db_url):
    from geo_engine.db import connect

    with connect(db_url) as c:
        yield c
