"""Run the whole pipeline locally with one command: ingest API, indexer,
alerter, dashboard, three sample services, and the log agent. Ctrl+C stops all.

    python scripts/devrun.py
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable

COMPONENTS = [
    ["-m", "app", "ingest"],
    ["-m", "app", "indexer"],
    ["-m", "app", "alerter"],
    ["-m", "app", "dashboard"],
    ["-m", "app", "sample", "api", "6", "0.04"],
    ["-m", "app", "sample", "worker", "3", "0.02"],
    ["-m", "app", "sample", "auth", "2", "0.05"],
    ["-m", "app", "agent"],
]


def main() -> None:
    os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
    procs: list[subprocess.Popen] = []
    print("starting pipeline… (Ctrl+C to stop)\n  dashboard → http://localhost:8080\n")
    for args in COMPONENTS:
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
