"""Live tail: the Tailer follows new logs by id with the explorer's filters,
never repeats or misses a line, skips in the open when too much matches, and
the /api/tail stream, its read-key lock and the terminal client work end to end."""
import io
import time
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

import app.dashboard as dash
from app.config import cfg
from app.db import Store
from app.model import LogLine
from app.tail import Tailer, format_line, iter_sse, parse_tail_args, run_tail, sse, tail_params


@pytest.fixture
def store():
    s = Store(cfg.database_url)
    s.migrate()
    s._services = []
    yield s
    with s.pool.connection() as c:
        for svc in s._services:
            c.execute("DELETE FROM logs WHERE service = %s", (svc,))
    s.close()


@pytest.fixture
def client(store, monkeypatch):
    monkeypatch.setattr(dash, "ADMIN_TOKEN", "")
    monkeypatch.setattr(dash, "TAIL_POLL_SECONDS", 0.05)
    with TestClient(dash.app) as c:
        yield c


def _svc(store, name="tail"):
    svc = f"{name}-{uuid.uuid4().hex[:8]}"
    store._services.append(svc)
    return svc


def _line(svc, msg, level="info", fields=None, ts=None):
    return LogLine(time=ts or datetime.now(timezone.utc), service=svc, level=level,
                   message=msg, fields=fields or {})


def _filters(svc, **kw):
    f = {"query": "", "service": svc, "level": "", "trace_id": "", "fields": {}, "exclude": {}}
    f.update(kw)
    return f


# ---- Tailer -----------------------------------------------------------------

def test_backlog_then_only_new_lines_in_order(store):
    svc = _svc(store)
    store.insert_batch([_line(svc, f"old {i}") for i in range(5)])
    t = Tailer(store, _filters(svc))
    first = t.start(backlog=3)
    assert [r["message"] for r in first] == ["old 2", "old 3", "old 4"]
    assert t.poll() == ([], 0)
    store.insert_batch([_line(svc, "new a"), _line(svc, "new b")])
    rows, skipped = t.poll()
    assert [r["message"] for r in rows] == ["new a", "new b"] and skipped == 0
    assert t.poll() == ([], 0)          # never repeated


def test_filters_match_the_explorer(store):
    svc = _svc(store)
    t = Tailer(store, _filters(svc, query="timeout", level="error", fields={"region": "eu"},
                               exclude={"route": "/health"}))
    t.start(backlog=0)
    store.insert_batch([
        _line(svc, "upstream timeout", "error", {"region": "eu"}),
        _line(svc, "upstream timeout", "error", {"region": "us"}),
        _line(svc, "upstream timeout", "info", {"region": "eu"}),
        _line(svc, "all good", "error", {"region": "eu"}),
        _line(svc, "upstream timeout", "error", {"region": "eu", "route": "/health"}),
        _line(_svc(store, "other"), "upstream timeout", "error", {"region": "eu"}),
    ])
    rows, _ = t.poll()
    assert len(rows) == 1 and rows[0]["fields"] == {"region": "eu"}


def test_late_line_with_old_timestamp_is_still_tailed(store):
    svc = _svc(store)
    t = Tailer(store, _filters(svc))
    t.start(backlog=0)
    old = datetime.now(timezone.utc) - timedelta(hours=6)
    store.insert_batch([_line(svc, "caught up after an outage", ts=old)])
    rows, _ = t.poll()
    assert [r["message"] for r in rows] == ["caught up after an outage"]


def test_a_line_that_commits_late_with_a_smaller_id_is_not_missed(store):
    """Simulate a transaction that took an id, then committed after a later
    one was already sent: the look-back window catches it exactly once."""
    svc = _svc(store)
    t = Tailer(store, _filters(svc))
    t.start(backlog=0)
    with store.pool.connection() as slow:
        slow.execute("INSERT INTO logs (ts, service, level, message, fields) VALUES (now(), %s, 'info', 'slow', '{}')",
                     (svc,))
        store.insert_batch([_line(svc, "fast")])          # larger id, committed first
        rows, _ = t.poll()
        assert [r["message"] for r in rows] == ["fast"]
    # the slow transaction commits when the block exits
    rows, _ = t.poll()
    assert [r["message"] for r in rows] == ["slow"]
    assert t.poll() == ([], 0)


def test_too_many_lines_are_skipped_in_the_open(store):
    svc = _svc(store)
    t = Tailer(store, _filters(svc), max_per_poll=10)
    t.start(backlog=0)
    store.insert_batch([_line(svc, f"flood {i}") for i in range(25)])
    rows, skipped = t.poll()
    assert skipped == 15 and len(rows) == 10
    assert rows[-1]["message"] == "flood 24"           # the newest lines are the ones shown
    assert t.poll() == ([], 0)                         # skipped lines are not sent later


def test_far_behind_jumps_to_newest(store):
    svc = _svc(store)
    t = Tailer(store, _filters(svc), max_per_poll=5, lookback=0, fetch_cap=20)
    t.start(backlog=0)
    store.insert_batch([_line(svc, f"x {i}") for i in range(50)])
    rows, skipped = t.poll()
    assert len(rows) == 5 and skipped >= 45 and t.last_skip_approx
    assert t.cursor == store.max_log_id()
    assert t.poll() == ([], 0)


