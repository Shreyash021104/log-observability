"""A lightweight log shipper (a tiny Fluent Bit): tails one or more NDJSON log
files, batches new lines, and POSTs them to the ingest API.

Delivery guarantees (the same at-least-once promise the rest of the pipeline
makes):

* A batch is only dropped from memory after the ingest API accepted it. If the
  API is down or returns 5xx, the agent keeps the batch and retries with
  exponential backoff (capped), instead of throwing it away.
* While it retries, the agent stops reading new lines. The bounded queue fills
  up, the tail threads block, and the unread lines simply stay in the log file
  on disk. The file is the spool; memory use stays flat during a long outage.
* How far each file has been shipped is saved to a small JSON state file after
  every accepted batch. On restart the agent resumes from that offset, so lines
  written while it was down are shipped instead of skipped.
* Only complete lines (ending in a newline) are read, so a line the app is
  still writing is never shipped half-done.
* If a file is rotated (new inode) or truncated, the agent starts it from the
  beginning.
* An auth failure (401/403: missing, wrong or revoked API key) is a config
  problem, not a bad batch, so the agent holds the lines and keeps retrying
  until a valid key is set, instead of skipping them.
"""
from __future__ import annotations

import json
import os
import signal
import threading
import time
from dataclasses import dataclass
from queue import Empty, Queue
from typing import Callable, Optional

import httpx

POLL_SECONDS = 0.3
MAX_BACKOFF_SECONDS = 30.0


@dataclass
class Item:
    path: str
    line: str
    inode: int
    end_offset: int  # byte offset just past this line


class OffsetStore:
    """Remembers, per file, the inode and byte offset that has been shipped."""

    def __init__(self, path: str):
        self.path = path
        self._data: dict[str, dict] = {}
        try:
            with open(path) as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                self._data = loaded
        except (FileNotFoundError, ValueError):
            pass

    def get(self, file: str) -> Optional[dict]:
        return self._data.get(os.path.abspath(file))

    def commit(self, items: list[Item]) -> None:
        if not items:
            return
        for it in items:
            key = os.path.abspath(it.path)
            cur = self._data.get(key)
            if cur is None or cur.get("inode") != it.inode or it.end_offset > cur.get("offset", 0):
                self._data[key] = {"inode": it.inode, "offset": it.end_offset}
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self._data, f)
        os.replace(tmp, self.path)  # atomic: a crash never leaves half a file


def start_position(path: str, offsets: OffsetStore) -> tuple[int, int]:
    """Where to start tailing `path`: (inode, offset).

    Saved offset for the same inode -> resume there. File unknown -> start at
    its current end (don't flood the pipeline with old history on first run).
    File rotated since we last saw it -> start at 0."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return 0, 0
    saved = offsets.get(path)
    if saved is None:
        return st.st_ino, st.st_size
    if saved.get("inode") == st.st_ino and saved.get("offset", 0) <= st.st_size:
        return st.st_ino, int(saved["offset"])
    return st.st_ino, 0


def read_new_lines(path: str, inode: int, offset: int) -> tuple[int, int, list[Item]]:
    """Read complete lines appended since `offset`. Returns the (inode, offset)
    to continue from and the lines found. Handles rotation and truncation."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return inode, offset, []
    if st.st_ino != inode:  # rotated: a new file took the name
        inode, offset = st.st_ino, 0
    elif st.st_size < offset:  # truncated in place
        offset = 0
    items: list[Item] = []
    with open(path, "rb") as f:
        f.seek(offset)
        while True:
            raw = f.readline()
            if not raw or not raw.endswith(b"\n"):
                break  # nothing more, or a partial line still being written
            offset += len(raw)
            line = raw.strip().decode("utf-8", errors="replace")
            if line:
                items.append(Item(path, line, inode, offset))
    return inode, offset, items


def _tail(path: str, out: Queue, stop: threading.Event, offsets: OffsetStore) -> None:
    inode, offset = start_position(path, offsets)
    while not stop.is_set():
        inode, offset, items = read_new_lines(path, inode, offset)
        for it in items:
            while not stop.is_set():
                try:
                    out.put(it, timeout=0.5)  # blocks while the shipper is backed up
                    break
                except Exception:  # noqa: BLE001 - queue.Full; retry until stop
                    continue
        time.sleep(POLL_SECONDS)


