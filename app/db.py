"""Postgres-backed log index. Postgres full-text search (a GENERATED tsvector +
GIN index) stands in for Elasticsearch here: at this scale it gives real
full-text search plus fast time-bucketed aggregation, without the operational
weight of running an ES cluster."""
from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional

from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from .model import LogLine

# The logs table is partitioned by day (UTC). Retention then means dropping
# whole day partitions, which Postgres does instantly and without the VACUUM
# churn of a bulk DELETE. Rows whose day has no partition yet (a far-future
# clock, an old backfill) land in logs_default instead of failing the insert,
# so a strange timestamp can never wedge the indexer.
LOGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS logs (
  id        bigserial,
  ts        timestamptz NOT NULL,
  service   text NOT NULL,
  level     text NOT NULL,
  message   text NOT NULL,
  trace_id  text,
  fields    jsonb NOT NULL DEFAULT '{}',
  -- Full-text vector is maintained by Postgres, not the app.
  search    tsvector GENERATED ALWAYS AS (to_tsvector('english', message)) STORED,
  PRIMARY KEY (id, ts)
) PARTITION BY RANGE (ts);
CREATE TABLE IF NOT EXISTS logs_default PARTITION OF logs DEFAULT;
CREATE INDEX IF NOT EXISTS logs_search_idx  ON logs USING GIN (search);
CREATE INDEX IF NOT EXISTS logs_ts_idx      ON logs (ts DESC);
CREATE INDEX IF NOT EXISTS logs_svc_lvl_idx ON logs (service, level, ts DESC);
-- "Show every log of this request": a trace lookup has no time bound, so
-- without this it scans every partition (measured 14.5 ms on 200k rows, and
-- growing with the table; 0.2 ms with it, for about 41 bytes per row).
CREATE INDEX IF NOT EXISTS logs_trace_idx   ON logs (trace_id) WHERE trace_id IS NOT NULL;
"""

# Plain key/value settings that the dashboard can change at runtime
# (retention days, the result of the last cleanup).
SETTINGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
  key        text PRIMARY KEY,
  value      jsonb NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT now()
);
"""

LOG_COLUMNS = "id, ts, service, level, message, trace_id, fields"
PARTITION_PREFIX = "logs_p"
# Advisory lock id shared by every process that changes the logs table layout,
# so the indexer, dashboard and alerter can all call migrate() at once safely.
_DDL_LOCK = 0x10650C0E
# Partitions are kept ready from yesterday to this many days ahead.
DAYS_AHEAD = 2
# Day partitions estimated below this many rows are counted exactly.
EXACT_COUNT_BELOW = 200_000

# Alert rules and alert history.
SCHEMA = """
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
-- v1.4.0: rules can also require exact field values ({"status": "500"}).
ALTER TABLE alert_rules ADD COLUMN IF NOT EXISTS fields jsonb NOT NULL DEFAULT '{}'::jsonb;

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

-- API keys. Only a SHA-256 hash of each key is stored; the key itself is shown
-- once at creation. Revoking keeps the row so the UI can show history.
CREATE TABLE IF NOT EXISTS api_keys (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  name          text NOT NULL,
  scope         text NOT NULL CHECK (scope IN ('ingest', 'read')),
  prefix        text NOT NULL,
  key_hash      text NOT NULL UNIQUE,
  created_at    timestamptz NOT NULL DEFAULT now(),
  last_used_at  timestamptz,
  revoked_at    timestamptz
);
-- v1.6.0: per-key ingest limits. NULL means no limit.
ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS rate_limit integer CHECK (rate_limit > 0);
ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS daily_quota bigint CHECK (daily_quota > 0);
"""

KEY_COLUMNS = "id, name, scope, prefix, created_at, last_used_at, revoked_at, rate_limit, daily_quota"


def _key_row(r) -> dict:
    return {
        "id": r[0],
        "name": r[1],
        "scope": r[2],
        "prefix": r[3],
        "created_at": r[4].isoformat(),
        "last_used_at": r[5].isoformat() if r[5] else None,
        "revoked_at": r[6].isoformat() if r[6] else None,
        "active": r[6] is None,
        "rate_limit": r[7],
        "daily_quota": r[8],
    }

