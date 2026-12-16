"""Raw-text ingest (`POST /ingest?format=...`) and the dashboard's parse
preview, against real Redis and Postgres."""
import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

import app.dashboard as dash
import app.ingest as ing
from app import keys as apikeys
from app.bus import Bus
from app.config import cfg
from app.db import Store
from app.indexer import drain_once
from app.model import LogLine
from tests.test_parsers import PY_TRACE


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
def ingest_client(store, monkeypatch):
    monkeypatch.setattr(ing, "REQUIRE_KEY", False)
    stream = "test.sources." + uuid.uuid4().hex[:8]
    with TestClient(ing.app) as c:
        real = ing._bus
        ing._bus = Bus(cfg.redis_url, stream, "test-grp")
        ing._bus.ensure_group()
        c.bus = ing._bus
        yield c
        ing._bus.r.delete(stream)
        ing._bus.close()
        ing._bus = real


@pytest.fixture
def client(store, monkeypatch):
    monkeypatch.setattr(dash, "ADMIN_TOKEN", "admin-x")
    with TestClient(dash.app) as c:
        yield c


def test_raw_text_ingest_end_to_end_is_searchable(ingest_client, store):
    svc = "billing-" + uuid.uuid4().hex[:6]
    r = ingest_client.post(f"/ingest?format=auto&service={svc}", content=PY_TRACE.encode(),
                           headers={"Content-Type": "text/plain"})
    assert r.status_code == 202 and r.json() == {"accepted": 3}
    assert drain_once(store, ingest_client.bus, consumer="t", count=10, block_ms=1000) == 3
    hits = store.search(datetime(2026, 12, 1, tzinfo=timezone.utc), datetime(2027, 1, 1, tzinfo=timezone.utc),
                        query="gateway", service=svc, limit=10)
    assert len(hits) == 1 and hits[0]["level"] == "error"
    assert "Traceback" in hits[0]["message"]


def test_raw_ingest_rejects_unknown_format_and_huge_bodies(ingest_client, monkeypatch):
    assert ingest_client.post("/ingest?format=xml", content=b"x").status_code == 400
    monkeypatch.setattr(ing, "MAX_RAW_BODY", 10)
    assert ingest_client.post("/ingest?format=text", content=b"x" * 11).status_code == 413


def test_raw_ingest_empty_body_accepts_nothing(ingest_client):
    r = ingest_client.post("/ingest?format=text&service=a", content=b"\n\n")
    assert r.status_code == 202 and r.json() == {"accepted": 0}


def test_raw_ingest_needs_an_ingest_key_once_locked(ingest_client, store, monkeypatch):
    key = apikeys.generate()
    store.create_key("raw test", "ingest", key[:12], apikeys.hash_key(key))
    ing._keys.refresh(force=True)
    assert ingest_client.post("/ingest?format=text&service=a", content=b"hi").status_code == 401
    r = ingest_client.post("/ingest?format=text&service=a", content=b"hi", headers={"X-API-Key": key})
    assert r.status_code == 202


def test_strict_json_ingest_is_unchanged(ingest_client):
    r = ingest_client.post("/ingest", content=b"plain text")
    assert r.status_code == 400


def test_preview_shows_formats_records_and_fields(client):
    text = "\n".join([
        '203.0.113.9 - - [16/Dec/2026:12:00:02 +0000] "POST /api/checkout HTTP/1.1" 502 157 "-" "curl/8"',
        PY_TRACE,
        '{"log":"hi\\n","stream":"stdout","time":"2026-12-16T12:00:00Z"}',
    ])
    r = client.post("/api/sources/preview", json={"text": text, "service": "shop"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["lines_in"] == 9 and body["total_records"] == 5
    assert body["formats"] == {"nginx": 1, "text": 3, "docker": 1}
    first = body["records"][0]
    assert first["format"] == "nginx" and first["level"] == "error" and first["fields"]["status"] == "502"
    err = body["records"][2]
    assert err["lines"] == 5 and err["level"] == "error"
    LogLine.model_validate({k: v for k, v in first.items() if k not in ("format", "lines")})


def test_preview_respects_format_and_multiline(client):
    r = client.post("/api/sources/preview", json={"text": PY_TRACE, "format": "text", "multiline": False})
    assert r.json()["total_records"] == 7
    assert client.post("/api/sources/preview", json={"text": "x", "format": "xml"}).status_code == 422
    big = "x" * (dash.PREVIEW_MAX_BYTES + 1)
    assert client.post("/api/sources/preview", json={"text": big}).status_code == 422


def test_preview_caps_records(client):
    text = "\n".join(f"line {i}" for i in range(dash.PREVIEW_MAX_RECORDS + 50))
    body = client.post("/api/sources/preview", json={"text": text}).json()
    assert body["total_records"] == dash.PREVIEW_MAX_RECORDS + 50
    assert len(body["records"]) == dash.PREVIEW_MAX_RECORDS


def test_preview_needs_read_key_once_reads_are_locked(client, store):
    key = apikeys.generate()
    store.create_key("reader", "read", key[:12], apikeys.hash_key(key))
    dash._keys.refresh(force=True)
    assert client.post("/api/sources/preview", json={"text": "x"}).status_code == 401
    ok = client.post("/api/sources/preview", json={"text": "x"}, headers={"Authorization": f"Bearer {key}"})
    assert ok.status_code == 200
    assert client.get("/api/sources/formats").json()["formats"][0] == "auto"
