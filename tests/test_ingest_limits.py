"""Ingest limits and usage: the Redis token bucket and daily quota, 429 with
Retry-After from the ingest API (nothing stored), the agent waiting as long as
Retry-After says, limits set per key in the dashboard, the usage view, and the
alerter's once-a-day 80% / 100% quota warnings."""
import uuid
from datetime import datetime, timezone

import pytest
import redis
from fastapi.testclient import TestClient

import app.dashboard as dash
import app.ingest as ing
from app import alerter
from app.agent import MAX_RETRY_AFTER_SECONDS, OffsetStore, Shipper, parse_retry_after
from app.bus import Bus
from app.config import cfg
from app.db import Store
from app.limits import (OPEN_SENDER, Limiter, Limits, day_of, seconds_until_reset,
                        sender_for_key)

ADMIN = "admin-limits"
AUTH = {"Authorization": f"Bearer {ADMIN}"}
T0 = 1_766_000_000.0  # a fixed instant, well inside a UTC day


@pytest.fixture
def limiter():
    r = redis.Redis.from_url(cfg.redis_url, decode_responses=True)
    prefix = f"test:limits:{uuid.uuid4().hex[:8]}:"
    yield Limiter(r, prefix=prefix)
    for k in r.scan_iter(match=prefix + "*"):
        r.delete(k)
    r.close()


# ---- the limiter itself ----------------------------------------------------

def test_no_limits_only_counts(limiter):
    for _ in range(5):
        assert limiter.check("s", 1000, Limits(), now=T0).allowed
    u = limiter.usage(["s"], now=T0)["s"]
    assert u["today"] == 5000 and u["throttledToday"] == 0
    assert len(u["perMinute"]) == 60 and u["perMinute"][-1] == 5000


def test_rate_limit_allows_a_burst_then_refuses_with_wait(limiter):
    lim = Limits(rate=10)  # bucket holds 100 lines
    assert limiter.check("s", 100, lim, now=T0).allowed
    d = limiter.check("s", 20, lim, now=T0)
    assert not d.allowed and d.reason == "rate" and d.retry_after == 2  # 20 lines at 10/s
    # One second later 10 tokens are back: 10 lines pass, 20 do not.
    assert not limiter.check("s", 20, lim, now=T0 + 1).allowed
    assert limiter.check("s", 10, lim, now=T0 + 1.0).allowed
    u = limiter.usage(["s"], now=T0 + 1)["s"]
    assert u["today"] == 110 and u["throttledToday"] == 2


def test_batch_bigger_than_bucket_passes_when_bucket_is_full(limiter):
    lim = Limits(rate=5)  # bucket 50
    assert limiter.check("s", 500, lim, now=T0).allowed  # costs the whole bucket
    d = limiter.check("s", 500, lim, now=T0)
    assert not d.allowed and d.retry_after == 10  # a full refill
    assert limiter.check("s", 500, lim, now=T0 + 10).allowed


def test_daily_quota_refuses_until_midnight_and_counts_refusals(limiter):
    lim = Limits(daily_quota=250)
    assert limiter.check("s", 100, lim, now=T0).allowed
    assert limiter.check("s", 100, lim, now=T0).allowed
    d = limiter.check("s", 100, lim, now=T0)  # would make 300
    assert not d.allowed and d.reason == "quota" and d.used_today == 200
    assert d.retry_after == seconds_until_reset(T0)
    assert limiter.check("s", 50, lim, now=T0).allowed  # exactly 250 fits
    u = limiter.usage(["s"], now=T0)["s"]
    assert u["today"] == 250 and u["quotaRefusedToday"] == 1
    # The next UTC day starts from zero.
    tomorrow = T0 + seconds_until_reset(T0) + 1
    assert day_of(tomorrow) != day_of(T0)
    assert limiter.check("s", 250, lim, now=tomorrow).allowed


def test_senders_are_independent(limiter):
    lim = Limits(daily_quota=10)
    assert limiter.check("a", 10, lim, now=T0).allowed
    assert not limiter.check("a", 1, lim, now=T0).allowed
    assert limiter.check("b", 10, lim, now=T0).allowed


def test_mark_notice_is_once_per_day(limiter):
    assert limiter.mark_notice("s", "2026-12-17", 80) is True
    assert limiter.mark_notice("s", "2026-12-17", 80) is False
    assert limiter.mark_notice("s", "2026-12-18", 80) is True


def test_seconds_until_reset():
    midnight = 1_766_016_000.0  # 2025-12-18T00:00:00Z
    assert midnight % 86400 == 0
    assert seconds_until_reset(midnight - 30) == 30
    assert seconds_until_reset(midnight) == 86400


# ---- the agent ---------------------------------------------------------------

