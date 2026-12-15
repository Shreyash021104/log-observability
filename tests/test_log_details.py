"""The log detail drawer's backend: one log by id, the lines around it, a whole
trace across services, field filters in the explorer and in alert rules, and
that every new read endpoint is behind the read-key lock like the old ones."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import app.dashboard as dash
from app import keys as apikeys
from app.alerter import alert_text, evaluate_rules
from app.config import cfg
from app.db import Store
from app.model import LogLine
from app.sample import request_lines


@pytest.fixture
def store():
    s = Store(cfg.database_url)
    s.migrate()
    s._services, s._rules = [], []
    yield s
    with s.pool.connection() as c:
        for rid in s._rules:
            c.execute("DELETE FROM alert_events WHERE rule_id = %s", (rid,))
            c.execute("DELETE FROM alert_rules WHERE id = %s", (rid,))
        for svc in s._services:
            c.execute("DELETE FROM logs WHERE service = %s", (svc,))
    s.close()


@pytest.fixture
def client(store, monkeypatch):
    monkeypatch.setattr(dash, "ADMIN_TOKEN", "")
    with TestClient(dash.app) as c:
        yield c


def _svc(store, name="details"):
    svc = f"{name}-{uuid.uuid4().hex[:8]}"
    store._services.append(svc)
    return svc


def _trace():
    return uuid.uuid4().hex


def _search(client, svc, *extra, rng="15m"):
    return client.get("/api/search", params=[("service", svc), ("range", rng), *extra])


# ---- explorer filters ----------------------------------------------------

def test_field_filters_keep_and_hide_exact_values(client, store):
    svc = _svc(store)
    now = datetime.now(timezone.utc)
    store.insert_batch([
        LogLine(time=now, service=svc, message="a", fields={"status": "500", "region": "eu"}),
        LogLine(time=now, service=svc, message="b", fields={"status": "500", "region": "us"}),
        LogLine(time=now, service=svc, message="c", fields={"status": "200", "region": "eu"}),
        LogLine(time=now, service=svc, message="d"),
    ])
    msgs = lambda r: sorted(x["message"] for x in r.json())  # noqa: E731
    assert msgs(_search(client, svc, ("field", "status=500"))) == ["a", "b"]
    assert msgs(_search(client, svc, ("field", "status=500"), ("field", "region=eu"))) == ["a"]
    # A log without the key is kept by an exclusion.
    assert msgs(_search(client, svc, ("exclude", "status=500"))) == ["c", "d"]
    assert msgs(_search(client, svc, ("exclude", "status=500"), ("exclude", "region=eu"))) == ["d"]
    assert msgs(_search(client, svc, ("field", "region=eu"), ("exclude", "status=200"))) == ["a"]


def test_field_value_may_contain_equals_sign(client, store):
    svc = _svc(store)
    store.insert_batch([LogLine(service=svc, message="q", fields={"query": "a=b"})])
    r = _search(client, svc, ("field", "query=a=b"))
    assert [x["message"] for x in r.json()] == ["q"]


@pytest.mark.parametrize("bad", [
    [("field", "nokey")],
    [("field", "=x")],
    [("field", "k=1"), ("field", "k=2")],
    [("exclude", "oops")],
    [("field", f"k{i}=v") for i in range(11)],
    [("field", "k" * 101 + "=v")],
    [("trace", "t" * 201)],
])
def test_bad_filters_are_rejected(client, bad):
    assert client.get("/api/search", params=bad).status_code == 422


def test_trace_filter_in_explorer(client, store):
    svc = _svc(store)
    t = _trace()
    store.insert_batch([LogLine(service=svc, message="in", trace_id=t),
                        LogLine(service=svc, message="out", trace_id=_trace())])
    assert [x["message"] for x in _search(client, svc, ("trace", t)).json()] == ["in"]


# ---- one log -------------------------------------------------------------

def test_get_one_log_with_and_without_timestamp(client, store):
    svc = _svc(store)
    t = _trace()
    store.insert_batch([LogLine(service=svc, level="ERROR", message="boom", trace_id=t,
                                fields={"status": "500"})])
    row = _search(client, svc).json()[0]
    for params in ({"ts": row["time"]}, {}):
        got = client.get(f"/api/logs/{row['id']}", params=params)
        assert got.status_code == 200
        assert got.json() == {**row, "level": "error", "trace_id": t, "fields": {"status": "500"}}
    # A "Z" timestamp (what browsers produce) is accepted too.
    z = row["time"].replace("+00:00", "Z")
    assert client.get(f"/api/logs/{row['id']}", params={"ts": z}).status_code == 200


def test_missing_log_and_bad_timestamp(client):
    r = client.get("/api/logs/999999999999")
    assert r.status_code == 404 and "retention" in r.json()["detail"]
    assert client.get("/api/logs/1", params={"ts": "yesterday"}).status_code == 422
    assert client.get("/api/logs/not-a-number").status_code == 422


# ---- context ---------------------------------------------------------------

def test_context_returns_neighbours_in_order(client, store):
    svc, other = _svc(store), _svc(store, "other")
    base = datetime.now(timezone.utc) - timedelta(minutes=1)
    store.insert_batch([
        LogLine(time=base + timedelta(milliseconds=10 * i), service=svc if i % 2 == 0 else other,
                message=f"m{i}")
        for i in range(10)
    ])
    rows = {x["message"]: x for x in _search(client, svc).json()}
    anchor = rows["m4"]
    c = client.get(f"/api/logs/{anchor['id']}/context",
                   params={"ts": anchor["time"], "before": 2, "after": 2}).json()
    assert [x["message"] for x in c["before"]] == ["m0", "m2"]
    assert c["log"]["message"] == "m4"
    assert [x["message"] for x in c["after"]] == ["m6", "m8"]

    c = client.get(f"/api/logs/{anchor['id']}/context",
                   params={"ts": anchor["time"], "before": 2, "after": 3, "scope": "all"}).json()
    assert [x["message"] for x in c["before"]] == ["m2", "m3"]
    assert [x["message"] for x in c["after"]] == ["m5", "m6", "m7"]

    assert client.get(f"/api/logs/{anchor['id']}/context", params={"scope": "nope"}).status_code == 422


def test_context_breaks_timestamp_ties_by_insert_order(client, store):
    svc = _svc(store)
    now = datetime.now(timezone.utc)
    store.insert_batch([LogLine(time=now, service=svc, message=f"same{i}") for i in range(5)])
    rows = {x["message"]: x for x in _search(client, svc).json()}
    mid = rows["same2"]
    c = client.get(f"/api/logs/{mid['id']}/context", params={"ts": mid["time"]}).json()
    assert [x["message"] for x in c["before"]] == ["same0", "same1"]
    assert [x["message"] for x in c["after"]] == ["same3", "same4"]


# ---- trace ---------------------------------------------------------------

def test_trace_spans_services_and_ignores_time_range(client, store):
    a, b = _svc(store, "gateway"), _svc(store, "payments")
    t = _trace()
    start = datetime.now(timezone.utc) - timedelta(hours=3)
    store.insert_batch([
        LogLine(time=start, service=a, message="request received", trace_id=t),
        LogLine(time=start + timedelta(milliseconds=40), service=b, level="error", message="card declined", trace_id=t),
        LogLine(time=start + timedelta(milliseconds=55), service=a, message="request failed", trace_id=t),
        LogLine(time=start, service=a, message="someone else", trace_id=_trace()),
    ])
    # Three hours ago is outside the explorer's 15 minute window...
    assert _search(client, a, ("trace", t)).json() == []
    # ...but the trace view shows the whole request.
    tr = client.get(f"/api/traces/{t}").json()
    assert [x["message"] for x in tr["lines"]] == ["request received", "card declined", "request failed"]
    assert tr["services"] == [a, b]
    assert tr["errors"] == 1 and tr["count"] == 3 and tr["truncated"] is False
    assert tr["duration_ms"] == 55.0

    small = client.get(f"/api/traces/{t}", params={"limit": 2}).json()
    assert small["count"] == 2 and small["truncated"] is True

    empty = client.get(f"/api/traces/{_trace()}").json()
    assert empty["count"] == 0 and empty["lines"] == [] and empty["duration_ms"] == 0


def test_trace_lookup_uses_its_index(store):
    with store.pool.connection() as c:
        c.execute("SET LOCAL enable_seqscan = off")
        plan = "\n".join(r[0] for r in c.execute(
            "EXPLAIN SELECT id FROM logs WHERE trace_id = 'x'").fetchall())
    # Each partition gets its own copy of the index (auto-named), so check
    # that every partition is read through an index on trace_id, not scanned.
    assert "Index Cond: (trace_id = 'x'::text)" in plan
    assert "Seq Scan" not in plan


# ---- alert rules with field filters ------------------------------------

def test_alert_rule_counts_only_matching_field_values(client, store):
    svc = _svc(store)
    now = datetime.now(timezone.utc)
    store.insert_batch(
        [LogLine(time=now, service=svc, level="error", message="x", fields={"status": "502"})] * 3
        + [LogLine(time=now, service=svc, level="error", message="x", fields={"status": "500"})] * 5
    )
    r = client.post("/api/alerts/rules", json={"name": "bad gateway", "service": svc, "threshold": 3,
                                               "fields": {"status": "502"}})
    assert r.status_code == 201, r.text
    rule = r.json()
    store._rules.append(rule["id"])
    assert rule["fields"] == {"status": "502"} and rule["current_count"] == 3

    sent = []
    fired = [f for f in evaluate_rules(store, now, send=lambda h, t: sent.append(t) or "stdout")
             if f["rule_id"] == rule["id"]]
    assert [f["count"] for f in fired] == [3]
    assert any("status=502" in t for t in sent)

    p = client.patch(f"/api/alerts/rules/{rule['id']}", json={"fields": {"status": "500"}})
    assert p.status_code == 200 and p.json()["current_count"] == 5
    p = client.patch(f"/api/alerts/rules/{rule['id']}", json={"fields": {}})
    assert p.json()["fields"] == {} and p.json()["current_count"] == 8


@pytest.mark.parametrize("fields", [{"": "x"}, {"k" * 101: "x"}, {f"k{i}": "v" for i in range(11)}])
def test_alert_rule_rejects_bad_field_filters(client, fields):
    r = client.post("/api/alerts/rules", json={"name": "bad", "threshold": 1, "fields": fields})
    assert r.status_code == 422


def test_alert_text_lists_field_filters():
    text = alert_text({"name": "n", "query": "", "service": "api", "level": "", "window_seconds": 300,
                       "threshold": 1, "fields": {"status": "502"}}, 4)
    assert "service=api, status=502" in text


def test_upgrade_adds_fields_column_to_existing_rules(store):
    with store.pool.connection() as c:
        c.execute("ALTER TABLE alert_rules DROP COLUMN fields")
    store.migrate()
    r = store.create_rule({"name": "after upgrade", "threshold": 1, "window_seconds": 60})
    store._rules.append(r["id"])
    assert r["fields"] == {}


# ---- access control ------------------------------------------------------

def test_new_read_endpoints_need_a_read_key_once_reads_are_locked(client, store, monkeypatch):
    svc = _svc(store)
    t = _trace()
    store.insert_batch([LogLine(service=svc, message="secret", trace_id=t)])
    row = _search(client, svc).json()[0]
    key = apikeys.generate()
    made = store.create_key("details test", "read", apikeys.display_prefix(key), apikeys.hash_key(key))
    try:
        dash._keys.refresh(force=True)
        urls = [f"/api/logs/{row['id']}", f"/api/logs/{row['id']}/context", f"/api/traces/{t}"]
        for url in urls:
            assert client.get(url).status_code == 401, url
            assert client.get(url, headers={"Authorization": f"Bearer {key}"}).status_code == 200, url
    finally:
        store.revoke_key(made["id"])
        dash._keys.refresh(force=True)


# ---- demo data and page --------------------------------------------------

def test_sample_requests_share_a_trace_and_request_id():
    for _ in range(50):
        lines = request_lines("api", error_rate=0.5)
        assert 2 <= len(lines) <= 3
        assert len({x.trace_id for x in lines}) == 1
        assert len({x.fields["request_id"] for x in lines}) == 1
        assert [x.time for x in lines] == sorted(x.time for x in lines)


def test_page_has_detail_drawer_and_share_link(client):
    page = client.get("/").text
    assert 'id="drawer"' in page and 'data-tab="context"' in page and 'data-tab="trace"' in page
    assert 'id="copy-link"' in page
    # Links carry filters only, never the saved credential.
    assert "saveHash" in page and "token()" not in page.split("function saveHash")[1].split("function loadHash")[0]
