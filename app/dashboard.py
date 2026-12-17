"""Serves the observability UI: volume/error-rate charts, a live buffer-depth
readout, and a full-text log explorer. The HTML is a single embedded page; these
JSON endpoints back it."""
from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator

from . import keys as apikeys
from .bus import Bus
from .config import cfg
from .db import Store
from .limits import BURST_SECONDS, OPEN_SENDER, Limiter, seconds_until_reset, sender_for_key
from .model import LEVELS
from .parsers import FORMATS, parse_record_with_format, split_records
from .tail import Tailer, sse

PAGE = (Path(__file__).parent / "page.html").read_text()
CHART_JS = Path(__file__).parent / "static" / "chart.umd.min.js"

_store: Store | None = None
_bus: Bus | None = None
_keys: apikeys.KeyCache | None = None
_limiter: Limiter | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _store, _bus, _keys, _limiter
    _store = Store(cfg.database_url)
    _store.migrate()
    _bus = Bus(cfg.redis_url, cfg.stream_key, cfg.consumer_group)
    _limiter = Limiter(_bus.r)
    _keys = apikeys.KeyCache(_store.active_key_hashes, ttl_seconds=cfg.key_cache_seconds,
                             on_used=_store.touch_keys)
    yield
    _store.close()
    _bus.close()


app = FastAPI(title="logpipe-dashboard", lifespan=lifespan)

# Read once at import; tests override it directly.
ADMIN_TOKEN = cfg.admin_token


async def require_read(authorization: str = Header(default=""),
                       x_api_key: str = Header(default="")) -> None:
    """Guard for every endpoint that returns log data. Open while no read keys
    exist (the local default); once one exists, a read key or the admin token
    is needed."""
    assert _keys is not None
    await run_in_threadpool(_keys.refresh)
    if not _keys.ready:
        raise HTTPException(status_code=503, detail="api key list unavailable; retry")
    key = apikeys.extract(authorization, x_api_key)
    if apikeys.matches_admin(key, ADMIN_TOKEN):
        return
    if not _keys.has_keys("read"):
        return
    if not key:
        raise HTTPException(status_code=401, detail="read API key required",
                            headers={"WWW-Authenticate": "Bearer"})
    if not _keys.check("read", key):
        raise HTTPException(status_code=401, detail="invalid or revoked read API key",
                            headers={"WWW-Authenticate": "Bearer"})


Read = [Depends(require_read)]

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


@app.get("/api/stats", dependencies=Read)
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


MAX_FIELD_FILTERS = 10
MAX_FIELD_KEY = 100
MAX_FIELD_VALUE = 500
MAX_TRACE_ID = 200


def parse_field_filters(items: list[str], what: str = "field") -> dict[str, str]:
    """Turn ["status=500", "region=eu"] into {"status": "500", "region": "eu"}.
    Values may contain "="; only the first one splits key from value."""
    if len(items) > MAX_FIELD_FILTERS:
        raise HTTPException(status_code=422, detail=f"at most {MAX_FIELD_FILTERS} {what} filters")
    out: dict[str, str] = {}
    for item in items:
        key, sep, value = item.partition("=")
        key = key.strip()
        if not sep or not key:
            raise HTTPException(status_code=422, detail=f"{what} filter must look like key=value, got {item[:60]!r}")
        if len(key) > MAX_FIELD_KEY or len(value) > MAX_FIELD_VALUE:
            raise HTTPException(status_code=422, detail=f"{what} filter too long")
        if key in out and out[key] != value:
            raise HTTPException(status_code=422, detail=f"two different values for field {key!r} can never both match")
        out[key] = value
    return out


def _check_trace(trace: str) -> str:
    trace = trace.strip()
    if len(trace) > MAX_TRACE_ID:
        raise HTTPException(status_code=422, detail="trace id too long")
    return trace