def test_retry_after_parsing():
    from datetime import timedelta
    from email.utils import format_datetime

    assert parse_retry_after("7") == 7.0
    assert parse_retry_after(None) is None
    assert parse_retry_after("-1") is None
    assert parse_retry_after("not-a-date") is None
    # HTTP-date form (RFC 9110): a past date means retry now, never negative.
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0.0
    soon = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=120))
    assert 110 < parse_retry_after(soon) <= 120


def test_agent_holds_lines_and_waits_retry_after(tmp_path):
    from app.agent import Item
    offsets = OffsetStore(str(tmp_path / "state.json"))
    replies = [(429, 7.0), (429, 99999.0), (429, None), (202, None)]
    s = Shipper(lambda body: replies.pop(0), offsets, sleep=lambda _: None)
    s.add(Item(str(tmp_path / "a.log"), "hello", 1, 6))
    assert s.flush() is False and s.backoff == 7.0 and len(s.buf) == 1
    assert s.flush() is False and s.backoff == MAX_RETRY_AFTER_SECONDS
    assert s.flush() is False and 0 < s.backoff <= 30  # no header: normal backoff
    assert s.flush() is True and s.throttled == 3 and s.shipped == 1
    assert offsets.get(str(tmp_path / "a.log"))["offset"] == 6


# ---- ingest API and dashboard, end to end -----------------------------------

def _revoke_all(store: Store) -> None:
    with store.pool.connection() as conn:
        conn.execute("UPDATE api_keys SET revoked_at = now() WHERE revoked_at IS NULL")


@pytest.fixture
def store():
    s = Store(cfg.database_url)
    s.migrate()
    _revoke_all(s)
    yield s
    _revoke_all(s)
    s.close()


@pytest.fixture
def stack(store, monkeypatch):
    """Dashboard + ingest API sharing one isolated Redis prefix and stream."""
    monkeypatch.setattr(dash, "ADMIN_TOKEN", ADMIN)
    monkeypatch.setattr(ing, "REQUIRE_KEY", False)
    prefix = f"test:limits:{uuid.uuid4().hex[:8]}:"
    stream = "test.limits." + uuid.uuid4().hex[:8]
    with TestClient(dash.app) as d, TestClient(ing.app) as i:
        real_bus = ing._bus
        ing._bus = Bus(cfg.redis_url, stream, "test-grp")
        ing._bus.ensure_group()
        ing._limiter = Limiter(ing._bus.r, prefix=prefix)
        dash._limiter = Limiter(ing._bus.r, prefix=prefix)
        i.bus, i.limiter = ing._bus, ing._limiter
        yield d, i
        for k in ing._bus.r.scan_iter(match=prefix + "*"):
            ing._bus.r.delete(k)
        ing._bus.r.delete(stream)
        ing._bus.close()
        ing._bus = real_bus


def _key(d, name="checkout agent"):
    r = d.post("/api/keys", json={"name": name, "scope": "ingest"}, headers=AUTH)
    assert r.status_code == 201, r.text
    return r.json()


def _batch(n):
    return "\n".join(f'{{"service":"lim","level":"info","message":"m{j}"}}' for j in range(n)).encode()


def _refresh_ingest_cache():
    ing._keys.refresh(force=True)


def test_quota_returns_429_with_retry_after_and_stores_nothing(stack):
    d, i = stack
    k = _key(d)
    r = d.put(f"/api/keys/{k['id']}/limits", json={"rate_limit": None, "daily_quota": 5}, headers=AUTH)
    assert r.status_code == 200 and r.json()["daily_quota"] == 5 and r.json()["rate_limit"] is None
    _refresh_ingest_cache()
    hdr = {"Authorization": f"Bearer {k['key']}"}
    assert i.post("/ingest", content=_batch(3), headers=hdr).status_code == 202
    before = i.bus.length()
    r = i.post("/ingest", content=_batch(3), headers=hdr)
    assert r.status_code == 429 and r.json()["reason"] == "quota"
    assert 1 <= int(r.headers["Retry-After"]) <= 86400
    assert "00:00 UTC" in r.json()["detail"]
    assert i.bus.length() == before  # refused batch was not stored
    # Raw text mode is limited the same way.
    r = i.post("/ingest?format=text&service=x", content=b"a\nb\nc", headers=hdr)
    assert r.status_code == 429


def test_rate_limit_returns_429_and_key_without_limit_is_unaffected(stack):
    d, i = stack
    slow, free = _key(d, "slow"), _key(d, "free")
    assert d.put(f"/api/keys/{slow['id']}/limits", json={"rate_limit": 1}, headers=AUTH).status_code == 200
    _refresh_ingest_cache()
    hs = {"Authorization": f"Bearer {slow['key']}"}
    hf = {"Authorization": f"Bearer {free['key']}"}
    assert i.post("/ingest", content=_batch(10), headers=hs).status_code == 202  # bucket of 10
    r = i.post("/ingest", content=_batch(5), headers=hs)
    assert r.status_code == 429 and r.json()["reason"] == "rate" and int(r.headers["Retry-After"]) >= 1
    for _ in range(3):
        assert i.post("/ingest", content=_batch(50), headers=hf).status_code == 202


