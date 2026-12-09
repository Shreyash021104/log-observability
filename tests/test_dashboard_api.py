"""HTTP-level tests for the alert rules API: validation, the optional admin
token, and that webhook URLs (secrets) are never sent back to the browser."""
import uuid

import pytest
from fastapi.testclient import TestClient

import app.dashboard as dash


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(dash, "ADMIN_TOKEN", "")
    with TestClient(dash.app) as c:
        made: list[int] = []
        c.made = made
        yield c
        for rid in made:
            c.delete(f"/api/alerts/rules/{rid}", headers={"Authorization": "Bearer s3cret"})


def _create(client, headers=None, **kw):
    body = {"name": "API " + uuid.uuid4().hex[:6], "threshold": 5, **kw}
    r = client.post("/api/alerts/rules", json=body, headers=headers or {})
    if r.status_code == 201:
        client.made.append(r.json()["id"])
    return r


def test_create_list_patch_delete(client):
    r = _create(client, query="payment declined", service="checkout", level="ERROR",
                webhook="https://hooks.slack.com/services/T000/B000/XXXX")
    assert r.status_code == 201, r.text
    rule = r.json()
    assert rule["level"] == "error"  # normalized
    assert "webhook" not in rule and rule["webhook_set"] is True
    assert rule["webhook_host"] == "hooks.slack.com"
    assert rule["current_count"] >= 0

    listed = client.get("/api/alerts/rules").json()
    mine = [x for x in listed if x["id"] == rule["id"]]
    assert mine and "webhook" not in mine[0]
    assert "XXXX" not in client.get("/api/alerts/rules").text

    p = client.patch(f"/api/alerts/rules/{rule['id']}", json={"enabled": False, "threshold": 9})
    assert p.status_code == 200 and p.json()["enabled"] is False and p.json()["threshold"] == 9

    assert client.delete(f"/api/alerts/rules/{rule['id']}").status_code == 204
    assert client.delete(f"/api/alerts/rules/{rule['id']}").status_code == 404
    assert client.patch(f"/api/alerts/rules/{rule['id']}", json={"threshold": 1}).status_code == 404


@pytest.mark.parametrize("bad", [
    {"threshold": 0},
    {"window_seconds": 10},
    {"window_seconds": 999999},
    {"level": "loud"},
    {"webhook": "file:///etc/passwd"},
    {"webhook": "javascript:alert(1)"},
    {"name": ""},
])
def test_validation_rejects_bad_rules(client, bad):
    assert _create(client, **bad).status_code == 422


def test_patch_rejects_empty_name(client):
    rid = _create(client).json()["id"]
    assert client.patch(f"/api/alerts/rules/{rid}", json={"name": "   "}).status_code == 422


def test_admin_token_guards_changes_but_not_reads(client, monkeypatch):
    monkeypatch.setattr(dash, "ADMIN_TOKEN", "s3cret")
    assert _create(client).status_code == 401
    assert _create(client, headers={"Authorization": "Bearer wrong"}).status_code == 401
    ok = _create(client, headers={"Authorization": "Bearer s3cret"})
    assert ok.status_code == 201
    rid = ok.json()["id"]
    assert client.delete(f"/api/alerts/rules/{rid}").status_code == 401
    assert client.get("/api/alerts/rules").status_code == 200
    assert client.get("/api/alerts/config").json()["authRequired"] is True


def test_events_endpoint_and_page_has_alerts_panel(client):
    assert isinstance(client.get("/api/alerts/events?limit=5").json(), list)
    page = client.get("/").text
    assert 'id="alerts-panel"' in page and "Alert on this search" in page


def test_chart_library_is_served_locally(client):
    r = client.get("/static/chart.umd.min.js")
    assert r.status_code == 200 and "Chart.js v4.4.1" in r.text[:200]
    assert "cdn.jsdelivr.net" not in client.get("/").text
