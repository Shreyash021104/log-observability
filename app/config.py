"""Environment-driven configuration with sane local-dev defaults, so every
process reads settings the same way."""
from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Config:
    database_url: str = os.getenv(
        "DATABASE_URL", "postgres://localhost:5432/logpipe"
    )
    redis_url: str = os.getenv("REDIS_URL", "redis://localhost:6379/0")
    stream_key: str = os.getenv("STREAM_KEY", "logs.stream")
    consumer_group: str = os.getenv("CONSUMER_GROUP", "indexers")

    ingest_host: str = os.getenv("INGEST_HOST", "127.0.0.1")
    ingest_port: int = int(os.getenv("INGEST_PORT", "8081"))
    ingest_url: str = os.getenv("INGEST_URL", "http://127.0.0.1:8081/ingest")

    dashboard_host: str = os.getenv("DASHBOARD_HOST", "127.0.0.1")
    dashboard_port: int = int(os.getenv("DASHBOARD_PORT", "8080"))

    # Alerting
    alert_window_seconds: int = int(os.getenv("ALERT_WINDOW_SECONDS", "300"))  # 5 min
    alert_threshold: int = int(os.getenv("ALERT_THRESHOLD", "20"))
    alert_webhook: str = os.getenv("ALERT_WEBHOOK", "")  # empty -> stub (log to stdout)

    # Optional admin token. When set, creating/editing/deleting alert rules
    # needs "Authorization: Bearer <token>". Set it whenever the dashboard is
    # reachable by anyone other than you.
    admin_token: str = os.getenv("LOGSCOPE_ADMIN_TOKEN", "")

    # Ingest API keys. With no active ingest keys the ingest API is open (the
    # local default); the first key created in the dashboard locks it. Set this
    # to true to keep ingest locked even when no keys exist yet.
    require_ingest_key: bool = os.getenv("REQUIRE_INGEST_KEY", "").strip().lower() in ("1", "true", "yes")
    # Key the agent sends with every batch (an ingest key from the dashboard).
    api_key: str = os.getenv("LOGSCOPE_API_KEY", "")
    # How often services re-read the list of active keys from Postgres, so a
    # revoked key stops working within this many seconds.
    key_cache_seconds: float = float(os.getenv("KEY_CACHE_SECONDS", "5"))

    # Limits for senders without a key, while ingest is open (no ingest keys
    # yet). 0 means no limit. Per-key limits are set in the dashboard.
    open_rate_limit: int = int(os.getenv("OPEN_INGEST_RATE_LIMIT", "0"))  # lines/second
    open_daily_quota: int = int(os.getenv("OPEN_INGEST_DAILY_QUOTA", "0"))  # lines/UTC day

    # Retention: delete logs older than this many days (whole day partitions
    # are dropped). 0 keeps logs forever, which is the safe default for an
    # upgrade. A value saved from the dashboard's Storage panel wins over this.
    retention_days: int = int(os.getenv("RETENTION_DAYS", "0"))
    # How often the indexer creates upcoming partitions and enforces retention.
    maintenance_interval_seconds: int = int(os.getenv("MAINTENANCE_INTERVAL_SECONDS", "600"))

    # Agent: where it remembers how far it has shipped each file, so a restart
    # resumes instead of skipping or re-sending lines.
    agent_state_file: str = os.getenv("AGENT_STATE_FILE", "logs/.agent-offsets.json")


cfg = Config()