def test_resume_after_cursor_has_no_gap_and_no_repeat(store):
    svc = _svc(store)
    t = Tailer(store, _filters(svc))
    t.start(backlog=0)
    store.insert_batch([_line(svc, "a")])
    t.poll()
    cursor = t.cursor
    store.insert_batch([_line(svc, "b"), _line(svc, "c")])   # arrive while disconnected
    t2 = Tailer(store, _filters(svc))
    assert t2.start(backlog=50, after=cursor) == []
    rows, _ = t2.poll()
    assert [r["message"] for r in rows] == ["b", "c"]


# ---- SSE helpers and the terminal client ---------------------------------------

def test_sse_round_trip_ignores_keepalives():
    text = sse("hello", {"cursor": 1}) + ": keepalive\n\n" + sse("logs", {"cursor": 2, "logs": [{"m": "a\nb"}]})
    assert list(iter_sse(io.StringIO(text))) == [("hello", {"cursor": 1}),
                                                 ("logs", {"cursor": 2, "logs": [{"m": "a\nb"}]})]


def test_cli_args(monkeypatch):
    o = parse_tail_args(["payment", "declined", "-s", "checkout", "-l", "error", "-f", "region=eu",
                         "-x", "route=/health", "-n", "5", "--json"])
    assert o["q"] == "payment declined" and o["service"] == "checkout" and o["json"]
    assert tail_params(o, None)[-1] == ("backlog", "5")
    assert ("field", "region=eu") in tail_params(o, 7) and tail_params(o, 7)[-1] == ("after", "7")
    for bad in (["-f", "region"], ["-l", "fatal"], ["--nope"], ["-s"]):
        with pytest.raises(ValueError):
            parse_tail_args(bad)
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    line = format_line({"time": "2026-12-17T10:00:01.234000+00:00", "service": "api", "level": "warn",
                        "message": "slow"}, color=False)
    assert line == "10:00:01.234 api WARN  slow"
    # nginx-style timestamps have no fraction: still aligned
    assert format_line({"time": "2026-12-17T10:00:02+00:00", "service": "web", "level": "info",
                        "message": "GET /"}, color=False).startswith("10:00:02.000 web INFO ")


# ---- /api/tail ----------------------------------------------------------------

def _events(client, params):
    with client.stream("GET", "/api/tail", params=params) as r:
        assert r.status_code == 200, r.read()
        assert r.headers["content-type"].startswith("text/event-stream")
        assert r.headers["x-accel-buffering"] == "no"
        return list(iter_sse(r.iter_lines()))


def test_tail_endpoint_streams_backlog_and_ends(client, store):
    svc = _svc(store)
    store.insert_batch([_line(svc, "before 1"), _line(svc, "before 2", "error")])
    ev = _events(client, [("service", svc), ("level", "error"), ("backlog", "10"), ("max_seconds", "0.3")])
    kinds = [e for e, _ in ev]
    assert kinds[0] == "hello" and kinds[-1] == "end"
    logs = [l["message"] for e, d in ev if e == "logs" for l in d["logs"]]
    assert logs == ["before 2"]


def test_tail_endpoint_resumes_from_cursor(client, store):
    svc = _svc(store)
    store.insert_batch([_line(svc, "seen")])
    hello = _events(client, [("service", svc), ("backlog", "0"), ("max_seconds", "0")])[0][1]
    store.insert_batch([_line(svc, "missed while away")])
    ev = _events(client, [("service", svc), ("after", str(hello["cursor"])), ("max_seconds", "0.3")])
    logs = [l["message"] for e, d in ev if e == "logs" for l in d["logs"]]
    assert logs == ["missed while away"]


def test_tail_endpoint_validates(client):
    assert client.get("/api/tail", params={"level": "fatal"}).status_code == 422
    assert client.get("/api/tail", params={"field": "nokey"}).status_code == 422
    assert client.get("/api/tail", params={"after": "-1"}).status_code == 422


def test_tail_endpoint_caps_open_streams(client, monkeypatch):
    monkeypatch.setattr(dash, "_tails_open", dash.TAIL_MAX_STREAMS)
    r = client.get("/api/tail", params={"max_seconds": "0"})
    assert r.status_code == 429 and r.headers["retry-after"] == "10"


def test_cli_prints_lines_from_a_live_stream(store):
    svc = _svc(store)
    store.insert_batch([_line(svc, "hello from the terminal", "error")])
    body = sse("hello", {"cursor": 1}) + sse("logs", {"cursor": 2, "logs": [
        {"id": 2, "time": "2026-12-17T10:00:00.000000+00:00", "service": svc, "level": "error",
         "message": "hello from the terminal", "trace_id": "", "fields": {}}]}) + sse("end", {"cursor": 2})
    seen = []

    def handler(request):
        seen.append(dict(request.url.params))
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    out = io.StringIO()
    opts = parse_tail_args(["-s", svc, "--url", "http://logscope.test"])
    code = run_tail(opts, out=out, client=httpx.Client(transport=httpx.MockTransport(handler)), max_reconnects=1)
    assert code == 0
    assert "hello from the terminal" in out.getvalue()
    assert seen[0]["backlog"] == "10" and seen[1]["after"] == "2"    # the reconnect resumes from the cursor
