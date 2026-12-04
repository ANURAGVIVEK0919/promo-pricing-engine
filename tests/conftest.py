"""Shared fixtures.  Tests that need Postgres use a real server (pgserver, installed in
the project venv) - no mocks, because the guarantees under test ARE Postgres' guarantees.
Set TEST_DATABASE_URL to use another server (e.g. the docker-compose one)."""
from __future__ import annotations

import os

import pytest

from promo.service import PromoService
from promo.store import Store


@pytest.fixture(scope="session")
def database_url(tmp_path_factory):
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        yield url
        return
    import pgserver

    srv = pgserver.get_server(tmp_path_factory.mktemp("pgdata"), cleanup_mode="stop")
    yield srv.get_uri()
    srv.cleanup()


def reset(store: Store) -> None:
    with store.pool.connection() as c:
        c.execute("TRUNCATE rule_claims, orders, quotes, rule_set_pointer, rule_sets CASCADE")
    store.init_schema()


@pytest.fixture()
def store(database_url):
    s = Store(database_url, pool_max=40)
    s.open()
    s.init_schema()
    reset(s)
    yield s
    s.close()


@pytest.fixture()
def svc(store):
    return PromoService(store, hold_seconds=900)
