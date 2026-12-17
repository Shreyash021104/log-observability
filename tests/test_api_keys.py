"""API keys end to end: the key cache, key management in the dashboard
(admin token required, key shown once, only a hash stored), read keys locking
the read endpoints, ingest keys locking the ingest API, revocation, and the
agent holding lines instead of dropping them when its key is refused."""
import uuid

import pytest
from fastapi.testclient import TestClient

import app.dashboard as dash
import app.ingest as ing
from app import keys as apikeys
from app.agent import Item, OffsetStore, Shipper, request_headers
from app.bus import Bus
from app.config import cfg
from app.db import Store

ADMIN = "admin-s3cret"
AUTH = {"Authorization": f"Bearer {ADMIN}"}


def _revoke_all(store: Store) -> None:
    with store.pool.connection() as conn:
        conn.execute("UPDATE api_keys SET revoked_at = now() WHERE revoked_at IS NULL")


@pytest.fixture
def store():
    s = Store(cfg.database_url)
    s.migrate()
    _revoke_all(s)
    yield s
    # Other test files expect ingest and reads to be open.
    _revoke_all(s)
    s.close()


@pytest.fixture
def client(store, monkeypatch):
    monkeypatch.setattr(dash, "ADMIN_TOKEN", ADMIN)
    with TestClient(dash.app) as c:
        yield c


@pytest.fixture
def ingest_client(store, monkeypatch):
    monkeypatch.setattr(ing, "REQUIRE_KEY", False)
    stream = "test.keys." + uuid.uuid4().hex[:8]
    with TestClient(ing.app) as c:
        real = ing._bus
        ing._bus = Bus(cfg.redis_url, stream, "test-grp")
        ing._bus.ensure_group()
        c.bus = ing._bus
        yield c
        ing._bus.r.delete(stream)
        ing._bus.close()
        ing._bus = real


def _make(client, scope, name=None):
    r = client.post("/api/keys", json={"name": name or f"{scope} {uuid.uuid4().hex[:6]}", "scope": scope},
                    headers=AUTH)
    assert r.status_code == 201, r.text
    return r.json()


LINE = b'{"service":"keys-test","level":"info","message":"hello"}'


# ---- KeyCache (no database) ---------------------------------------------

class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_cache_refreshes_after_ttl_and_reports_used_keys():
    k = apikeys.generate()
    data = {"ingest": {apikeys.hash_key(k): 7}, "read": {}}
    calls, used = [], []

    def loader():
        calls.append(1)
        return {s: dict(v) for s, v in data.items()}

    clock = Clock()
    c = apikeys.KeyCache(loader, ttl_seconds=5, on_used=used.append, clock=clock)
    assert c.check("ingest", k) and not c.check("read", k) and not c.check("ingest", "lsk_wrong")
    assert len(calls) == 1  # second and third checks used the cache
    data["ingest"] = {}
    clock.t = 6
    assert not c.check("ingest", k)  # revoked key gone after the TTL
    assert used == [{7}]


def test_cache_keeps_last_snapshot_when_database_fails():
    k = apikeys.generate()
    ok = {"v": True}

    def loader():
        if not ok["v"]:
            raise ConnectionError("postgres down")
        return {"ingest": {apikeys.hash_key(k): 1}, "read": {}}

    clock = Clock()
    c = apikeys.KeyCache(loader, ttl_seconds=1, clock=clock)
    c.refresh()
    ok["v"] = False
    clock.t = 10
    assert c.check("ingest", k) and c.ready


def test_cache_not_ready_until_first_load():
    c = apikeys.KeyCache(lambda: (_ for _ in ()).throw(ConnectionError()))
    c.refresh()
    assert not c.ready and not c.check("ingest", "x")


def test_key_format_and_extract():
    k = apikeys.generate()
    assert k.startswith("lsk_") and len(k) > 40 and apikeys.generate() != k
    assert apikeys.extract("Bearer abc") == "abc"
    assert apikeys.extract("bearer  abc ") == "abc"
    assert apikeys.extract("Basic abc") == ""
    assert apikeys.extract("", "xyz") == "xyz"
    # Non-ASCII input must not crash the comparison.
    assert not apikeys.matches_admin("tökén", ADMIN)


