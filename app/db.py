"""Postgres-backed log index. Postgres full-text search (a GENERATED tsvector +
GIN index) stands in for Elasticsearch here: at this scale it gives real
full-text search plus fast time-bucketed aggregation, without the operational
weight of running an ES cluster."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Optional

from psycopg_pool import ConnectionPool

from .model import LogLine

SCHEMA = """
CREATE TABLE IF NOT EXISTS logs (
  id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  ts        timestamptz NOT NULL,
  service   text NOT NULL,
  level     text NOT NULL,
  message   text NOT NULL,
  trace_id  text,
  fields    jsonb NOT NULL DEFAULT '{}',
  -- Full-text vector is maintained by Postgres, not the app.
  search    tsvector GENERATED ALWAYS AS (to_tsvector('english', message)) STORED
);
CREATE INDEX IF NOT EXISTS logs_search_idx  ON logs USING GIN (search);
CREATE INDEX IF NOT EXISTS logs_ts_idx      ON logs (ts DESC);
CREATE INDEX IF NOT EXISTS logs_svc_lvl_idx ON logs (service, level, ts DESC);
"""


class Store:
    def __init__(self, database_url: str):
        # psycopg wants "postgresql://"; accept "postgres://" too.
        conninfo = database_url.replace("postgres://", "postgresql://", 1)
        self.pool = ConnectionPool(conninfo, min_size=1, max_size=10, open=True)

    def close(self) -> None:
        self.pool.close()

    def migrate(self) -> None:
        with self.pool.connection() as conn:
            conn.execute(SCHEMA)

    def insert_batch(self, lines: list[LogLine]) -> None:
        """Bulk-insert a batch in a single round trip. The indexer calls this so
        writes are amortized under bursty load."""
        if not lines:
            return
        rows = [
            (
                l.time,
                l.service,
                l.level,
                l.message,
                l.trace_id or None,
                json.dumps(l.fields or {}),
            )
            for l in lines
        ]
        with self.pool.connection() as conn, conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO logs (ts, service, level, message, trace_id, fields)
                   VALUES (%s, %s, %s, %s, %s, %s::jsonb)""",
                rows,
            )

    def volume(self, frm: datetime, to: datetime, bucket_seconds: int) -> list[dict]:
        """Per-bucket total and error counts between frm and to (for the charts)."""
        with self.pool.connection() as conn:
            cur = conn.execute(
                """
                SELECT date_bin(make_interval(secs => %s), ts, 'epoch') AS b,
                       count(*) AS total,
                       count(*) FILTER (WHERE level = 'error') AS errors
                FROM logs
                WHERE ts >= %s AND ts < %s
                GROUP BY b ORDER BY b
                """,
                (bucket_seconds, frm, to),
            )
            return [
                {"time": b.isoformat(), "total": total, "errors": errors}
                for b, total, errors in cur.fetchall()
            ]

    def error_count(self, since: datetime) -> int:
        """How many error-level logs since a given time — the alert query."""
        with self.pool.connection() as conn:
            cur = conn.execute(
                "SELECT count(*) FROM logs WHERE level = 'error' AND ts >= %s",
                (since,),
            )
            return cur.fetchone()[0]

    def search(
        self,
        frm: datetime,
        to: datetime,
        query: str = "",
        service: str = "",
        level: str = "",
        limit: int = 100,
    ) -> list[dict]:
        sql = [
            "SELECT id, ts, service, level, message, coalesce(trace_id,''), fields",
            "FROM logs WHERE ts >= %s AND ts < %s",
        ]
        args: list = [frm, to]
        if query:
            sql.append("AND search @@ websearch_to_tsquery('english', %s)")
            args.append(query)
        if service:
            sql.append("AND service = %s")
            args.append(service)
        if level:
            sql.append("AND level = %s")
            args.append(level)
        limit = max(1, min(limit, 500))
        sql.append("ORDER BY ts DESC LIMIT %s")
        args.append(limit)
        with self.pool.connection() as conn:
            cur = conn.execute(" ".join(sql), args)
            return [
                {
                    "id": r[0],
                    "time": r[1].isoformat(),
                    "service": r[2],
                    "level": r[3],
                    "message": r[4],
                    "trace_id": r[5],
                    "fields": r[6],
                }
                for r in cur.fetchall()
            ]

    def services(self) -> list[str]:
        with self.pool.connection() as conn:
            cur = conn.execute("SELECT DISTINCT service FROM logs ORDER BY service")
            return [r[0] for r in cur.fetchall()]