RULE_COLUMNS = (
    "id, name, query, service, level, threshold, window_seconds, webhook, "
    "enabled, created_at, last_fired_at, fields"
)
# Fields a client may set when creating or editing a rule.
RULE_FIELDS = ("name", "query", "service", "level", "threshold", "window_seconds", "webhook", "enabled",
               "fields")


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
        "fields": r[11] or {},
    }


def _db_value(col: str, v):
    return Jsonb(v or {}) if col == "fields" else v


def _log_row(r) -> dict:
    return {
        "id": r[0],
        "time": r[1].isoformat(),
        "service": r[2],
        "level": r[3],
        "message": r[4],
        "trace_id": r[5] or "",
        "fields": r[6] or {},
    }


def _where(query: str = "", service: str = "", level: str = "", trace_id: str = "",
           fields: Optional[dict] = None, exclude: Optional[dict] = None) -> tuple[list[str], list]:
    """SQL filters shared by the explorer, alert rules and the trace view, so a
    rule counts exactly what the explorer shows for the same filters.

    fields: every key must have exactly this value. exclude: drop logs where a
    key has this value (logs without the key are kept). Each pair is its own
    containment check, so two exclusions on different keys drop either one."""
    sql: list[str] = []
    args: list = []
    if query:
        sql.append("AND search @@ websearch_to_tsquery('english', %s)")
        args.append(query)
    if service:
        sql.append("AND service = %s")
        args.append(service)
    if level:
        sql.append("AND level = %s")
        args.append(level)
    if trace_id:
        sql.append("AND trace_id = %s")
        args.append(trace_id)
    if fields:
        sql.append("AND fields @> %s")
        args.append(Jsonb(fields))
    for k, v in (exclude or {}).items():
        sql.append("AND NOT (fields @> %s)")
        args.append(Jsonb({k: v}))
    return sql, args