@app.get("/api/search", dependencies=Read)
async def search(range: str = "15m", q: str = "", service: str = "", level: str = "", limit: int = 100,
                 trace: str = "", field: list[str] = Query(default=[]),
                 exclude: list[str] = Query(default=[])):
    """Log explorer search. `field=key=value` keeps logs whose field has that
    value, `exclude=key=value` drops them (both repeatable); `trace` keeps one
    trace's logs."""
    assert _store is not None
    window = _window(range)
    now = datetime.now(timezone.utc)
    try:
        rows = _store.search(
            now - timedelta(seconds=window),
            now + timedelta(minutes=1),
            query=q,
            service=service,
            level=level,
            limit=limit,
            trace_id=_check_trace(trace),
            fields=parse_field_filters(field),
            exclude=parse_field_filters(exclude, "exclude"),
        )
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise _bad_query(e)
    return JSONResponse(rows)


def _parse_ts(ts: str) -> Optional[datetime]:
    if not ts:
        return None
    try:
        out = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=422, detail="ts must be an ISO 8601 timestamp")
    return out if out.tzinfo else out.replace(tzinfo=timezone.utc)


def _load_log(log_id: int, ts: str) -> dict:
    assert _store is not None
    row = _store.get_log(log_id, _parse_ts(ts))
    if row is None:
        # Most likely dropped by retention since the link was made.
        raise HTTPException(status_code=404, detail="log not found (it may have been removed by retention)")
    return row


@app.get("/api/logs/{log_id}", dependencies=Read)
async def get_log(log_id: int, ts: str = ""):
    """One log with all its fields. Pass `ts` (from the search result) so only
    that day's partition is read."""
    return _load_log(log_id, ts)


@app.get("/api/logs/{log_id}/context", dependencies=Read)
async def log_context(log_id: int, ts: str = "", before: int = 25, after: int = 25,
                      scope: str = "service"):
    """Lines logged just before and after one log, oldest first. scope=service
    (default) keeps the same service; scope=all interleaves every service."""
    assert _store is not None
    if scope not in ("service", "all"):
        raise HTTPException(status_code=422, detail="scope must be 'service' or 'all'")
    anchor = _load_log(log_id, ts)
    return _store.log_context(anchor, before=before, after=after, same_service=scope == "service")


@app.get("/api/traces/{trace_id}", dependencies=Read)
async def get_trace(trace_id: str, limit: int = 1000):
    """Every log of one trace across services, oldest first, with a summary.
    Not limited by the time range: a trace is shown whole while it is retained."""
    assert _store is not None
    trace_id = _check_trace(trace_id)
    if not trace_id:
        raise HTTPException(status_code=422, detail="trace id required")
    return _store.trace(trace_id, limit=limit)


@app.get("/api/services", dependencies=Read)
async def services():
    assert _store is not None
    return JSONResponse(_store.services())


# ---- live tail -----------------------------------------------------------
# Server-Sent Events over plain HTTP, not a WebSocket: it passes through
# ordinary reverse proxies, and the browser can send the read key in a header.

TAIL_POLL_SECONDS = 1.0
TAIL_KEEPALIVE_SECONDS = 15.0
TAIL_MAX_SECONDS = 3600          # a stream ends after an hour; clients resume with `after`
TAIL_MAX_STREAMS = 20            # open tails per dashboard process
_tails_open = 0


