"""Deliberately spike error logs to trip the alert worker — for the demo.

    python scripts/spike.py [count]

Sends `count` error-level logs through the ingest API (default 60), which flow
through the buffer and indexer just like real logs, pushing the 5-minute error
count past the threshold so the alerter fires.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.agent import request_headers  # noqa: E402
from app.config import cfg  # noqa: E402
from app.model import LogLine  # noqa: E402


def main() -> None:
    count = int(sys.argv[1]) if len(sys.argv) > 1 else 60
    lines = [
        LogLine(
            time=datetime.now(timezone.utc),
            service="checkout",
            level="error",
            message="payment gateway timeout during spike",
            fields={"status": "500", "incident": "demo-spike"},
        ).to_json()
        for _ in range(count)
    ]
    resp = httpx.post(
        cfg.ingest_url,
        content="\n".join(lines).encode(),
        headers=request_headers(cfg.api_key),  # LOGSCOPE_API_KEY, if ingest is locked
        timeout=10,
    )
    print(f"sent {count} error logs -> {cfg.ingest_url} ({resp.status_code})")
    print("watch the alerter output / dashboard error rate spike")


if __name__ == "__main__":
    main()