class Store:
    def __init__(self, database_url: str):
        # psycopg wants "postgresql://"; accept "postgres://" too.
        conninfo = database_url.replace("postgres://", "postgresql://", 1)
        self.pool = ConnectionPool(conninfo, min_size=1, max_size=10, open=True)

    def close(self) -> None:
        self.pool.close()

    def migrate(self, now: Optional[datetime] = None) -> None:
        """Create or upgrade the schema. Safe to run from every process at once.

        An install from v1.1.0 or earlier has a plain (unpartitioned) logs
        table. It is converted in one transaction: every row is copied into
        day partitions with its id kept, then the old table is dropped."""
        now = now or datetime.now(timezone.utc)
        with self.pool.connection() as conn:
            with conn.transaction():
                conn.execute("SELECT pg_advisory_xact_lock(%s)", (_DDL_LOCK,))
                kind = conn.execute(
                    "SELECT c.relkind FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE c.relname = 'logs' AND n.nspname = current_schema()"
                ).fetchone()
                if kind and kind[0] == "r":
                    self._convert_legacy_logs(conn)
                else:
                    conn.execute(LOGS_SCHEMA)
                conn.execute(SETTINGS_SCHEMA)
                conn.execute(SCHEMA)
                self._ensure_partitions(conn, now)

    def _convert_legacy_logs(self, conn) -> None:
        conn.execute("ALTER TABLE logs RENAME TO logs_legacy")
        # The old indexes would keep their names and block the new ones.
        for idx in ("logs_search_idx", "logs_ts_idx", "logs_svc_lvl_idx", "logs_trace_idx"):
            conn.execute(f"DROP INDEX IF EXISTS {idx}")
        conn.execute("ALTER TABLE logs_legacy DROP CONSTRAINT IF EXISTS logs_pkey")
        conn.execute(LOGS_SCHEMA)
        days = conn.execute(
            "SELECT DISTINCT (ts AT TIME ZONE 'UTC')::date FROM logs_legacy"
        ).fetchall()
        for (d,) in days:
            self._create_partition(conn, d)
        conn.execute(
            f"INSERT INTO logs ({LOG_COLUMNS}) SELECT {LOG_COLUMNS} FROM logs_legacy"
        )
        conn.execute(
            "SELECT setval(pg_get_serial_sequence('logs', 'id'), "
            "coalesce((SELECT max(id) FROM logs), 0) + 1, false)"
        )
        conn.execute("DROP TABLE logs_legacy")

    # ---- partitions and retention --------------------------------------

    @staticmethod
    def _partition_name(d: date) -> str:
        return f"{PARTITION_PREFIX}{d:%Y%m%d}"

    @staticmethod
    def _day_bounds(d: date) -> tuple[datetime, datetime]:
        start = datetime.combine(d, time.min, tzinfo=timezone.utc)
        return start, start + timedelta(days=1)

    def _create_partition(self, conn, d: date) -> bool:
        """Create the partition for one UTC day if it is missing. Rows for that
        day that already sit in logs_default are moved into it first (Postgres
        refuses to create a partition while the default holds its rows)."""
        name = self._partition_name(d)
        if conn.execute("SELECT to_regclass(%s)", (name,)).fetchone()[0]:
            return False
        start, end = self._day_bounds(d)
        conn.execute(
            "CREATE TEMP TABLE IF NOT EXISTS _moved "
            "(id bigint, ts timestamptz, service text, level text, message text, "
            "trace_id text, fields jsonb) ON COMMIT DROP"
        )
        conn.execute("TRUNCATE _moved")
        conn.execute(
            f"WITH d AS (DELETE FROM logs_default WHERE ts >= %s AND ts < %s RETURNING {LOG_COLUMNS}) "
            f"INSERT INTO _moved SELECT * FROM d",
            (start, end),
        )
        # Bounds come from a date object, never from user input.
        conn.execute(
            f"CREATE TABLE {name} PARTITION OF logs "
            f"FOR VALUES FROM ('{start.isoformat()}') TO ('{end.isoformat()}')"
        )
        conn.execute(f"INSERT INTO logs ({LOG_COLUMNS}) SELECT {LOG_COLUMNS} FROM _moved")
        return True

    def _ensure_partitions(self, conn, now: datetime) -> list[str]:
        today = now.astimezone(timezone.utc).date()
        created = []
        for offset in range(-1, DAYS_AHEAD + 1):
            d = today + timedelta(days=offset)
            if self._create_partition(conn, d):
                created.append(self._partition_name(d))
        return created

    def _day_partitions(self, conn) -> list[tuple[str, date]]:
        rows = conn.execute(
            "SELECT c.relname FROM pg_inherits i "
            "JOIN pg_class c ON c.oid = i.inhrelid "
            "WHERE i.inhparent = 'logs'::regclass AND c.relname LIKE %s ORDER BY c.relname",
            (PARTITION_PREFIX + "%",),
        ).fetchall()
        out = []
        for (name,) in rows:
            try:
                out.append((name, datetime.strptime(name[len(PARTITION_PREFIX):], "%Y%m%d").date()))
            except ValueError:
                continue
        return out

    def maintain(self, retention_days: int, now: Optional[datetime] = None) -> dict:
        """Create upcoming day partitions and enforce retention.

        retention_days = 0 keeps logs forever. Otherwise a day partition is
        dropped once every row in it is older than retention_days, and stray
        rows in logs_default older than that are deleted. Returns what was
        done, and stores it as the "last cleanup" for the dashboard."""
        now = now or datetime.now(timezone.utc)
        dropped: list[str] = []
        deleted = 0
        with self.pool.connection() as conn:
            with conn.transaction():
                conn.execute("SELECT pg_advisory_xact_lock(%s)", (_DDL_LOCK,))
                created = self._ensure_partitions(conn, now)
                if retention_days > 0:
                    cutoff = now - timedelta(days=retention_days)
                    for name, d in self._day_partitions(conn):
                        if self._day_bounds(d)[1] <= cutoff:
                            conn.execute(f"DROP TABLE {name}")
                            dropped.append(name)
                    deleted = conn.execute(
                        "DELETE FROM logs_default WHERE ts < %s", (cutoff,)
                    ).rowcount
                result = {
                    "at": now.isoformat(),
                    "retention_days": retention_days,
                    "created": created,
                    "dropped": dropped,
                    "deleted_rows": deleted,
                }
                self._set_setting(conn, "last_cleanup", result)
        return result

    # ---- settings -------------------------------------------------------

    @staticmethod
    def _set_setting(conn, key: str, value) -> None:
        conn.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (%s, %s::jsonb, now()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
            (key, json.dumps(value)),
        )

    def get_setting(self, key: str, default=None):
        with self.pool.connection() as conn:
            r = conn.execute("SELECT value FROM settings WHERE key = %s", (key,)).fetchone()
        return r[0] if r else default

    def set_setting(self, key: str, value) -> None:
        with self.pool.connection() as conn:
            self._set_setting(conn, key, value)

    def delete_setting(self, key: str) -> None:
        with self.pool.connection() as conn:
            conn.execute("DELETE FROM settings WHERE key = %s", (key,))

    def retention(self, env_default: int) -> tuple[int, str]:
        """Effective retention in days and where it came from: a value saved
        from the dashboard wins over the RETENTION_DAYS environment variable."""
        saved = self.get_setting("retention_days")
        if isinstance(saved, int) and saved >= 0:
            return saved, "dashboard"
        return max(0, env_default), "env"

    def storage(self) -> dict:
        """Disk use and row counts per day partition for the Storage panel.
        Partitions under EXACT_COUNT_BELOW rows are counted exactly; bigger ones
        use Postgres statistics, so the panel stays fast on big tables."""
        with self.pool.connection() as conn:
            parts = []
            names = [(n, d) for n, d in self._day_partitions(conn)] + [("logs_default", None)]
            total_bytes = 0
            total_rows = 0
            approx = False
            for name, d in names:
                size, est = conn.execute(
                    "SELECT pg_total_relation_size(%s::regclass), c.reltuples "
                    "FROM pg_class c WHERE c.oid = %s::regclass",
                    (name, name),
                ).fetchone()
                # Stats can be stale (a partition analyzed while still empty
                # reports 0), so only trust them for big partitions where an
                # exact count would be slow.
                if est is not None and est >= EXACT_COUNT_BELOW:
                    rows, exact = int(est), False
                else:
                    rows, exact = conn.execute(f"SELECT count(*) FROM {name}").fetchone()[0], True
                approx = approx or not exact
                total_bytes += size
                total_rows += rows
                if d is None and rows == 0:
                    continue
                parts.append({
                    "name": name,
                    "day": d.isoformat() if d else None,
                    "rows": rows,
                    "rows_exact": exact,
                    "bytes": size,
                })
            oldest = conn.execute("SELECT min(ts) FROM logs").fetchone()[0]
        return {
            "partitions": parts,
            "total_bytes": total_bytes,
            "total_rows": total_rows,
            "rows_approximate": approx,
            "oldest_log": oldest.isoformat() if oldest else None,
        }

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
        self, since: datetime, query: str = "", service: str = "", level: str = "",
        fields: Optional[dict] = None,
    ) -> int:
        """How many logs since `since` match a search (same semantics as the
        log explorer). This is what every alert rule evaluates."""
        where, args = _where(query, service, level, fields=fields)
        sql = " ".join(["SELECT count(*) FROM logs WHERE ts >= %s", *where])
        with self.pool.connection() as conn:
            return conn.execute(sql, [since, *args]).fetchone()[0]

    # ---- API keys ------------------------------------------------------

    def create_key(self, name: str, scope: str, prefix: str, key_hash: str) -> dict:
        with self.pool.connection() as conn:
            r = conn.execute(
                f"INSERT INTO api_keys (name, scope, prefix, key_hash) VALUES (%s, %s, %s, %s) "
                f"RETURNING {KEY_COLUMNS}",
                (name, scope, prefix, key_hash),
            ).fetchone()
        return _key_row(r)

    def list_keys(self) -> list[dict]:
        with self.pool.connection() as conn:
            cur = conn.execute(
                f"SELECT {KEY_COLUMNS} FROM api_keys ORDER BY revoked_at IS NOT NULL, id DESC"
            )
            return [_key_row(r) for r in cur.fetchall()]

    def revoke_key(self, key_id: int) -> Optional[dict]:
        """Revoke a key (idempotent). Returns None if there is no such key."""
        with self.pool.connection() as conn:
            r = conn.execute(
                f"UPDATE api_keys SET revoked_at = coalesce(revoked_at, now()) WHERE id = %s "
                f"RETURNING {KEY_COLUMNS}",
                (key_id,),
            ).fetchone()
        return _key_row(r) if r else None

    def active_key_hashes(self) -> dict:
        """{scope: {key_hash: id}} for every active key, plus "limits":
        {id: (rate_limit, daily_quota)} for keys that have a limit; what
        KeyCache loads."""
        out: dict = {s: {} for s in ("ingest", "read")}
        limits: dict = {}
        with self.pool.connection() as conn:
            for kid, scope, h, rate, quota in conn.execute(
                "SELECT id, scope, key_hash, rate_limit, daily_quota FROM api_keys "
                "WHERE revoked_at IS NULL"
            ).fetchall():
                out.setdefault(scope, {})[h] = kid
                if rate or quota:
                    limits[kid] = (rate or 0, quota or 0)
        out["limits"] = limits
        return out

    def set_key_limits(self, key_id: int, rate_limit: Optional[int],
                       daily_quota: Optional[int]) -> Optional[dict]:
        """Set (or clear, with None) an ingest key's limits. None if there is
        no such key."""
        with self.pool.connection() as conn:
            r = conn.execute(
                f"UPDATE api_keys SET rate_limit = %s, daily_quota = %s WHERE id = %s "
                f"RETURNING {KEY_COLUMNS}",
                (rate_limit, daily_quota, key_id),
            ).fetchone()
        return _key_row(r) if r else None

    def touch_keys(self, ids: set) -> None:
        if not ids:
            return
        with self.pool.connection() as conn:
            conn.execute(
                "UPDATE api_keys SET last_used_at = now() WHERE id = ANY(%s)", (list(ids),)
            )

    # ---- alert rules ---------------------------------------------------

    def create_rule(self, rule: dict) -> dict:
        cols = [c for c in RULE_FIELDS if c in rule]
        with self.pool.connection() as conn:
            r = conn.execute(
                f"INSERT INTO alert_rules ({', '.join(cols)}) "
                f"VALUES ({', '.join(['%s'] * len(cols))}) RETURNING {RULE_COLUMNS}",
                [_db_value(c, rule[c]) for c in cols],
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
                [_db_value(c, changes[c]) for c in cols] + [rule_id],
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
        trace_id: str = "",
        fields: Optional[dict] = None,
        exclude: Optional[dict] = None,
    ) -> list[dict]:
        where, args = _where(query, service, level, trace_id, fields, exclude)
        limit = max(1, min(limit, 500))
        sql = " ".join([
            f"SELECT {LOG_COLUMNS} FROM logs WHERE ts >= %s AND ts < %s",
            *where,
            "ORDER BY ts DESC, id DESC LIMIT %s",
        ])
        with self.pool.connection() as conn:
            cur = conn.execute(sql, [frm, to, *args, limit])
            return [_log_row(r) for r in cur.fetchall()]

    # ---- one log, its neighbours, its trace -----------------------------

    def get_log(self, log_id: int, ts: Optional[datetime] = None) -> Optional[dict]:
        """One log by id. Passing its timestamp lets Postgres read only that
        day's partition; without it the (id, ts) primary key is used on each."""
        sql = f"SELECT {LOG_COLUMNS} FROM logs WHERE id = %s"
        args: list = [log_id]
        if ts is not None:
            sql += " AND ts = %s"
            args.append(ts)
        with self.pool.connection() as conn:
            r = conn.execute(sql + " LIMIT 1", args).fetchone()
        return _log_row(r) if r else None

    def log_context(self, anchor: dict, before: int = 25, after: int = 25,
                    same_service: bool = True) -> dict:
        """The lines written just before and after one log, oldest first: what
        `tail` would have shown around it. Ties on the timestamp are broken by
        id, which follows insert order. Looks at most a day either way so only
        one or two partitions are read."""
        ts = datetime.fromisoformat(anchor["time"])
        before = max(0, min(before, 200))
        after = max(0, min(after, 200))
        svc = "AND service = %s" if same_service else ""
        svc_arg = [anchor["service"]] if same_service else []
        day = timedelta(days=1)
        with self.pool.connection() as conn:
            older = conn.execute(
                f"SELECT {LOG_COLUMNS} FROM logs WHERE ts >= %s AND (ts, id) < (%s, %s) {svc} "
                "ORDER BY ts DESC, id DESC LIMIT %s",
                [ts - day, ts, anchor["id"], *svc_arg, before],
            ).fetchall() if before else []
            newer = conn.execute(
                f"SELECT {LOG_COLUMNS} FROM logs WHERE ts <= %s AND (ts, id) > (%s, %s) {svc} "
                "ORDER BY ts, id LIMIT %s",
                [ts + day, ts, anchor["id"], *svc_arg, after],
            ).fetchall() if after else []
        return {
            "before": [_log_row(r) for r in reversed(older)],
            "log": anchor,
            "after": [_log_row(r) for r in newer],
        }

    def trace(self, trace_id: str, limit: int = 1000) -> dict:
        """Every log of one trace across all services and all retained days,
        oldest first, plus a summary for the timeline header."""
        limit = max(1, min(limit, 5000))
        with self.pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {LOG_COLUMNS} FROM logs WHERE trace_id = %s ORDER BY ts, id LIMIT %s",
                [trace_id, limit + 1],
            ).fetchall()
        truncated = len(rows) > limit
        lines = [_log_row(r) for r in rows[:limit]]
        first = rows[0][1] if rows else None
        last = rows[min(len(rows), limit) - 1][1] if rows else None
        services: list[str] = []
        for line in lines:
            if line["service"] not in services:
                services.append(line["service"])
        return {
            "trace_id": trace_id,
            "lines": lines,
            "count": len(lines),
            "truncated": truncated,
            "services": services,
            "errors": sum(1 for line in lines if line["level"] == "error"),
            "first": first.isoformat() if first else None,
            "last": last.isoformat() if last else None,
            "duration_ms": round((last - first).total_seconds() * 1000, 1) if rows else 0,
        }

    def services(self) -> list[str]:
        with self.pool.connection() as conn:
            cur = conn.execute("SELECT DISTINCT service FROM logs ORDER BY service")
            return [r[0] for r in cur.fetchall()]

    # ---- live tail ----------------------------------------------------------

    def max_log_id(self) -> int:
        """The newest log id. Ids come from one sequence and grow with insert
        order, so a tail can follow new logs by id whatever their timestamp."""
        with self.pool.connection() as conn:
            return conn.execute("SELECT coalesce(max(id), 0) FROM logs").fetchone()[0]

    def logs_after(
        self,
        after_id: int,
        query: str = "",
        service: str = "",
        level: str = "",
        trace_id: str = "",
        fields: Optional[dict] = None,
        exclude: Optional[dict] = None,
        limit: int = 5000,
        skip_ids: Optional[list[int]] = None,
    ) -> list[dict]:
        """Logs inserted after `after_id` that match the explorer filters, in
        insert order. Not limited by timestamp: a line that arrives late (an
        agent catching up after an outage) is still new to someone tailing."""
        where, args = _where(query, service, level, trace_id, fields, exclude)
        limit = max(1, min(limit, 10000))
        skip = "AND id <> ALL(%s)" if skip_ids else ""
        sql = " ".join([
            f"SELECT {LOG_COLUMNS} FROM logs WHERE id > %s {skip}",
            *where,
            "ORDER BY id LIMIT %s",
        ])
        params = [after_id, *([list(skip_ids)] if skip_ids else []), *args, limit]
        with self.pool.connection() as conn:
            return [_log_row(r) for r in conn.execute(sql, params).fetchall()]