# ---- key management API -------------------------------------------------

def test_managing_keys_needs_admin_token_configured(store, monkeypatch):
    monkeypatch.setattr(dash, "ADMIN_TOKEN", "")
    with TestClient(dash.app) as c:
        r = c.post("/api/keys", json={"name": "x", "scope": "ingest"})
        assert r.status_code == 403 and "LOGSCOPE_ADMIN_TOKEN" in r.json()["detail"]
        assert c.get("/api/keys").status_code == 403
        assert c.get("/api/auth").json()["adminTokenSet"] is False


def test_create_shows_key_once_and_stores_only_hash(client, store):
    assert client.post("/api/keys", json={"name": "x", "scope": "ingest"}).status_code == 401
    made = _make(client, "ingest", "checkout agent")
    key = made["key"]
    assert made["prefix"] == key[:12] and made["active"] and made["scope"] == "ingest"
    listed = client.get("/api/keys", headers=AUTH).json()
    row = next(k for k in listed["keys"] if k["id"] == made["id"])
    assert "key" not in row and "key_hash" not in row
    assert key not in str(listed)
    with store.pool.connection() as conn:
        stored = conn.execute("SELECT key_hash FROM api_keys WHERE id = %s", (made["id"],)).fetchone()[0]
    assert stored == apikeys.hash_key(key) and key not in stored


@pytest.mark.parametrize("bad", [{"name": "", "scope": "ingest"}, {"name": "   ", "scope": "read"},
                                 {"name": "x", "scope": "admin"}, {"name": "x" * 81, "scope": "read"},
                                 {"scope": "read"}])
def test_key_validation(client, bad):
    assert client.post("/api/keys", json=bad, headers=AUTH).status_code == 422


def test_revoke(client):
    made = _make(client, "read")
    r = client.delete(f"/api/keys/{made['id']}", headers=AUTH)
    assert r.status_code == 200 and r.json()["active"] is False
    assert client.delete(f"/api/keys/{made['id']}", headers=AUTH).status_code == 200  # idempotent
    assert client.delete("/api/keys/999999999", headers=AUTH).status_code == 404


# ---- read keys lock the read endpoints ----------------------------------

READ_PATHS = ["/api/search?range=1h", "/api/stats", "/api/services", "/api/alerts/rules",
              "/api/alerts/events", "/api/storage", "/api/tail?max_seconds=0&backlog=0"]


def test_reads_open_until_first_read_key_then_locked(client):
    assert client.get("/api/auth").json()["readLocked"] is False
    for p in READ_PATHS:
        assert client.get(p).status_code == 200, p
    read = _make(client, "read")["key"]
    ingest = _make(client, "ingest")["key"]
    assert client.get("/api/auth").json()["readLocked"] is True
    for p in READ_PATHS:
        assert client.get(p).status_code == 401, p
        assert client.get(p, headers={"Authorization": f"Bearer {read}"}).status_code == 200, p
        assert client.get(p, headers={"X-API-Key": read}).status_code == 200, p
        assert client.get(p, headers=AUTH).status_code == 200, p
        # An ingest key cannot read.
        assert client.get(p, headers={"Authorization": f"Bearer {ingest}"}).status_code == 401, p
    # The page itself and the auth status stay public so the UI can ask for a key.
    assert client.get("/").status_code == 200 and client.get("/api/auth").status_code == 200


def test_read_key_cannot_change_anything(client):
    read = _make(client, "read")["key"]
    h = {"Authorization": f"Bearer {read}"}
    assert client.post("/api/keys", json={"name": "x", "scope": "read"}, headers=h).status_code == 401
    assert client.put("/api/storage/retention", json={"days": 3}, headers=h).status_code == 401
    assert client.post("/api/alerts/rules", json={"name": "x", "threshold": 1}, headers=h).status_code == 401


