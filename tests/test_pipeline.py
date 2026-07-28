"""End-to-end integration: a log published to the Redis Stream is drained by the
indexer into Postgres and is then searchable. Exercises bus + indexer + store
together against real Redis and Postgres."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.bus import Bus
from app.config import cfg
from app.db import Store
from app.indexer import drain_once
from app.model import LogLine


@pytest.fixture
def stream_and_store():
    stream = "test.stream." + uuid.uuid4().hex[:8]
    store = Store(cfg.database_url)
    store.migrate()
    bus = Bus(cfg.redis_url, stream, "test-grp")
    bus.ensure_group()
    yield bus, store, stream
    bus.r.delete(stream)
    store.close()
    bus.close()


def test_stream_to_postgres(stream_and_store):
    bus, store, _ = stream_and_store
    svc = "pipe-" + uuid.uuid4().hex[:8]
    now = datetime.now(timezone.utc)

    for i in range(3):
        level = "error" if i == 0 else "info"
        bus.publish(LogLine(time=now, service=svc, level=level, message=f"event {i}").to_json())

    handled = drain_once(store, bus, consumer="t", count=10, block_ms=1000)
    assert handled == 3

    rows = store.search(now - timedelta(minutes=1), now + timedelta(minutes=1), service=svc)
    assert len(rows) == 3
    assert store.error_count(now - timedelta(minutes=1)) >= 1

    # A second drain has nothing left (messages were acked).
    assert drain_once(store, bus, consumer="t", count=10, block_ms=200) == 0

    with store.pool.connection() as c:
        c.execute("DELETE FROM logs WHERE service = %s", (svc,))