@app.get("/api/tail", dependencies=Read)
async def tail(request: Request, q: str = "", service: str = "", level: str = "", trace: str = "",
               field: list[str] = Query(default=[]), exclude: list[str] = Query(default=[]),
               backlog: int = 50, after: Optional[int] = None, max_seconds: float = TAIL_MAX_SECONDS):
    """Follow new logs matching the explorer filters as they are indexed.

    Events: `hello` (cursor and filters), `logs` ({cursor, logs: [...]}, oldest
    first), `skipped` ({cursor, count}) when more matched than can be shown,
    and `end` when the stream reaches its time limit. Pass the last cursor as
    `after` to resume with no gap and no repeats."""
    assert _store is not None
    if level and level not in LEVELS:
        raise HTTPException(status_code=422, detail=f"level must be one of {', '.join(LEVELS)}")
    if len(q) > 500:
        raise HTTPException(status_code=422, detail="search too long")
    if after is not None and after < 0:
        raise HTTPException(status_code=422, detail="after must be a log id (0 or more)")
    filters = {
        "query": q.strip(), "service": service, "level": level, "trace_id": _check_trace(trace),
        "fields": parse_field_filters(field), "exclude": parse_field_filters(exclude, "exclude"),
    }
    if _tails_open >= TAIL_MAX_STREAMS:
        raise HTTPException(status_code=429, detail=f"too many live tails open (max {TAIL_MAX_STREAMS})",
                            headers={"Retry-After": "10"})
    tailer = Tailer(_store, filters)
    try:
        first = await run_in_threadpool(tailer.start, backlog, after)
    except Exception as e:  # noqa: BLE001
        raise _bad_query(e)
    limit = max(0.0, min(max_seconds, TAIL_MAX_SECONDS))

    async def events():
        global _tails_open
        _tails_open += 1   # counted while the stream runs, so a stream that never starts never leaks a slot
        try:
            started = last_sent = time.monotonic()
            yield sse("hello", {"cursor": tailer.cursor, "pollSeconds": TAIL_POLL_SECONDS,
                                "maxPerSecond": tailer.max_per_poll})
            if first:
                yield sse("logs", {"cursor": tailer.cursor, "logs": first, "backlog": True})
            while time.monotonic() - started < limit:
                await asyncio.sleep(TAIL_POLL_SECONDS)
                if await request.is_disconnected():
                    return
                try:
                    rows, skipped = await run_in_threadpool(tailer.poll)
                except Exception as e:  # noqa: BLE001 - e.g. Postgres restarting; keep the stream
                    yield sse("error", {"detail": str(e)[:200]})
                    continue
                if skipped:
                    yield sse("skipped", {"cursor": tailer.cursor, "count": skipped,
                                          "approx": tailer.last_skip_approx})
                if rows:
                    yield sse("logs", {"cursor": tailer.cursor, "logs": rows})
                if rows or skipped:
                    last_sent = time.monotonic()
                elif time.monotonic() - last_sent >= TAIL_KEEPALIVE_SECONDS:
                    yield ": keepalive\n\n"
                    last_sent = time.monotonic()
            yield sse("end", {"cursor": tailer.cursor, "reason": "time limit", "sent": tailer.sent,
                              "skipped": tailer.skipped})
        finally:
            _tails_open -= 1

    return StreamingResponse(events(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",     # nginx: send each event right away
    })


# ---- log sources: preview how lines will be parsed ---------------------

PREVIEW_MAX_BYTES = 64 * 1024
PREVIEW_MAX_RECORDS = 200


class PreviewIn(BaseModel):
    text: str = Field(max_length=PREVIEW_MAX_BYTES)
    format: str = "auto"
    service: str = Field(default="my-app", max_length=200)
    multiline: bool = True

    @field_validator("format")
    @classmethod
    def _fmt(cls, v: str) -> str:
        if v not in FORMATS:
            raise ValueError(f"format must be one of {', '.join(FORMATS)}")
        return v


def _preview(body: PreviewIn) -> dict:
    service = body.service.strip() or "my-app"
    lines = body.text.split("\n")
    recs = split_records(lines, body.multiline)
    out = []
    for text in recs[:PREVIEW_MAX_RECORDS]:
        line, used = parse_record_with_format(text, body.format, service)
        d = line.model_dump(mode="json")
        d["format"] = used
        d["lines"] = text.count("\n") + 1
        out.append(d)
    counts: dict[str, int] = {}
    for r in out:
        counts[r["format"]] = counts.get(r["format"], 0) + 1
    return {"lines_in": sum(1 for l in lines if l.strip()), "records": out,
            "total_records": len(recs), "formats": counts}


@app.post("/api/sources/preview", dependencies=Read)
async def preview_source(body: PreviewIn):
    """Show how pasted log lines will be parsed (nothing is stored)."""
    return await run_in_threadpool(_preview, body)


