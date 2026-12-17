"""Single entrypoint for every pipeline component:

    python -m app ingest       # HTTP ingest API      (Redis Stream producer)
    python -m app indexer      # stream -> Postgres    (consumer group)
    python -m app alerter      # scheduled error-rate alerts
    python -m app dashboard    # web UI + JSON APIs
    python -m app sample NAME [rate] [error_rate] [json|nginx|python]   # a fake service
    python -m app agent [--format F] [--service NAME] [--no-multiline] [files...]
                               # tail files -> ingest API. F: auto (default), json,
                               # docker, logfmt, nginx, syslog, text
    python -m app tail [words] [-s SERVICE] [-l LEVEL] [-f K=V] [--json]
                               # follow new logs live in the terminal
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
        fmt = sys.argv[5] if len(sys.argv) > 5 else "json"
        if fmt not in ("json", "nginx", "python"):
            print("sample format must be json, nginx or python")
            sys.exit(2)
        run(name, f"logs/{name}.log", rate_per_sec=rate, error_rate=err, fmt=fmt)
    elif cmd == "agent":
        from .agent import parse_args, run
        try:
            opts = parse_args(sys.argv[2:])
        except ValueError as e:
            print(f"agent: {e}")
            sys.exit(2)
        run(opts["files"], cfg.ingest_url, fmt=opts["fmt"], service=opts["service"],
            multiline=opts["multiline"])
    elif cmd == "tail":
        from .tail import parse_tail_args, run_tail
        try:
            opts = parse_tail_args(sys.argv[2:])
        except ValueError as e:
            print(e if str(e).startswith("usage") else f"tail: {e}")
            sys.exit(0 if str(e).startswith("usage") else 2)
        sys.exit(run_tail(opts))
    else:
        print(f"unknown command: {cmd}")
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
