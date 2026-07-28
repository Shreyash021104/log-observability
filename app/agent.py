"""A lightweight log shipper (a tiny Fluent Bit): tails one or more NDJSON log
files, batches new lines, and POSTs them to the ingest API. It follows files as
they grow (polling for appended bytes) and flushes on either a batch-size or a
time interval, whichever comes first."""
from __future__ import annotations

import os
import signal
import threading
import time
from queue import Empty, Queue

import httpx


def _tail(path: str, out: Queue, stop: threading.Event) -> None:
    """Follow a file from its current end, emitting each newly appended line."""
    offset = os.path.getsize(path) if os.path.exists(path) else 0
    while not stop.is_set():
        try:
            with open(path, "r") as f:
                f.seek(0, os.SEEK_END)
                if f.tell() < offset:  # truncated / rotated
                    offset = 0
                f.seek(offset)
                for line in f:
                    line = line.strip()
                    if line:
                        out.put(line)
                offset = f.tell()
        except FileNotFoundError:
            pass
        time.sleep(0.3)  # poll interval


def run(files: list[str], ingest_url: str, batch_size: int = 100, flush_every: float = 1.0) -> None:
    q: Queue = Queue(maxsize=5000)
    stop = threading.Event()
    for path in files:
        threading.Thread(target=_tail, args=(path, q, stop), daemon=True).start()

    def handle(*_):
        stop.set()

    signal.signal(signal.SIGINT, handle)
    signal.signal(signal.SIGTERM, handle)

    print(f"agent tailing {files} -> {ingest_url}", flush=True)
    client = httpx.Client(timeout=5)
    buf: list[str] = []
    last_flush = time.time()

    def flush():
        nonlocal buf, last_flush
        if buf:
            try:
                client.post(ingest_url, content="\n".join(buf).encode(),
                            headers={"Content-Type": "application/x-ndjson"})
            except Exception as e:  # noqa: BLE001
                print(f"agent post error: {e}", flush=True)
            buf = []
        last_flush = time.time()

    while not stop.is_set():
        try:
            buf.append(q.get(timeout=0.2))
            if len(buf) >= batch_size:
                flush()
        except Empty:
            pass
        if time.time() - last_flush >= flush_every:
            flush()
    flush()
    client.close()
