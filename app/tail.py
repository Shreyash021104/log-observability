"""Live tail: follow new logs that match a search as they are indexed.

Server side, `Tailer` remembers the newest log id it has sent (the cursor) and
asks Postgres every second for matching logs with a larger id. Ids come from
one sequence in insert order, so this sees every new line, including lines
whose own timestamp is old (an agent catching up after an outage).

Ids are handed out when a row is inserted but become visible when its
transaction commits, so a smaller id can appear just after a larger one. To
never miss such a line, each poll looks back LOOKBACK ids behind the cursor and
skips ids it has already sent. With the single indexer (one transaction per
batch, batches in order) this never happens; the look-back is the safety net.

When more lines match than a person can read, a poll sends only the newest
MAX_PER_POLL and reports how many it skipped, instead of falling further and
further behind. CloudWatch Live Tail samples above 500 events a second and
Datadog Live Tail samples too; we skip in the open and say how many.

The same module holds a small Server-Sent Events reader and the
`python -m app tail` terminal client.
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Iterable, Iterator, Optional

LOOKBACK = 1000        # ids behind the cursor re-checked on every poll
MAX_PER_POLL = 500     # lines sent per poll at most; the rest are counted as skipped
FETCH_CAP = 5000       # rows read per poll at most
BACKLOG_MAX = 200      # most recent lines sent when a tail starts


class Tailer:
    """Follows one search. Not thread-safe; one per open tail."""

    def __init__(self, store, filters: dict, max_per_poll: int = MAX_PER_POLL,
                 lookback: int = LOOKBACK, fetch_cap: int = FETCH_CAP):
        self.store = store
        self.filters = filters      # query, service, level, trace_id, fields, exclude
        self.max_per_poll = max_per_poll
        self.lookback = lookback
        self.fetch_cap = fetch_cap
        self.cursor = 0
        self.seen: set[int] = set()
        self.sent = 0
        self.skipped = 0
        self.last_skip_approx = False

    def start(self, backlog: int = 50, after: Optional[int] = None) -> list[dict]:
        """Begin following. With `after` (a cursor from an earlier stream), the
        tail resumes right after it and sends no backlog, so a reconnect has no
        gap and no repeats. Otherwise it starts at the newest log and returns up
        to `backlog` recent matching lines (last hour), oldest first."""
        self.cursor = after if after is not None and after >= 0 else self.store.max_log_id()
        # Everything at or below the cursor is history: mark the look-back
        # window as seen so the first poll does not replay it.
        low = max(0, self.cursor - self.lookback)
        self.seen = {r["id"] for r in self.store.logs_after(low, limit=self.fetch_cap, **self.filters)
                     if r["id"] <= self.cursor}
        if after is not None and after >= 0:
            return []
        backlog = max(0, min(backlog, BACKLOG_MAX))
        if not backlog:
            return []
        f = self.filters
        now = datetime.now(timezone.utc)
        rows = self.store.search(
            now - timedelta(hours=1), now + timedelta(minutes=1),
            query=f.get("query", ""), service=f.get("service", ""), level=f.get("level", ""),
            limit=backlog, trace_id=f.get("trace_id", ""), fields=f.get("fields"),
            exclude=f.get("exclude"),
        )
        rows = [r for r in rows if r["id"] <= self.cursor]
        rows.sort(key=lambda r: r["id"])
        self.sent += len(rows)
        return rows

    def poll(self) -> tuple[list[dict], int]:
        """New matching lines since the last poll (oldest first) and how many
        were skipped because there were too many to show."""
        low = max(0, self.cursor - self.lookback)
        # Already-sent ids in the look-back window are excluded in SQL, so an
        # idle tail reads index entries but sends no rows back.
        skip = [i for i in self.seen if i > low]
        fetched = self.store.logs_after(low, limit=self.fetch_cap, skip_ids=skip, **self.filters)
        new = [r for r in fetched if r["id"] not in self.seen]
        skipped = 0
        self.last_skip_approx = False
        if len(fetched) >= self.fetch_cap:
            # Far behind: jump to the newest log rather than lag forever. We
            # cannot cheaply count everything we jump over, so this is a floor.
            newest = self.store.max_log_id()
            if newest > fetched[-1]["id"]:
                skipped += newest - fetched[-1]["id"]   # ids, an upper bound on matching lines
                self.last_skip_approx = True
            self.cursor = max(self.cursor, newest)
        if fetched:
            self.cursor = max(self.cursor, fetched[-1]["id"])
        if len(new) > self.max_per_poll:
            skipped += len(new) - self.max_per_poll
            dropped = new[: len(new) - self.max_per_poll]
            new = new[len(new) - self.max_per_poll:]
            self.seen.update(r["id"] for r in dropped)
        self.seen.update(r["id"] for r in new)
        floor = self.cursor - self.lookback
        if len(self.seen) > 4 * self.lookback or (self.seen and min(self.seen) <= floor):
            self.seen = {i for i in self.seen if i > floor}
        self.sent += len(new)
        self.skipped += skipped
        return new, skipped


# ---- Server-Sent Events ---------------------------------------------------

def sse(event: str, data) -> str:
    """One SSE message. Data is JSON on a single line (JSON never contains a
    raw newline), so no `data:` continuation lines are needed."""
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


def iter_sse(lines: Iterable[str]) -> Iterator[tuple[str, object]]:
    """Parse an SSE stream into (event, decoded JSON data). Comment lines
    (keepalives) are ignored."""
    event, data = "message", []
    for line in lines:
        line = line.rstrip("\r\n")
        if not line:
            if data:
                yield event, json.loads("\n".join(data))
            event, data = "message", []
        elif line.startswith(":"):
            continue
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
    if data:
        yield event, json.loads("\n".join(data))


# ---- terminal client: python -m app tail -----------------------------------

USAGE = """usage: python -m app tail [search words] [options]

