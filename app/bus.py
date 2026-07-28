"""Ingestion buffer: a Redis Stream that decouples log producers from the
indexer. Bursts pile up in the stream instead of blocking producers or
overwhelming Postgres; the indexer drains it in batches at its own pace. A
consumer group gives at-least-once delivery with acking, so an indexer crash
doesn't lose un-indexed logs."""
from __future__ import annotations

import redis


class Bus:
    def __init__(self, redis_url: str, stream: str, group: str):
        self.r = redis.Redis.from_url(redis_url, decode_responses=True)
        self.stream = stream
        self.group = group

    def close(self) -> None:
        self.r.close()

    def ping(self) -> bool:
        return self.r.ping()

    def ensure_group(self) -> None:
        """Create the consumer group (and stream, via MKSTREAM) if absent.
        BUSYGROUP just means it already exists."""
        try:
            self.r.xgroup_create(self.stream, self.group, id="0", mkstream=True)
        except redis.ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise

    # Cap the stream so acked-but-not-deleted entries can't grow unbounded.
    # approximate=True lets Redis trim in efficient whole-node chunks.
    MAXLEN = 100_000

    def publish(self, data: str) -> None:
        self.r.xadd(self.stream, {"data": data}, maxlen=self.MAXLEN, approximate=True)

    def publish_batch(self, items: list[str]) -> None:
        pipe = self.r.pipeline()
        for it in items:
            pipe.xadd(self.stream, {"data": it}, maxlen=self.MAXLEN, approximate=True)
        pipe.execute()

    def consume(self, consumer: str, count: int, block_ms: int) -> list[tuple[str, str]]:
        """Read up to `count` new messages, blocking up to block_ms for at least
        one. Returns (id, data) pairs; ack once indexed."""
        res = self.r.xreadgroup(
            self.group, consumer, {self.stream: ">"}, count=count, block=block_ms
        )
        out: list[tuple[str, str]] = []
        for _stream, messages in res or []:
            for msg_id, values in messages:
                out.append((msg_id, values.get("data", "")))
        return out

    def ack(self, *ids: str) -> None:
        if ids:
            self.r.xack(self.stream, self.group, *ids)

    def length(self) -> int:
        return self.r.xlen(self.stream)

    def pending(self) -> int:
        """Number of delivered-but-unacked messages — the real indexing lag /
        buffer depth. Healthy steady state is ~0; a rising value means the
        indexer is falling behind producers."""
        try:
            summary = self.r.xpending(self.stream, self.group)
            return int(summary.get("pending", 0)) if summary else 0
        except redis.ResponseError:
            return 0