class Shipper:
    """Batches lines and delivers them. `post` is injectable for tests; it
    returns an HTTP status code or raises on a network error."""

    def __init__(self, post: Callable[[bytes], int], offsets: OffsetStore,
                 batch_size: int = 100, sleep: Callable[[float], None] = time.sleep):
        self.post = post
        self.offsets = offsets
        self.batch_size = batch_size
        self.sleep = sleep
        self.buf: list[Item] = []
        self.backoff = 0.0
        self.shipped = 0
        self.dropped = 0

    def add(self, item: Item) -> None:
        self.buf.append(item)

    @property
    def full(self) -> bool:
        return len(self.buf) >= self.batch_size

    def flush(self) -> bool:
        """Try to deliver the buffer once. Returns True if the buffer is now
        empty. On failure the buffer is kept and the backoff grows."""
        if not self.buf:
            return True
        batch = self.buf[: self.batch_size * 10]
        body = "\n".join(it.line for it in batch).encode()
        try:
            status = self.post(body)
        except Exception as e:  # noqa: BLE001 - network error: keep and retry
            print(f"agent: ingest unreachable ({type(e).__name__}); "
                  f"holding {len(self.buf)} lines, retrying", flush=True)
            self._fail()
            return False
        if status in (401, 403):
            print(f"agent: ingest refused the API key ({status}); holding {len(self.buf)} lines. "
                  "Set LOGSCOPE_API_KEY to an active ingest key.", flush=True)
            self._fail()
            return False
        if status >= 500 or status == 429:
            print(f"agent: ingest returned {status}; holding {len(self.buf)} lines, retrying", flush=True)
            self._fail()
            return False
        if status >= 400:
            # The server read the batch and rejected every line: retrying the
            # same bytes can never succeed, so skip past them loudly.
            print(f"agent: ingest rejected {len(batch)} lines ({status}); skipping them", flush=True)
            self.dropped += len(batch)
        else:
            self.shipped += len(batch)
        self.offsets.commit(batch)
        self.buf = self.buf[len(batch):]
        self.backoff = 0.0
        return not self.buf

    def _fail(self) -> None:
        self.backoff = min(MAX_BACKOFF_SECONDS, max(0.5, self.backoff * 2))

    def wait_backoff(self, stop: threading.Event) -> None:
        end = time.time() + self.backoff
        while not stop.is_set() and time.time() < end:
            self.sleep(min(0.2, max(0.0, end - time.time())))


def request_headers(api_key: str = "") -> dict:
    headers = {"Content-Type": "application/x-ndjson"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def run(files: list[str], ingest_url: str, batch_size: int = 100, flush_every: float = 1.0,
        state_file: Optional[str] = None, api_key: Optional[str] = None) -> None:
    from .config import cfg

    headers = request_headers(cfg.api_key if api_key is None else api_key)
    offsets = OffsetStore(state_file or cfg.agent_state_file)
    q: Queue = Queue(maxsize=5000)
    stop = threading.Event()
    for path in files:
        threading.Thread(target=_tail, args=(path, q, stop, offsets), daemon=True).start()

    def handle(*_):
        stop.set()

    signal.signal(signal.SIGINT, handle)
    signal.signal(signal.SIGTERM, handle)

    print(f"agent tailing {files} -> {ingest_url} (offsets in {offsets.path}, "
          f"api key {'set' if 'Authorization' in headers else 'not set'})", flush=True)
    client = httpx.Client(timeout=5)

    def post(body: bytes) -> int:
        return client.post(ingest_url, content=body, headers=headers).status_code

    shipper = Shipper(post, offsets, batch_size=batch_size)
    last_flush = time.time()
    while not stop.is_set():
        if shipper.backoff:
            # Delivery is failing: don't read more, just retry after a pause.
            shipper.wait_backoff(stop)
            shipper.flush()
            last_flush = time.time()
            continue
        try:
            shipper.add(q.get(timeout=0.2))
        except Empty:
            pass
        if shipper.full or time.time() - last_flush >= flush_every:
            shipper.flush()
            last_flush = time.time()
    # Best effort on shutdown; anything not delivered is re-read on restart
    # because its offset was never committed.
    shipper.flush()
    client.close()
