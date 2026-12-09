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

-- User-defined alert rules: "fire when >= threshold logs matching this search
-- show up within window_seconds". last_fired_at lives in the database so the
-- cooldown survives an alerter restart (no duplicate page after a deploy).
CREATE TABLE IF NOT EXISTS alert_rules (
  id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  name           text NOT NULL,
  query          text NOT NULL DEFAULT '',
  service        text NOT NULL DEFAULT '',
  level          text NOT NULL DEFAULT '',
  threshold      integer NOT NULL CHECK (threshold > 0),
  window_seconds integer NOT NULL CHECK (window_seconds BETWEEN 60 AND 86400),
  webhook        text NOT NULL DEFAULT '',
  enabled        boolean NOT NULL DEFAULT true,
  created_at     timestamptz NOT NULL DEFAULT now(),
  last_fired_at  timestamptz
);

-- Every alert that fired, so "what paged us last night?" has an answer.
-- rule_id is NULL for the built-in env-configured error-spike rule.
CREATE TABLE IF NOT EXISTS alert_events (
  id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  rule_id        bigint REFERENCES alert_rules(id) ON DELETE SET NULL,
  rule_name      text NOT NULL,
  count          integer NOT NULL,
  threshold      integer NOT NULL,
  window_seconds integer NOT NULL,
  delivery       text NOT NULL,
  fired_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS alert_events_fired_idx ON alert_events (fired_at DESC);
"""

RULE_COLUMNS = (
    "id, name, query, service, level, threshold, window_seconds, webhook, "
    "enabled, created_at, last_fired_at"
)
# Fields a client may set when creating or editing a rule.
RULE_FIELDS = ("name", "query", "service", "level", "threshold", "window_seconds", "webhook", "enabled")


def _rule_row(r) -> dict:
    return {
        "id": r[0],
        "name": r[1],
        "query": r[2],
        "service": r[3],
        "level": r[4],
        "threshold": r[5],
        "window_seconds": r[6],
        "webhook": r[7],
        "enabled": r[8],
        "created_at": r[9].isoformat(),
        "last_fired_at": r[10].isoformat() if r[10] else None,
    }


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
        """How many error-level logs since a given time — the built-in alert query."""
        return self.count_matching(since, level="error")

    def count_matching(
        self, since: datetime, query: str = "", service: str = "", level: str = ""
    ) -> int:
        """How many logs since `since` match a search (same semantics as the
        log explorer). This is what every alert rule evaluates."""
        sql = ["SELECT count(*) FROM logs WHERE ts >= %s"]
        args: list = [since]
        if query:
            sql.append("AND search @@ websearch_to_tsquery('english', %s)")
            args.append(query)
        if service:
            sql.append("AND service = %s")
            args.append(service)
        if level:
            sql.append("AND level = %s")
            args.append(level)
        with self.pool.connection() as conn:
            return conn.execute(" ".join(sql), args).fetchone()[0]

    # ---- alert rules ---------------------------------------------------

    def create_rule(self, rule: dict) -> dict:
        cols = [c for c in RULE_FIELDS if c in rule]
        with self.pool.connection() as conn:
            r = conn.execute(
                f"INSERT INTO alert_rules ({', '.join(cols)}) "
                f"VALUES ({', '.join(['%s'] * len(cols))}) RETURNING {RULE_COLUMNS}",
                [rule[c] for c in cols],
            ).fetchone()
        return _rule_row(r)

    def list_rules(self, enabled_only: bool = False) -> list[dict]:
        where = "WHERE enabled" if enabled_only else ""
        with self.pool.connection() as conn:
            cur = conn.execute(f"SELECT {RULE_COLUMNS} FROM alert_rules {where} ORDER BY id")
            return [_rule_row(r) for r in cur.fetchall()]

    def get_rule(self, rule_id: int) -> Optional[dict]:
        with self.pool.connection() as conn:
            r = conn.execute(
                f"SELECT {RULE_COLUMNS} FROM alert_rules WHERE id = %s", (rule_id,)
            ).fetchone()
        return _rule_row(r) if r else None

    def update_rule(self, rule_id: int, changes: dict) -> Optional[dict]:
        cols = [c for c in RULE_FIELDS if c in changes]
        if not cols:
            return self.get_rule(rule_id)
        sets = ", ".join(f"{c} = %s" for c in cols)
        with self.pool.connection() as conn:
            r = conn.execute(
                f"UPDATE alert_rules SET {sets} WHERE id = %s RETURNING {RULE_COLUMNS}",
                [changes[c] for c in cols] + [rule_id],
            ).fetchone()
        return _rule_row(r) if r else None

    def delete_rule(self, rule_id: int) -> bool:
        with self.pool.connection() as conn:
            cur = conn.execute("DELETE FROM alert_rules WHERE id = %s", (rule_id,))
            return cur.rowcount > 0

    def mark_rule_fired(self, rule_id: int, at: datetime) -> None:
        with self.pool.connection() as conn:
            conn.execute("UPDATE alert_rules SET last_fired_at = %s WHERE id = %s", (at, rule_id))

    def record_alert(
        self,
        rule_id: Optional[int],
        rule_name: str,
        count: int,
        threshold: int,
        window_seconds: int,
        delivery: str,
        at: datetime,
    ) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                """INSERT INTO alert_events
                   (rule_id, rule_name, count, threshold, window_seconds, delivery, fired_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                (rule_id, rule_name, count, threshold, window_seconds, delivery, at),
            )

    def alert_events(self, limit: int = 50, rule_id: Optional[int] = None) -> list[dict]:
        limit = max(1, min(limit, 500))
        sql = "SELECT id, rule_id, rule_name, count, threshold, window_seconds, delivery, fired_at FROM alert_events"
        args: list = []
        if rule_id is not None:
            sql += " WHERE rule_id = %s"
            args.append(rule_id)
        sql += " ORDER BY fired_at DESC, id DESC LIMIT %s"
        args.append(limit)
        with self.pool.connection() as conn:
            return [
                {
                    "id": r[0],
                    "rule_id": r[1],
                    "rule_name": r[2],
                    "count": r[3],
                    "threshold": r[4],
                    "window_seconds": r[5],
                    "delivery": r[6],
                    "fired_at": r[7].isoformat(),
                }
                for r in conn.execute(sql, args).fetchall()
            ]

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
