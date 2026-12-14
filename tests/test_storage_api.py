"""HTTP tests for the Storage panel API: read the report, change retention
(admin token enforced, bounds validated), and run a cleanup on demand."""
import pytest
from fastapi.testclient import TestClient

import app.dashboard as dash


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(dash, "ADMIN_TOKEN", "")
    with TestClient(dash.app) as c:
        yield c
        # Leave the shared database on the env default.
        dash._store.delete_setting("retention_days")


def test_storage_report_shape(client):
    s = client.get("/api/storage").json()
    for key in ("partitions", "total_bytes", "total_rows", "oldest_log",
                "retention_days", "retention_source", "last_cleanup"):
        assert key in s
    assert any(p["day"] for p in s["partitions"])


def test_set_retention_and_fall_back_to_env(client):
    r = client.put("/api/storage/retention", json={"days": 30})
    assert r.status_code == 200
    body = r.json()
    assert body["retention_days"] == 30 and body["retention_source"] == "dashboard"
    assert all(p["drops_after"] for p in body["partitions"] if p["day"])

    r = client.put("/api/storage/retention", json={"days": None})
    assert r.json()["retention_source"] == "env"


@pytest.mark.parametrize("bad", [{"days": -1}, {"days": 5000}, {"days": "lots"}])
def test_retention_validation(client, bad):
    assert client.put("/api/storage/retention", json=bad).status_code == 422


def test_admin_token_guards_retention_and_cleanup(client, monkeypatch):
    monkeypatch.setattr(dash, "ADMIN_TOKEN", "s3cret")
    assert client.put("/api/storage/retention", json={"days": 1}).status_code == 401
    assert client.post("/api/storage/cleanup").status_code == 401
    assert client.get("/api/storage").status_code == 200
    ok = client.post("/api/storage/cleanup", headers={"Authorization": "Bearer s3cret"})
    assert ok.status_code == 200
    assert "dropped" in ok.json()["result"]


def test_page_has_storage_panel(client):
    page = client.get("/").text
    assert 'id="storage-panel"' in page and "Clean up now" in page
