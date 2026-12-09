"""User-defined alert rules, evaluated against a real Postgres: a rule fires
when its full-text/service/level search reaches the threshold, respects its
cooldown (persisted, so it survives a restart), skips paused rules, and every
fire lands in the alert history."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.alerter import alert_text, evaluate_builtin, evaluate_rules
from app.config import cfg
from app.db import Store
from app.model import LogLine


@pytest.fixture
def store():
    s = Store(cfg.database_url)
    s.migrate()
    created: list[int] = []
    services: list[str] = []
    s._created, s._services = created, services
    yield s
    with s.pool.connection() as c:
        for rid in created:
            c.execute("DELETE FROM alert_events WHERE rule_id = %s", (rid,))
            c.execute("DELETE FROM alert_rules WHERE id = %s", (rid,))
        for svc in services:
            c.execute("DELETE FROM logs WHERE service = %s", (svc,))
    s.close()


def _svc(store):
    svc = "rules-" + uuid.uuid4().hex[:8]
    store._services.append(svc)
    return svc


def _rule(store, **kw):
    r = store.create_rule({"name": "t", "threshold": 2, "window_seconds": 300, **kw})
    store._created.append(r["id"])
    return r


def _only_mine(store, fired):
    return [f for f in fired if f["rule_id"] in store._created]


def test_count_matching_combines_search_service_and_level(store):
    svc = _svc(store)
    now = datetime.now(timezone.utc)
    store.insert_batch([
        LogLine(time=now, service=svc, level="error", message="payment declined card 1"),
        LogLine(time=now, service=svc, level="error", message="payment declined card 2"),
        LogLine(time=now, service=svc, level="info", message="payment captured"),
        LogLine(time=now, service=svc, level="error", message="database timeout"),
    ])
    since = now - timedelta(minutes=1)
    assert store.count_matching(since, service=svc) == 4
    assert store.count_matching(since, query="payment", service=svc) == 3
    assert store.count_matching(since, query="payment", service=svc, level="error") == 2
    assert store.count_matching(since, query='"payment declined"', service=svc) == 2
    assert store.count_matching(since, query="payment -declined", service=svc) == 1


def test_rule_crud_roundtrip(store):
    r = _rule(store, name="Checkout errors", query="timeout", service="checkout", level="error")
    assert r["enabled"] is True and r["last_fired_at"] is None
    assert store.get_rule(r["id"])["query"] == "timeout"
    upd = store.update_rule(r["id"], {"threshold": 7, "enabled": False})
    assert upd["threshold"] == 7 and upd["enabled"] is False
    assert r["id"] not in [x["id"] for x in store.list_rules(enabled_only=True)]
    assert store.delete_rule(r["id"]) is True
    assert store.get_rule(r["id"]) is None
    assert store.update_rule(r["id"], {"threshold": 1}) is None
    assert store.delete_rule(r["id"]) is False


def test_rule_fires_records_history_and_respects_persisted_cooldown(store):
    svc = _svc(store)
    now = datetime.now(timezone.utc)
    store.insert_batch([LogLine(time=now, service=svc, level="error", message="payment declined") for _ in range(3)])
    rule = _rule(store, name="Payments", query="payment", service=svc, level="error", threshold=3,
                 webhook="https://hooks.example.test/x")
    sent: list[tuple[str, str]] = []

    def send(hook, text):
        sent.append((hook, text))
        return "webhook 200"

    fired = _only_mine(store, evaluate_rules(store, now, send=send))
    assert [f["count"] for f in fired] == [3]
    mine = [s for s in sent if svc in s[1]]
    assert mine and mine[0][0] == "https://hooks.example.test/x"
    assert "Payments: 3 matching logs in the last 5m" in mine[0][1]

    # Cooldown is read back from Postgres, i.e. a *fresh* evaluation (like a
    # restarted alerter) one minute later stays quiet.
    assert _only_mine(store, evaluate_rules(store, now + timedelta(minutes=1), send=send)) == []
    assert store.get_rule(rule["id"])["last_fired_at"] is not None

    events = store.alert_events(rule_id=rule["id"])
    assert len(events) == 1
    assert events[0]["rule_name"] == "Payments" and events[0]["delivery"] == "webhook 200"


def test_below_threshold_and_paused_rules_do_not_fire(store):
    svc = _svc(store)
    now = datetime.now(timezone.utc)
    store.insert_batch([LogLine(time=now, service=svc, level="warn", message="slow query") for _ in range(5)])
    _rule(store, name="too high", service=svc, threshold=6)
    _rule(store, name="paused", service=svc, threshold=1, enabled=False)
    _rule(store, name="wrong level", service=svc, level="error", threshold=1)
    assert _only_mine(store, evaluate_rules(store, now, send=lambda h, t: "stdout")) == []


def test_builtin_rule_is_recorded_in_history(store):
    now = datetime.now(timezone.utc)
    # threshold 1 with whatever errors exist plus one of ours -> fires
    svc = _svc(store)
    store.insert_batch([LogLine(time=now, service=svc, level="error", message="boom")])
    last = evaluate_builtin(store, now, None, threshold=1, window_seconds=300, webhook="",
                            send=lambda h, t: "stdout")
    assert last == now
    ev = [e for e in store.alert_events(limit=5) if e["rule_id"] is None and e["fired_at"] == now.isoformat()]
    assert ev and ev[0]["rule_name"].startswith("Built-in")
    with store.pool.connection() as c:
        c.execute("DELETE FROM alert_events WHERE rule_id IS NULL AND fired_at = %s", (now,))
    # within cooldown: unchanged
    assert evaluate_builtin(store, now + timedelta(seconds=10), last, 1, 300, "",
                            send=lambda h, t: "stdout") == last


def test_alert_text_mentions_filters():
    t = alert_text({"name": "Auth", "query": "login failed", "service": "auth", "level": "warn",
                    "threshold": 5, "window_seconds": 3600}, 9)
    assert t.endswith('Auth: 9 matching logs in the last 1h (search "login failed", service=auth, level=warn), threshold 5')
