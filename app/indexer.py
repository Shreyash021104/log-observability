"""Drains the Redis Stream and bulk-writes to Postgres. Reads in batches, indexes
them in one round trip, then acks — so throughput is high and a crash before ack
simply redelivers the batch (at-least-once). Duplicate redelivery is acceptable:
a repeated log line is harmless, so we favor simplicity over exactly-once."""
from __future__ import annotations

import signal
import time

from .bus import Bus
from .config import cfg
from .db import Store
from .model import LogLine

BATCH_SIZE = 200
BLOCK_MS = 2000


def drain_once(store: Store, bus: Bus, consumer: str = "indexer-1",
               count: int = BATCH_SIZE, block_ms: int = BLOCK_MS) -> int:
    """Consume one batch from the stream, index it, and ack. Returns the number
    of messages handled. Factored out so the pipeline is testable end-to-end."""
    msgs = bus.consume(consumer, count, block_ms)
    if not msgs:
        return 0
    lines: list[LogLine] = []
    ids: list[str] = []
    for msg_id, data in msgs:
        ids.append(msg_id)
        try:
            lines.append(LogLine.from_json(data))
        except Exception:  # noqa: BLE001 - malformed line; ack so it can't wedge the stream
            continue
    store.insert_batch(lines)  # raises on failure -> caller doesn't ack -> redelivery
    bus.ack(*ids)
    return len(msgs)


def maintain(store: Store) -> dict | None:
    """Create upcoming day partitions and drop logs past retention. Never
    raises: a failed cleanup must not stop log indexing."""
    try:
        days, source = store.retention(cfg.retention_days)
        result = store.maintain(days)
        if result["dropped"] or result["deleted_rows"]:
            print(
                f"retention ({days}d from {source}): dropped {len(result['dropped'])} day(s), "
                f"deleted {result['deleted_rows']} stray row(s)",
                flush=True,
            )
        return result
    except Exception as e:  # noqa: BLE001
        print(f"maintenance error (will retry): {e}", flush=True)
        return None


def run() -> None:
    store = Store(cfg.database_url)
    store.migrate()
    bus = Bus(cfg.redis_url, cfg.stream_key, cfg.consumer_group)
    bus.ensure_group()

    running = True

    def stop(*_):
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    print(f"indexer consuming {cfg.stream_key!r} as 'indexer-1'", flush=True)
    maintain(store)
    next_maintenance = time.monotonic() + cfg.maintenance_interval_seconds
    while running:
        if time.monotonic() >= next_maintenance:
            maintain(store)
            next_maintenance = time.monotonic() + cfg.maintenance_interval_seconds
        try:
            drain_once(store, bus)
        except Exception as e:  # noqa: BLE001 - don't ack -> batch is redelivered
            print(f"indexer error (will redeliver): {e}", flush=True)
            time.sleep(1)

    store.close()
    bus.close()


if __name__ == "__main__":
    run()
