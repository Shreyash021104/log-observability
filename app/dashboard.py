"""Serves the observability UI: volume/error-rate charts, a live buffer-depth
readout, and a full-text log explorer. The HTML is a single embedded page; these
JSON endpoints back it."""
from __future__ import annotations

import hmac
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator

from .bus import Bus
from .config import cfg
from .db import Store
from .model import LEVELS

PAGE = (Path(__file__).parent / "page.html").read_text()
CHART_JS = Path(__file__).parent / "static" / "chart.umd.min.js"

_store: Store | None = None
_bus: Bus | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _store, _bus
    _store = Store(cfg.database_url)
    _store.migrate()
    _bus = Bus(cfg.redis_url, cfg.stream_key, cfg.consumer_group)
    yield
    _store.close()
    _bus.close()


app = FastAPI(title="logpipe-dashboard", lifespan=lifespan)

_RANGES = {"5m": 300, "15m": 900, "1h": 3600, "24h": 86400}


def _window(r: str) -> int:
    return _RANGES.get(r, 900)


@app.get("/", response_class=HTMLResponse)
async def index():
    return PAGE


@app.get("/static/chart.umd.min.js", include_in_schema=False)
async def chart_js():
    return FileResponse(CHART_JS, media_type="application/javascript",
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/stats")
async def stats(range: str = "15m"):
    assert _store is not None and _bus is not None
    window = _window(range)
    now = datetime.now(timezone.utc)
    bucket = max(1, window // 60)
    buckets = _store.volume(now - timedelta(seconds=window), now, bucket)
    return {
        "buckets": buckets,
        "bufferDepth": _bus.pending(),
        "errorsInWindow": _store.error_count(now - timedelta(seconds=window)),
        "bucketSeconds": bucket,
    }


@app.get("/api/search")
async def search(range: str = "15m", q: str = "", service: str = "", level: str = "", limit: int = 100):
    assert _store is not None
    window = _window(range)
    now = datetime.now(timezone.utc)
    return JSONResponse(
        _store.search(
            now - timedelta(seconds=window),
            now + timedelta(minutes=1),
            query=q,
            service=service,
            level=level,
            limit=limit,
        )
    )


@app.get("/api/services")
async def services():
    assert _store is not None
    return JSONResponse(_store.services())


# ---- alert rules -------------------------------------------------------

# Read once at import; tests override it directly.
ADMIN_TOKEN = cfg.admin_token


def require_admin(authorization: str = Header(default="")) -> None:
    """Guard for endpoints that change alert rules. With no LOGSCOPE_ADMIN_TOKEN
    set (the local-dev default, dashboard bound to 127.0.0.1) everything is
    open; once a token is set every change needs it."""
    if not ADMIN_TOKEN:
        return
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(token.strip(), ADMIN_TOKEN):
        raise HTTPException(status_code=401, detail="admin token required")


def _check_webhook(v: Optional[str]) -> Optional[str]:
    if v is None:
        return v
    v = v.strip()
    if not v:
        return ""
    parts = urlsplit(v)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("webhook must be an http(s) URL")
    return v


def _check_level(v: Optional[str]) -> Optional[str]:
    if v is None:
        return v
    v = v.strip().lower()
    if v and v not in LEVELS:
        raise ValueError(f"level must be one of {', '.join(LEVELS)} or empty for any")
    return v


class RuleIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    query: str = Field(default="", max_length=200)
    service: str = Field(default="", max_length=100)
    level: str = ""
    threshold: int = Field(ge=1, le=1_000_000)
    window_seconds: int = Field(default=300, ge=60, le=86_400)
    webhook: str = Field(default="", max_length=500)
    enabled: bool = True

    _lvl = field_validator("level")(_check_level)
    _hook = field_validator("webhook")(_check_webhook)

    @field_validator("name", "query", "service")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()


class RulePatch(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=80)
    query: Optional[str] = Field(default=None, max_length=200)
    service: Optional[str] = Field(default=None, max_length=100)
    level: Optional[str] = None
    threshold: Optional[int] = Field(default=None, ge=1, le=1_000_000)
    window_seconds: Optional[int] = Field(default=None, ge=60, le=86_400)
    webhook: Optional[str] = Field(default=None, max_length=500)
    enabled: Optional[bool] = None

    _lvl = field_validator("level")(_check_level)
    _hook = field_validator("webhook")(_check_webhook)


def _public(rule: dict) -> dict:
    """Webhook URLs (Slack, Discord) are secrets: anyone holding one can post
    to the channel. Never send them back to the browser; show only the host."""
    out = dict(rule)
    hook = out.pop("webhook", "")
    out["webhook_set"] = bool(hook)
    out["webhook_host"] = urlsplit(hook).hostname if hook else ""
    return out


def _with_current_count(rule: dict, now: datetime) -> dict:
    assert _store is not None
    out = _public(rule)
    out["current_count"] = _store.count_matching(
        now - timedelta(seconds=rule["window_seconds"]),
        query=rule["query"], service=rule["service"], level=rule["level"],
    )
    return out


def _bad_query(e: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=f"search query could not be run: {str(e).splitlines()[0]}")


@app.get("/api/alerts/rules")
async def list_rules():
    assert _store is not None
    now = datetime.now(timezone.utc)
    return [_with_current_count(r, now) for r in _store.list_rules()]


@app.post("/api/alerts/rules", status_code=201, dependencies=[Depends(require_admin)])
async def create_rule(rule: RuleIn):
    assert _store is not None
    now = datetime.now(timezone.utc)
    # Run the search once up front so a rule that can never evaluate is
    # rejected now, not silently skipped by the alerter later.
    try:
        _store.count_matching(now - timedelta(seconds=60), query=rule.query,
                              service=rule.service, level=rule.level)
    except Exception as e:  # noqa: BLE001
        raise _bad_query(e)
    return _with_current_count(_store.create_rule(rule.model_dump()), now)


@app.patch("/api/alerts/rules/{rule_id}", dependencies=[Depends(require_admin)])
async def update_rule(rule_id: int, patch: RulePatch):
    assert _store is not None
    changes = patch.model_dump(exclude_unset=True)
    for k in ("name", "query", "service"):
        if isinstance(changes.get(k), str):
            changes[k] = changes[k].strip()
    if changes.get("name") == "":
        raise HTTPException(status_code=422, detail="name cannot be empty")
    if "query" in changes:
        try:
            _store.count_matching(datetime.now(timezone.utc), query=changes["query"])
        except Exception as e:  # noqa: BLE001
            raise _bad_query(e)
    rule = _store.update_rule(rule_id, changes)
    if rule is None:
        raise HTTPException(status_code=404, detail="rule not found")
    return _with_current_count(rule, datetime.now(timezone.utc))


@app.delete("/api/alerts/rules/{rule_id}", status_code=204, dependencies=[Depends(require_admin)])
async def delete_rule(rule_id: int):
    assert _store is not None
    if not _store.delete_rule(rule_id):
        raise HTTPException(status_code=404, detail="rule not found")


@app.get("/api/alerts/events")
async def alert_events(limit: int = 50, rule_id: Optional[int] = None):
    assert _store is not None
    return _store.alert_events(limit=limit, rule_id=rule_id)


@app.get("/api/alerts/config")
async def alerts_config():
    """What the UI needs to render the alerts panel: whether changes need a
    token, and the built-in rule from the environment."""
    return {
        "authRequired": bool(ADMIN_TOKEN),
        "builtin": {
            "threshold": cfg.alert_threshold,
            "window_seconds": cfg.alert_window_seconds,
            "webhook_set": bool(cfg.alert_webhook),
        },
    }


# ---- storage and retention ---------------------------------------------

class RetentionIn(BaseModel):
    # null clears the dashboard value and falls back to RETENTION_DAYS.
    days: Optional[int] = Field(default=None, ge=0, le=3650)


def _storage_view() -> dict:
    assert _store is not None
    days, source = _store.retention(cfg.retention_days)
    out = _store.storage()
    out["retention_days"] = days
    out["retention_source"] = source
    out["env_retention_days"] = cfg.retention_days
    out["last_cleanup"] = _store.get_setting("last_cleanup")
    out["maintenance_interval_seconds"] = cfg.maintenance_interval_seconds
    # When each day will be dropped, so nobody is surprised by a deletion.
    for p in out["partitions"]:
        if p["day"] and days > 0:
            end = datetime.fromisoformat(p["day"]).replace(tzinfo=timezone.utc) + timedelta(days=1)
            p["drops_after"] = (end + timedelta(days=days)).isoformat()
        else:
            p["drops_after"] = None
    return out


@app.get("/api/storage")
async def storage():
    """Disk used by logs, rows per day, oldest log, and the retention policy."""
    return _storage_view()


@app.put("/api/storage/retention", dependencies=[Depends(require_admin)])
async def set_retention(body: RetentionIn):
    """Change how many days of logs are kept (0 = forever). Takes effect at the
    indexer's next cleanup, or right away with POST /api/storage/cleanup."""
    assert _store is not None
    if body.days is None:
        _store.delete_setting("retention_days")
    else:
        _store.set_setting("retention_days", body.days)
    return _storage_view()


@app.post("/api/storage/cleanup", dependencies=[Depends(require_admin)])
async def cleanup_now():
    """Run partition upkeep and retention immediately and report what changed."""
    assert _store is not None
    days, _ = _store.retention(cfg.retention_days)
    result = _store.maintain(days)
    return {"result": result, "storage": _storage_view()}
