"""Integration tests against a real Postgres — full-text search and aggregation
are the whole point, so they can't be mocked."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.config import cfg
from app.db import Store
from app.model import LogLine


@pytest.fixture(scope="module")
def store():
    s = Store(cfg.database_url)
    s.migrate()
    yield s
    s.close()


def _cleanup(store, service):
    with store.pool.connection() as c:
        c.execute("DELETE FROM logs WHERE service = %s", (service,))


def test_insert_search_and_fulltext(store):
    svc = "test-" + uuid.uuid4().hex[:8]
    now = datetime.now(timezone.utc)
    store.insert_batch([
        LogLine(time=now, service=svc, level="info", message="user placed order alpha"),
        LogLine(time=now, service=svc, level="error", message="payment declined for order"),
        LogLine(time=now, service=svc, level="warn", message="cache miss on lookup"),
    ])
    frm, to = now - timedelta(minutes=1), now + timedelta(minutes=1)

    # Full-text query matches only the payment log.
    rows = store.search(frm, to, query="payment", service=svc)
    assert len(rows) == 1 and rows[0]["level"] == "error"

    # Level filter.
    warns = store.search(frm, to, service=svc, level="warn")
    assert len(warns) == 1 and warns[0]["message"] == "cache miss on lookup"

    _cleanup(store, svc)


def test_error_count_and_volume(store):
    svc = "test-" + uuid.uuid4().hex[:8]
    now = datetime.now(timezone.utc)
    store.insert_batch([
        LogLine(time=now, service=svc, level="error", message="boom"),
        LogLine(time=now, service=svc, level="error", message="boom again"),
        LogLine(time=now, service=svc, level="info", message="ok"),
    ])
    assert store.error_count(now - timedelta(minutes=1)) >= 2

    buckets = store.volume(now - timedelta(minutes=1), now + timedelta(minutes=1), 60)
    assert sum(b["total"] for b in buckets) >= 3
    assert sum(b["errors"] for b in buckets) >= 2
    assert svc in store.services()

    _cleanup(store, svc)