def test_revoked_read_key_stops_working_at_once(client):
    made = _make(client, "read")
    h = {"Authorization": f"Bearer {made['key']}"}
    _make(client, "read")  # keep reads locked after the revoke
    assert client.get("/api/search", headers=h).status_code == 200
    client.delete(f"/api/keys/{made['id']}", headers=AUTH)
    assert client.get("/api/search", headers=h).status_code == 401


def test_last_used_is_recorded(client, store):
    made = _make(client, "read")
    client.get("/api/services", headers={"Authorization": f"Bearer {made['key']}"})
    dash._keys.refresh(force=True)  # flushes the used ids
    row = next(k for k in store.list_keys() if k["id"] == made["id"])
    assert row["last_used_at"] is not None


# ---- ingest keys lock the ingest API ------------------------------------

def _ingest_key(store) -> tuple[int, str]:
    key = apikeys.generate()
    row = store.create_key("agent " + uuid.uuid4().hex[:6], "ingest", key[:12], apikeys.hash_key(key))
    ing._keys.refresh(force=True)
    return row["id"], key


def test_ingest_open_with_no_keys(ingest_client):
    assert ingest_client.post("/ingest", content=LINE).status_code == 202


def test_ingest_locked_by_first_ingest_key(ingest_client, store):
    kid, key = _ingest_key(store)
    before = ingest_client.bus.r.xlen(ingest_client.bus.stream)
    r = ingest_client.post("/ingest", content=LINE)
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    assert ingest_client.post("/ingest", content=LINE, headers={"Authorization": "Bearer lsk_nope"}).status_code == 401
    assert ingest_client.bus.r.xlen(ingest_client.bus.stream) == before  # nothing got in
    assert ingest_client.post("/ingest", content=LINE, headers={"Authorization": f"Bearer {key}"}).status_code == 202
    assert ingest_client.post("/ingest", content=LINE, headers={"X-API-Key": key}).status_code == 202
    assert ingest_client.bus.r.xlen(ingest_client.bus.stream) == before + 2

    store.revoke_key(kid)
    _ingest_key(store)  # another key keeps ingest locked
    assert ingest_client.post("/ingest", content=LINE, headers={"X-API-Key": key}).status_code == 401


def test_read_key_cannot_ingest(ingest_client, store):
    _ingest_key(store)
    key = apikeys.generate()
    store.create_key("reader", "read", key[:12], apikeys.hash_key(key))
    ing._keys.refresh(force=True)
    assert ingest_client.post("/ingest", content=LINE, headers={"X-API-Key": key}).status_code == 401


def test_require_ingest_key_with_no_keys(ingest_client, monkeypatch):
    monkeypatch.setattr(ing, "REQUIRE_KEY", True)
    assert ingest_client.post("/ingest", content=LINE).status_code == 401


def test_ingest_fails_closed_with_503_when_key_list_unavailable(ingest_client, monkeypatch):
    broken = apikeys.KeyCache(lambda: (_ for _ in ()).throw(ConnectionError("down")))
    monkeypatch.setattr(ing, "_keys", broken)
    assert ingest_client.post("/ingest", content=LINE).status_code == 503


# ---- agent ------------------------------------------------------------------

@pytest.mark.parametrize("status", [401, 403])
def test_agent_holds_lines_when_key_refused(tmp_path, status):
    offsets = OffsetStore(str(tmp_path / "s.json"))
    replies = [status, 202]
    s = Shipper(lambda b: replies.pop(0), offsets, sleep=lambda _: None)
    s.add(Item(str(tmp_path / "a.log"), "line", 1, 5))
    assert s.flush() is False and len(s.buf) == 1 and s.dropped == 0 and s.backoff > 0
    assert offsets.get(str(tmp_path / "a.log")) is None
    assert s.flush() is True and s.shipped == 1


def test_agent_sends_key_header():
    assert request_headers("lsk_abc")["Authorization"] == "Bearer lsk_abc"
    assert "Authorization" not in request_headers("")
