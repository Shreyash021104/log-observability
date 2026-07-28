"""Create the application database (if missing) and apply the schema + full-text
indexes. Idempotent — safe to run repeatedly."""
from __future__ import annotations

import os
import sys
from urllib.parse import urlparse

import psycopg

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.config import cfg  # noqa: E402
from app.db import Store  # noqa: E402


def ensure_database(database_url: str) -> None:
    url = urlparse(database_url.replace("postgres://", "postgresql://", 1))
    dbname = url.path.lstrip("/") or "logpipe"
    admin = url._replace(path="/postgres").geturl()
    with psycopg.connect(admin, autocommit=True) as conn:
        exists = conn.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s", (dbname,)
        ).fetchone()
        if not exists:
            conn.execute(f'CREATE DATABASE "{dbname}"')
            print(f"created database {dbname}")
        else:
            print(f"database {dbname} already exists")


def main() -> None:
    ensure_database(cfg.database_url)
    store = Store(cfg.database_url)
    store.migrate()
    store.close()
    print("schema + full-text indexes applied")


if __name__ == "__main__":
    main()
