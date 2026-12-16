"""Run the whole pipeline locally with one command: ingest API, indexer,
alerter, dashboard, five sample services (JSON, nginx and Python text logs), and the log agent. Ctrl+C stops all.

    python scripts/devrun.py          # everything
    python scripts/devrun.py --demo   # only the sample services + agent
                                      # (used by docker compose, where the
                                      # pipeline runs in its own containers)
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable

PIPELINE = [
    ["-m", "app", "ingest"],
    ["-m", "app", "indexer"],
    ["-m", "app", "alerter"],
    ["-m", "app", "dashboard"],
]
DEMO = [
    ["-m", "app", "sample", "api", "6", "0.04"],
    ["-m", "app", "sample", "worker", "3", "0.02"],
    ["-m", "app", "sample", "auth", "2", "0.05"],
    ["-m", "app", "sample", "web", "4", "0.03", "nginx"],      # plain-text access log
    ["-m", "app", "sample", "billing", "1", "0.08", "python"],  # Python logging + tracebacks
    ["-m", "app", "agent"],
]


def main() -> None:
    os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
    demo_only = "--demo" in sys.argv[1:]
    components = DEMO if demo_only else PIPELINE + DEMO
    procs: list[subprocess.Popen] = []
    if demo_only:
        print("starting sample services + agent", flush=True)
    else:
        print("starting pipeline… (Ctrl+C to stop)\n  dashboard → http://localhost:8080\n")
    for args in components:
        procs.append(subprocess.Popen([PY, *args], cwd=ROOT))
        time.sleep(0.6)  # let ingest bind before the agent starts posting

    def shutdown(*_):
        print("\nstopping…")
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
        sys.exit(0)

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    for p in procs:
        p.wait()


if __name__ == "__main__":
    main()
