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


cfg = Config()
