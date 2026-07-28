"""Simulates a real service emitting structured JSON logs to a file (one NDJSON
line per event), the way an app would. The agent tails these files. Baseline
traffic is mostly info/debug with a small error rate; the spike tool
(scripts/spike.py) drives the demo alert."""
from __future__ import annotations

import os
import random
import secrets
import signal
import time
from datetime import datetime, timezone

from .model import LogLine

MESSAGES = {
    "info": ["request completed", "user logged in", "cache hit", "job finished",
             "payment captured", "order placed"],
    "debug": ["cache lookup", "acquired connection", "parsed request body", "scheduling task"],
    "warn": ["slow query detected", "retrying upstream call", "cache miss", "rate limit near"],
    "error": ["database connection refused", "upstream 500", "null pointer dereference",
              "payment declined", "timeout calling service"],
}


def _gen(service: str, error_rate: float) -> LogLine:
    r = random.random()
    if r < error_rate:
        level = "error"
    elif r < error_rate + 0.15:
        level = "warn"
    elif r < error_rate + 0.45:
        level = "debug"
    else:
        level = "info"
    return LogLine(
        time=datetime.now(timezone.utc),
        service=service,
        level=level,
        message=random.choice(MESSAGES[level]),
        trace_id=secrets.token_hex(8),
        fields={"latency_ms": str(random.randint(1, 500)),
                "status": "500" if level == "error" else "200"},
    )


def run(service: str, path: str, rate_per_sec: float = 5.0, error_rate: float = 0.03) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    interval = 1.0 / rate_per_sec
    running = True

    def stop(*_):
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    print(f"sample service {service!r} -> {path} ({rate_per_sec}/s, err {error_rate:.0%})", flush=True)
    with open(path, "a") as f:
        while running:
            f.write(_gen(service, error_rate).to_json() + "\n")
            f.flush()
            time.sleep(interval)


if __name__ == "__main__":
    import sys

    svc = sys.argv[1] if len(sys.argv) > 1 else "api"
    run(svc, f"logs/{svc}.log")