Follow new logs live in the terminal, like `tail -f` across all your services.

  -s, --service NAME     only this service
  -l, --level LEVEL      only this level (debug, info, warn, error)
  -f, --field K=V        only logs whose field K is V (repeatable)
  -x, --exclude K=V      hide logs whose field K is V (repeatable)
  -t, --trace ID         only this trace
  -n, --lines N          recent lines to show first (default 10, max 200)
      --json             print each log as one JSON line (for jq)
      --url URL          dashboard address (default $LOGSCOPE_URL or http://127.0.0.1:8080)
      --key KEY          read API key (default $LOGSCOPE_READ_KEY)

examples:
  python -m app tail --level error
  python -m app tail timeout -s checkout -f region=eu
  python -m app tail --json | jq .message
"""

COLORS = {"debug": "\033[90m", "info": "\033[34m", "warn": "\033[33m", "error": "\033[31m"}


def parse_tail_args(argv: list[str]) -> dict:
    opts = {"q": [], "service": "", "level": "", "field": [], "exclude": [], "trace": "",
            "lines": 10, "json": False,
            "url": os.getenv("LOGSCOPE_URL", "http://127.0.0.1:8080"),
            "key": os.getenv("LOGSCOPE_READ_KEY", "")}
    flags = {"-s": "service", "--service": "service", "-l": "level", "--level": "level",
             "-f": "field", "--field": "field", "-x": "exclude", "--exclude": "exclude",
             "-t": "trace", "--trace": "trace", "-n": "lines", "--lines": "lines",
             "--url": "url", "--key": "key"}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-h", "--help"):
            raise ValueError(USAGE)
        if a == "--json":
            opts["json"] = True
        elif a in flags:
            if i + 1 >= len(argv):
                raise ValueError(f"{a} needs a value")
            name, val = flags[a], argv[i + 1]
            i += 1
            if name in ("field", "exclude"):
                if "=" not in val:
                    raise ValueError(f"{a} must look like key=value, got {val!r}")
                opts[name].append(val)
            elif name == "lines":
                if not val.isdigit():
                    raise ValueError("--lines must be a number")
                opts["lines"] = min(int(val), BACKLOG_MAX)
            else:
                opts[name] = val
        elif a.startswith("-"):
            raise ValueError(f"unknown option {a}")
        else:
            opts["q"].append(a)
        i += 1
    if opts["level"] and opts["level"] not in COLORS:
        raise ValueError("--level must be debug, info, warn or error")
    opts["q"] = " ".join(opts["q"])
    return opts


def tail_params(opts: dict, after: Optional[int]) -> list[tuple[str, str]]:
    p = [("q", opts["q"]), ("service", opts["service"]), ("level", opts["level"]),
         ("trace", opts["trace"])]
    p += [("field", f) for f in opts["field"]] + [("exclude", x) for x in opts["exclude"]]
    p = [(k, v) for k, v in p if v]
    p.append(("after", str(after)) if after is not None else ("backlog", str(opts["lines"])))
    return p


def format_line(log: dict, color: bool) -> str:
    try:   # local time like the dashboard; milliseconds even when the log had none
        t = datetime.fromisoformat(log["time"]).astimezone().strftime("%H:%M:%S.%f")[:-3]
    except ValueError:
        t = log["time"][11:23]
    lvl = log["level"].upper().ljust(5)
    if color:
        c = COLORS.get(log["level"], "")
        lvl = f"{c}{lvl}\033[0m"
        svc = f"\033[36m{log['service']}\033[0m"
    else:
        svc = log["service"]
    return f"{t} {svc} {lvl} {log['message']}"


def run_tail(opts: dict, out=None, client=None, max_reconnects: Optional[int] = None) -> int:
    """Stream until Ctrl+C. Reconnects with the last cursor so no line is lost
    or repeated across a dropped connection. Returns a process exit code."""
    import httpx

    out = out or sys.stdout
    color = (not opts["json"]) and out.isatty() and not os.getenv("NO_COLOR")
    headers = {"Accept": "text/event-stream"}
    if opts["key"]:
        headers["Authorization"] = f"Bearer {opts['key']}"
    own = client is None
    client = client or httpx.Client(timeout=httpx.Timeout(10.0, read=60.0))
    url = opts["url"].rstrip("/") + "/api/tail"
    after: Optional[int] = None
    failures = ends = 0
    try:
        while True:
            try:
                with client.stream("GET", url, params=tail_params(opts, after), headers=headers) as r:
                    if r.status_code in (401, 403):
                        print("tail: this LogScope needs a read API key: pass --key or set LOGSCOPE_READ_KEY",
                              file=sys.stderr)
                        return 2
                    if r.status_code == 422:
                        r.read()
                        print(f"tail: {r.json().get('detail')}", file=sys.stderr)
                        return 2
                    if r.status_code != 200:
                        raise httpx.HTTPStatusError(f"HTTP {r.status_code}", request=r.request, response=r)
                    failures = 0
                    for event, data in iter_sse(r.iter_lines()):
                        if event == "logs":
                            after = data["cursor"]
                            for log in data["logs"]:
                                print(json.dumps(log) if opts["json"] else format_line(log, color), file=out)
                            out.flush()
                        elif event == "skipped":
                            after = data["cursor"]
                            n = ("up to " if data.get("approx") else "") + str(data["count"])
                            print(f"... {n} lines skipped (too many to show; narrow the search)",
                                  file=sys.stderr)
                        elif event == "hello":
                            after = data["cursor"] if after is None else after
                        elif event == "end":
                            after = data.get("cursor", after)
                        elif event == "error":
                            print(f"tail: server: {data.get('detail')}", file=sys.stderr)
            except (httpx.TransportError, httpx.HTTPStatusError) as e:
                failures += 1
                if max_reconnects is not None and failures > max_reconnects:
                    print(f"tail: giving up: {e}", file=sys.stderr)
                    return 1
                wait = min(30, 2 ** min(failures, 5))
                print(f"tail: connection lost ({e}); reconnecting in {wait}s", file=sys.stderr)
                time.sleep(wait)
                continue
            # The server ended the stream (its hourly limit): resume from the cursor.
            ends += 1
            if max_reconnects is not None and ends > max_reconnects:
                return 0
            time.sleep(0.5)
    except KeyboardInterrupt:
        return 0
    finally:
        if own:
            client.close()
