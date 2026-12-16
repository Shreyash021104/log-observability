"""Simulates a real service emitting logs. The default writes structured JSON to a file (one NDJSON
line per event), the way an app would; `nginx` writes access-log lines and
`python` writes plain-text Python logging output with tracebacks, to show the
agent's parsers. The agent tails these files. Baseline
traffic is mostly info/debug with a small error rate; the spike tool
(scripts/spike.py) drives the demo alert."""
from __future__ import annotations

import os
import random
import secrets
import signal
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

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


# What one request looks like: a few lines that share a trace ID, so the
# dashboard's Trace tab has something real to show.
STEPS = {
    "info": ["request received", "{msg}", "request completed"],
    "debug": ["request received", "{msg}"],
    "warn": ["request received", "{msg}", "request completed"],
    "error": ["request received", "{msg}", "request failed"],
}


def request_lines(service: str, error_rate: float) -> list[LogLine]:
    """One simulated request: 2 to 3 lines with one trace ID, a request ID
    and a few milliseconds between them. The last line carries the status."""
    main = _gen(service, error_rate)
    trace = main.trace_id
    start = main.time
    req = f"req-{secrets.token_hex(3)}"
    out = []
    steps = STEPS[main.level]
    at = start
    for i, step in enumerate(steps):
        if i:
            at += timedelta(milliseconds=random.randint(2, 40))
        is_main = step == "{msg}"
        is_last = i == len(steps) - 1
        fields = {"request_id": req}
        if is_main or is_last:
            fields.update(main.fields)
        out.append(LogLine(
            time=at,
            service=service,
            level=main.level if is_main or (is_last and main.level == "error") else "info",
            message=main.message if is_main else step,
            trace_id=trace,
            fields=fields,
        ))
    return out


PATHS = ["/", "/api/orders", "/api/orders/42", "/api/checkout", "/static/app.js", "/login"]
AGENTS = ["Mozilla/5.0 (X11; Linux x86_64)", "curl/8.5.0", "kube-probe/1.31"]


def nginx_line(error_rate: float, now: Optional[datetime] = None) -> str:
    """One nginx "combined" access log line, the default nginx format."""
    now = now or datetime.now(timezone.utc)
    r = random.random()
    status = random.choice([500, 502, 504]) if r < error_rate else (
        random.choice([404, 401, 429]) if r < error_rate + 0.08 else random.choice([200, 200, 200, 201, 304]))
    method = "POST" if random.random() < 0.2 else "GET"
    ip = f"203.0.113.{random.randint(1, 254)}"
    return (f'{ip} - - [{now.strftime("%d/%b/%Y:%H:%M:%S %z")}] "{method} {random.choice(PATHS)} HTTP/1.1" '
            f'{status} {random.randint(0, 9000)} "-" "{random.choice(AGENTS)}"')


def python_lines(service: str, error_rate: float, now: Optional[datetime] = None) -> list[str]:
    """Plain-text lines in Python's common logging format. An error comes with
    a traceback spread over several lines, like logger.exception() writes."""
    now = now or datetime.now(timezone.utc)
    stamp = now.strftime("%Y-%m-%d %H:%M:%S,") + f"{now.microsecond // 1000:03d}"
    inv = f"inv_{random.randint(1000, 9999)}"
    if random.random() < error_rate:
        return [
            f"{stamp} ERROR {service}.worker: charge failed for {inv}",
            "Traceback (most recent call last):",
            f'  File "/app/{service}/worker.py", line 88, in charge',
            "    resp = gateway.charge(invoice)",
            f'  File "/app/{service}/gateway.py", line 31, in charge',
            '    raise TimeoutError("gateway did not answer in 5s")',
            "TimeoutError: gateway did not answer in 5s",
        ]
    if random.random() < 0.1:
        return [f"{stamp} WARNING {service}.worker: retrying {inv} in 30s"]
    return [f"{stamp} INFO {service}.worker: charged {inv} amount={random.randint(5, 500)}.00"]


def run(service: str, path: str, rate_per_sec: float = 5.0, error_rate: float = 0.03,
        fmt: str = "json") -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    interval = 1.0 / rate_per_sec
    running = True

    def stop(*_):
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    print(f"sample service {service!r} -> {path} ({rate_per_sec} requests/s, {fmt}, err {error_rate:.0%})", flush=True)
    with open(path, "a") as f:
        while running:
            if fmt == "nginx":
                f.write(nginx_line(error_rate) + "\n")
            elif fmt == "python":
                f.write("\n".join(python_lines(service, error_rate)) + "\n")
            else:
                for line in request_lines(service, error_rate):
                    f.write(line.to_json() + "\n")
            f.flush()
            time.sleep(interval)


if __name__ == "__main__":
    import sys

    svc = sys.argv[1] if len(sys.argv) > 1 else "api"
    run(svc, f"logs/{svc}.log")