@app.get("/api/sources/formats")
async def source_formats():
    return {"formats": list(FORMATS)}


# ---- alert rules -------------------------------------------------------


def require_admin(authorization: str = Header(default="")) -> None:
    """Guard for endpoints that change alert rules. With no LOGSCOPE_ADMIN_TOKEN
    set (the local-dev default, dashboard bound to 127.0.0.1) everything is
    open; once a token is set every change needs it."""
    if not ADMIN_TOKEN:
        return
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not apikeys.matches_admin(token.strip(), ADMIN_TOKEN):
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


def _check_fields(v: Optional[dict]) -> Optional[dict]:
    if v is None:
        return v
    if len(v) > MAX_FIELD_FILTERS:
        raise ValueError(f"at most {MAX_FIELD_FILTERS} field filters")
    out = {}
    for k, val in v.items():
        k = k.strip()
        if not k or len(k) > MAX_FIELD_KEY or len(val) > MAX_FIELD_VALUE:
            raise ValueError("field names must be 1 to 100 characters, values up to 500")
        out[k] = val
    return out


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
    fields: dict[str, str] = Field(default_factory=dict)

    _lvl = field_validator("level")(_check_level)
    _flds = field_validator("fields")(_check_fields)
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
    fields: Optional[dict[str, str]] = None

    _lvl = field_validator("level")(_check_level)
    _flds = field_validator("fields")(_check_fields)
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
        fields=rule.get("fields") or None,
    )
    return out


def _bad_query(e: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=f"search query could not be run: {str(e).splitlines()[0]}")


@app.get("/api/alerts/rules", dependencies=Read)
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


@app.get("/api/alerts/events", dependencies=Read)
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


@app.get("/api/storage", dependencies=Read)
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


# ---- API keys ------------------------------------------------------------

def require_key_admin(authorization: str = Header(default="")) -> None:
    """Managing keys always needs the admin token. Without one configured,
    anyone who can reach the dashboard could mint or revoke keys, which would
    make the keys pointless, so key management is refused until it is set."""
    if not ADMIN_TOKEN:
        raise HTTPException(
            status_code=403,
            detail="set LOGSCOPE_ADMIN_TOKEN and restart to manage API keys",
        )
    require_admin(authorization)


class KeyIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    scope: str

    @field_validator("name")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("name cannot be empty")
        return v

    @field_validator("scope")
    @classmethod
    def _scope(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in apikeys.SCOPES:
            raise ValueError(f"scope must be one of {', '.join(apikeys.SCOPES)}")
        return v


def _auth_view() -> dict:
    assert _keys is not None
    _keys.refresh(force=True)
    return {
        "adminTokenSet": bool(ADMIN_TOKEN),
        "ingestLocked": cfg.require_ingest_key or _keys.has_keys("ingest"),
        "requireIngestKey": cfg.require_ingest_key,
        "readLocked": _keys.has_keys("read"),
    }


@app.get("/api/auth")
async def auth_status():
    """Public: what the UI needs to know to ask for the right credential."""
    return await run_in_threadpool(_auth_view)


@app.get("/api/keys", dependencies=[Depends(require_key_admin)])
async def list_keys():
    assert _store is not None
    return {"keys": _store.list_keys(), **(await run_in_threadpool(_auth_view))}


@app.post("/api/keys", status_code=201, dependencies=[Depends(require_key_admin)])
async def create_key(body: KeyIn):
    """Create a key. The response is the only time the full key is shown."""
    assert _store is not None
    key = apikeys.generate()
    row = _store.create_key(body.name, body.scope, apikeys.display_prefix(key), apikeys.hash_key(key))
    await run_in_threadpool(_auth_view)  # refresh this process's cache now
    return {**row, "key": key}


@app.delete("/api/keys/{key_id}", dependencies=[Depends(require_key_admin)])
async def revoke_key(key_id: int):
    """Revoke a key. This dashboard stops accepting it at once; the ingest API
    within KEY_CACHE_SECONDS (default 5)."""
    assert _store is not None
    row = _store.revoke_key(key_id)
    if row is None:
        raise HTTPException(status_code=404, detail="key not found")
    await run_in_threadpool(_auth_view)
    return row


# ---- ingest usage and limits ---------------------------------------------

MAX_RATE_LIMIT = 1_000_000          # lines per second
MAX_DAILY_QUOTA = 1_000_000_000_000  # lines per day


class LimitsIn(BaseModel):
    """Per-key limits. null or 0 removes a limit."""
    rate_limit: Optional[int] = Field(default=None, ge=0, le=MAX_RATE_LIMIT)
    daily_quota: Optional[int] = Field(default=None, ge=0, le=MAX_DAILY_QUOTA)


def _usage_view() -> dict:
    """Who is sending how much: one row per ingest key (active, or revoked but
    sent today) plus "no key" while ingest is open or keyless lines arrived
    today. Names only, never key prefixes, since read keys can see this."""
    assert _store is not None and _limiter is not None and _keys is not None
    _keys.refresh()
    ingest_keys = [k for k in _store.list_keys() if k["scope"] == "ingest"]
    senders = [sender_for_key(k["id"]) for k in ingest_keys] + [OPEN_SENDER]
    usage = _limiter.usage(senders)
    open_now = not (cfg.require_ingest_key or _keys.has_keys("ingest"))
    rows = []
    for k in ingest_keys:
        u = usage[sender_for_key(k["id"])]
        if not k["active"] and not (u["today"] or u["throttledToday"]):
            continue
        rows.append({"sender": sender_for_key(k["id"]), "keyId": k["id"], "name": k["name"],
                     "active": k["active"], "rateLimit": k["rate_limit"] or 0,
                     "dailyQuota": k["daily_quota"] or 0, **u})
    u = usage[OPEN_SENDER]
    if open_now or u["today"] or u["throttledToday"]:
        rows.append({"sender": OPEN_SENDER, "keyId": None, "name": "No key (open ingest)",
                     "active": open_now, "rateLimit": cfg.open_rate_limit,
                     "dailyQuota": cfg.open_daily_quota, **u})
    for r in rows:
        r["quotaUsedPct"] = round(100 * r["today"] / r["dailyQuota"], 1) if r["dailyQuota"] else None
    return {
        "senders": rows,
        "totalToday": sum(r["today"] for r in rows),
        "lastHour": sum(sum(r["perMinute"]) for r in rows),
        "throttledToday": sum(r["throttledToday"] for r in rows),
        "resetsInSeconds": seconds_until_reset(datetime.now(timezone.utc).timestamp()),
        "burstSeconds": BURST_SECONDS,
    }


@app.get("/api/usage", dependencies=Read)
async def ingest_usage():
    """Lines sent today and per minute for the last hour, per sender, with
    each sender's limits and how often it was throttled today."""
    try:
        return await run_in_threadpool(_usage_view)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 - Redis down: say so, do not 500 the page
        raise HTTPException(status_code=503, detail=f"usage unavailable ({type(e).__name__})")


@app.put("/api/keys/{key_id}/limits", dependencies=[Depends(require_key_admin)])
async def set_key_limits(key_id: int, body: LimitsIn):
    """Set an ingest key's rate limit (lines/second) and daily quota (lines
    per UTC day). The ingest API applies it within KEY_CACHE_SECONDS."""
    assert _store is not None
    key = next((k for k in _store.list_keys() if k["id"] == key_id), None)
    if key is None:
        raise HTTPException(status_code=404, detail="key not found")
    if key["scope"] != "ingest":
        raise HTTPException(status_code=422, detail="limits apply to ingest keys only")
    if not key["active"]:
        raise HTTPException(status_code=409, detail="key is revoked")
    row = _store.set_key_limits(key_id, body.rate_limit or None, body.daily_quota or None)
    await run_in_threadpool(_auth_view)  # refresh this process's cache now
    return row
