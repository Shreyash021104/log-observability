"""Retention and day partitions, against a real Postgres in a throwaway
database: upgrading a v1.1.0 table keeps every row and id, expired days are
dropped, rows with odd timestamps never fail an insert, and nothing is deleted
when retention is 0 (the default)."""
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import psycopg
import pytest

from app.config import cfg
from app.db import Store
from app.model import LogLine

# The logs table exactly as v1.1.0 created it (unpartitioned).
LEGACY_SCHEMA = """
CREATE TABLE logs (
  id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  ts        timestamptz NOT NULL,
  service   text NOT NULL,
  level     text NOT NULL,
  message   text NOT NULL,
  trace_id  text,
  fields    jsonb NOT NULL DEFAULT '{}',
  search    tsvector GENERATED ALWAYS AS (to_tsvector('english', message)) STORED
);
CREATE INDEX logs_search_idx  ON logs USING GIN (search);
CREATE INDEX logs_ts_idx      ON logs (ts DESC);
CREATE INDEX logs_svc_lvl_idx ON logs (service, level, ts DESC);
"""

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


def _admin_url() -> str:
    url = urlparse(cfg.database_url.replace("postgres://", "postgresql://", 1))
    return url._replace(path="/postgres").geturl()


@pytest.fixture
def db_url():
    """A fresh, empty database per test, dropped afterwards."""
    name = "logpipe_ret_" + uuid.uuid4().hex[:8]
    with psycopg.connect(_admin_url(), autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}"')
    url = urlparse(cfg.database_url.replace("postgres://", "postgresql://", 1))
    yield url._replace(path="/" + name).geturl()
    with psycopg.connect(_admin_url(), autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture
def store(db_url):
    s = Store(db_url)
    s.migrate(now=NOW)
    yield s
    s.close()


def _line(ts, msg="hello world", level="info", svc="api"):
    return LogLine(time=ts, service=svc, level=level, message=msg)


def _partitions(store):
    with store.pool.connection() as c:
        return [n for n, _ in store._day_partitions(c)]


def _count(store, table="logs"):
    with store.pool.connection() as c:
        return c.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_fresh_schema_is_partitioned_with_days_ready(store):
    with store.pool.connection() as c:
        kind = c.execute("SELECT relkind FROM pg_class WHERE relname = 'logs'").fetchone()[0]
    assert kind == "p"
    assert _partitions(store) == [
        "logs_p20261213", "logs_p20261214", "logs_p20261215", "logs_p20261216",
    ]
    # Running migrate again (every process does) changes nothing.
    store.migrate(now=NOW)
    assert len(_partitions(store)) == 4


def test_upgrade_from_unpartitioned_table_keeps_rows_and_ids(db_url):
    with psycopg.connect(db_url, autocommit=True) as c:
        c.execute(LEGACY_SCHEMA)
        for days_ago, msg in [(40, "very old payment timeout"), (3, "older"), (0, "fresh")]:
            c.execute(
                "INSERT INTO logs (ts, service, level, message) VALUES (%s, 'api', 'error', %s)",
                (NOW - timedelta(days=days_ago), msg),
            )
        before = c.execute("SELECT id, message FROM logs ORDER BY id").fetchall()

    s = Store(db_url)
    try:
        s.migrate(now=NOW)
        with s.pool.connection() as c:
            assert c.execute("SELECT relkind FROM pg_class WHERE relname = 'logs'").fetchone()[0] == "p"
            assert c.execute("SELECT to_regclass('logs_legacy')").fetchone()[0] is None
            after = c.execute("SELECT id, message FROM logs ORDER BY id").fetchall()
        assert after == before
        assert "logs_p20261104" in _partitions(s)  # the 40-day-old row got its own day
        # Full-text search still works on converted rows.
        hits = s.search(NOW - timedelta(days=60), NOW + timedelta(days=1), query="payment")
        assert [h["message"] for h in hits] == ["very old payment timeout"]
        # New ids continue after the old ones.
        s.insert_batch([_line(NOW, "after upgrade")])
        with s.pool.connection() as c:
            new_id = c.execute("SELECT id FROM logs WHERE message = 'after upgrade'").fetchone()[0]
        assert new_id > max(i for i, _ in before)
    finally:
        s.close()


def test_retention_drops_only_expired_days(store):
    store.migrate(now=NOW - timedelta(days=10))  # partitions from 10 days ago exist too
    store.insert_batch([
        _line(NOW - timedelta(days=10), "ten days"),
        _line(NOW - timedelta(days=9), "nine days"),
        _line(NOW - timedelta(hours=1), "today"),
    ])
    result = store.maintain(retention_days=7, now=NOW)
    assert "logs_p20261204" in result["dropped"] and "logs_p20261205" in result["dropped"]
    assert all(p >= "logs_p20261206" for p in _partitions(store))
    msgs = [r["message"] for r in store.search(NOW - timedelta(days=30), NOW + timedelta(days=1))]
    assert msgs == ["today"]
    assert store.get_setting("last_cleanup")["dropped"] == result["dropped"]


def test_retention_zero_keeps_everything(store):
    store.migrate(now=NOW - timedelta(days=400))
    store.insert_batch([_line(NOW - timedelta(days=400), "ancient")])
    result = store.maintain(retention_days=0, now=NOW)
    assert result["dropped"] == [] and result["deleted_rows"] == 0
    assert _count(store) == 1


def test_odd_timestamps_land_in_default_and_move_into_their_day(store):
    future = NOW + timedelta(days=30)
    store.insert_batch([_line(future, "clock skew"), _line(NOW - timedelta(days=90), "backfill")])
    assert _count(store, "logs_default") == 2

    # Later, that future day arrives: its partition is created and the row moves in.
    store.maintain(retention_days=0, now=future)
    assert _count(store, "logs_default") == 1
    assert _count(store, "logs_p20270113") == 1
    assert store.search(future - timedelta(hours=1), future + timedelta(hours=1))[0]["message"] == "clock skew"

    # Retention also removes old stray rows from the default partition.
    result = store.maintain(retention_days=30, now=NOW)
    assert result["deleted_rows"] == 1
    assert _count(store, "logs_default") == 0


def test_retention_setting_prefers_dashboard_value(store):
    assert store.retention(env_default=14) == (14, "env")
    store.set_setting("retention_days", 3)
    assert store.retention(env_default=14) == (3, "dashboard")
    store.delete_setting("retention_days")
    assert store.retention(env_default=0) == (0, "env")


def test_storage_report(store):
    store.insert_batch([_line(NOW, f"m{i}") for i in range(5)])
    rep = store.storage()
    today = [p for p in rep["partitions"] if p["day"] == "2026-12-14"][0]
    assert today["rows"] == 5 and today["rows_exact"] is True and today["bytes"] > 0
    assert rep["total_rows"] == 5 and rep["total_bytes"] > 0
    assert rep["oldest_log"].startswith("2026-12-14")
    # An empty default partition is not listed.
    assert all(p["name"] != "logs_default" for p in rep["partitions"])


def test_indexer_accepts_any_timestamp_and_maintenance_never_raises(store, monkeypatch):
    from app import indexer
    from app.bus import Bus

    stream = "test.ret." + uuid.uuid4().hex[:8]
    bus = Bus(cfg.redis_url, stream, "ret-grp")
    bus.ensure_group()
    try:
        bus.publish(_line(NOW - timedelta(days=5 * 365), "from 2021").to_json())
        bus.publish(_line(NOW + timedelta(days=365), "from 2027").to_json())
        assert indexer.drain_once(store, bus, consumer="t", count=10, block_ms=500) == 2
        assert _count(store, "logs_default") == 2
        assert indexer.drain_once(store, bus, consumer="t", count=10, block_ms=100) == 0
    finally:
        bus.r.delete(stream)
        bus.close()

    monkeypatch.setattr(store, "maintain", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    assert indexer.maintain(store) is None


def test_storage_counts_are_exact_even_with_stale_stats(store):
    with store.pool.connection() as c:
        c.execute("ANALYZE logs_p20261214")  # stats now say 0 rows
    store.insert_batch([_line(NOW, f"late {i}") for i in range(7)])
    today = [p for p in store.storage()["partitions"] if p["day"] == "2026-12-14"][0]
    assert today["rows"] == 7 and today["rows_exact"] is True
