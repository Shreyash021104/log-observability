"""Single entrypoint for every pipeline component:

    python -m app ingest       # HTTP ingest API      (Redis Stream producer)
    python -m app indexer      # stream -> Postgres    (consumer group)
    python -m app alerter      # scheduled error-rate alerts
    python -m app dashboard    # web UI + JSON APIs
    python -m app sample NAME [rate] [error_rate]   # a fake service: rate requests/s, 2-3 log lines each
    python -m app agent [files...]                  # tail files -> ingest API
"""
from __future__ import annotations

import sys

from .config import cfg


def main() -> None:
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    cmd = sys.argv[1]

    if cmd == "ingest":
        import uvicorn
        uvicorn.run("app.ingest:app", host=cfg.ingest_host, port=cfg.ingest_port, log_level="warning")
    elif cmd == "dashboard":
        import uvicorn
        uvicorn.run("app.dashboard:app", host=cfg.dashboard_host, port=cfg.dashboard_port, log_level="warning")
    elif cmd == "indexer":
        from .indexer import run
        run()
    elif cmd == "alerter":
        from .alerter import run
        run()
    elif cmd == "sample":
        from .sample import run
        name = sys.argv[2] if len(sys.argv) > 2 else "api"
        rate = float(sys.argv[3]) if len(sys.argv) > 3 else 5.0
        err = float(sys.argv[4]) if len(sys.argv) > 4 else 0.03
        run(name, f"logs/{name}.log", rate_per_sec=rate, error_rate=err)
    elif cmd == "agent":
        from .agent import run
        files = sys.argv[2:] or ["logs/api.log", "logs/worker.log", "logs/auth.log"]
        run(files, cfg.ingest_url)
    else:
        print(f"unknown command: {cmd}")
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