def test_usage_view_lists_senders_with_limits_and_counts(stack):
    d, i = stack
    k = _key(d, "billing agent")
    d.put(f"/api/keys/{k['id']}/limits", json={"daily_quota": 100}, headers=AUTH)
    _refresh_ingest_cache()
    hdr = {"X-API-Key": k["key"]}
    assert i.post("/ingest", content=_batch(40), headers=hdr).status_code == 202
    assert i.post("/ingest", content=_batch(70), headers=hdr).status_code == 429
    u = d.get("/api/usage", headers=AUTH).json()
    row = next(r for r in u["senders"] if r["keyId"] == k["id"])
    assert row["name"] == "billing agent" and row["today"] == 40 and row["throttledToday"] == 1
    assert row["dailyQuota"] == 100 and row["quotaUsedPct"] == 40.0 and row["perMinute"][-1] == 40
    assert "prefix" not in row and "key" not in row
    assert u["totalToday"] >= 40 and u["burstSeconds"] == 10 and u["resetsInSeconds"] > 0
    # Ingest is locked now, so the open sender is hidden (it sent nothing today).
    assert all(r["sender"] != OPEN_SENDER for r in u["senders"])


def test_open_ingest_is_counted_and_shown(stack):
    d, i = stack
    assert i.post("/ingest", content=_batch(4)).status_code == 202
    u = d.get("/api/usage").json()
    row = next(r for r in u["senders"] if r["sender"] == OPEN_SENDER)
    assert row["today"] == 4 and row["active"] is True and row["keyId"] is None


def test_limits_endpoint_validation(stack, store):
    d, _ = stack
    k = _key(d)
    assert d.put(f"/api/keys/{k['id']}/limits", json={"rate_limit": 5}).status_code == 401
    assert d.put(f"/api/keys/{k['id']}/limits", json={"rate_limit": -1}, headers=AUTH).status_code == 422
    assert d.put("/api/keys/999999999/limits", json={}, headers=AUTH).status_code == 404
    rk = d.post("/api/keys", json={"name": "reader", "scope": "read"}, headers=AUTH).json()
    assert d.put(f"/api/keys/{rk['id']}/limits", json={"rate_limit": 5}, headers=AUTH).status_code == 422
    # 0 clears a limit.
    d.put(f"/api/keys/{k['id']}/limits", json={"rate_limit": 5, "daily_quota": 9}, headers=AUTH)
    r = d.put(f"/api/keys/{k['id']}/limits", json={"rate_limit": 0, "daily_quota": 9}, headers=AUTH)
    assert r.json()["rate_limit"] is None and r.json()["daily_quota"] == 9
    d.delete(f"/api/keys/{k['id']}", headers=AUTH)
    assert d.put(f"/api/keys/{k['id']}/limits", json={}, headers=AUTH).status_code == 409


# ---- alerter quota warnings --------------------------------------------------

def test_quota_warnings_fire_once_at_80_and_100(store, limiter):
    from app import keys as apikeys
    raw = apikeys.generate()
    k = store.create_key("noisy", "ingest", apikeys.display_prefix(raw), apikeys.hash_key(raw))
    store.set_key_limits(k["id"], None, 100)
    sender = sender_for_key(k["id"])
    now = datetime.fromtimestamp(T0, timezone.utc)
    sent_msgs = []

    def send(webhook, text):
        sent_msgs.append(text)
        return "stdout"

    lim = Limits(daily_quota=100)
    limiter.check(sender, 50, lim, now=T0)
    assert alerter.evaluate_quotas(store, limiter, now, "", send=send) == []
    limiter.check(sender, 35, lim, now=T0)  # 85%
    out = alerter.evaluate_quotas(store, limiter, now, "", send=send)
    assert [o["level"] for o in out] == [80] and "85 of 100" in sent_msgs[-1]
    assert alerter.evaluate_quotas(store, limiter, now, "", send=send) == []  # once a day
    assert not limiter.check(sender, 20, lim, now=T0).allowed  # refused at 85: counts as 100%
    out = alerter.evaluate_quotas(store, limiter, now, "", send=send)
    assert [o["level"] for o in out] == [100] and "refused" in sent_msgs[-1]
    assert alerter.evaluate_quotas(store, limiter, now, "", send=send) == []
    names = [e["rule_name"] for e in store.alert_events(10)]
    assert "Ingest quota 100%: noisy" in names and "Ingest quota 80%: noisy" in names
