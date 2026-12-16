"""Front door: an HTTP endpoint that accepts batches of structured logs and
pushes them onto the Redis Stream buffer. It does no parsing beyond JSON
decoding and never writes to Postgres, so it stays fast and absorbs spikes; the
buffer, not the database, takes the burst.

API keys: the list of active ingest keys is read from Postgres into memory and
refreshed every few seconds (KeyCache), so checking a key costs no database
round trip on the hot path."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, Request, Response
from fastapi.concurrency import run_in_threadpool

from .bus import Bus
from .config import cfg
from .db import Store
from .keys import KeyCache, extract
from .model import LogLine
from .parsers import FORMATS, parse_lines

_bus: Bus | None = None
_store: Store | None = None
_keys: KeyCache | None = None
# Read once at import; tests override it directly.
REQUIRE_KEY = cfg.require_ingest_key


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _bus, _store, _keys
    _bus = Bus(cfg.redis_url, cfg.stream_key, cfg.consumer_group)
    _bus.ensure_group()
    _store = Store(cfg.database_url)
    _keys = KeyCache(_store.active_key_hashes, ttl_seconds=cfg.key_cache_seconds,
                     on_used=_store.touch_keys)
    yield
    _bus.close()
    _store.close()


def _deny(status: int, msg: str) -> Response:
    return Response(json.dumps({"detail": msg}), status_code=status, media_type="application/json",
                    headers={"WWW-Authenticate": "Bearer"} if status == 401 else None)


async def _auth_error(authorization: str, x_api_key: str) -> Response | None:
    """None if the request may ingest, else the error response to send."""
    assert _keys is not None
    await run_in_threadpool(_keys.refresh)
    if not _keys.ready:
        # We cannot tell whether keys are required. Fail closed with 503: the
        # agent keeps the batch and retries, so nothing is lost.
        return _deny(503, "api key list unavailable (is Postgres up?); retry")
    if not (REQUIRE_KEY or _keys.has_keys("ingest")):
        return None  # no ingest keys yet: open, as before
    key = extract(authorization, x_api_key)
    if not key:
        return _deny(401, "ingest API key required (Authorization: Bearer <key> or X-API-Key)")
    if not _keys.check("ingest", key):
        return _deny(401, "invalid or revoked ingest API key")
    return None


app = FastAPI(title="logpipe-ingest", lifespan=lifespan)


@app.get("/health")
async def health():
    return {"ok": True}


def _parse(body: bytes) -> tuple[list[LogLine], list[str]]:
    """Accept a JSON array of log lines OR newline-delimited JSON (NDJSON),
    which is what most log agents emit.

    Each line is validated on its own: one malformed line is reported back
    instead of failing the whole batch, so a single bad line from one app can't
    make the agent's entire batch bounce. Returns (accepted, errors)."""
    text = body.strip()
    if not text:
        return [], []
    good: list[LogLine] = []
    errors: list[str] = []
    if text[:1] == b"[":
        items = json.loads(text)  # a broken array is a client bug -> 400
        if not isinstance(items, list):
            raise ValueError("expected a JSON array")
        for i, x in enumerate(items):
            try:
                good.append(LogLine.model_validate(x))
            except Exception as e:  # noqa: BLE001
                errors.append(f"item {i}: {_short(e)}")
        return good, errors
    for i, raw in enumerate(text.split(b"\n")):
        raw = raw.strip()
        if not raw:
            continue
        try:
            good.append(LogLine.from_json(raw))
        except Exception as e:  # noqa: BLE001
            errors.append(f"line {i}: {_short(e)}")
    return good, errors


def _short(e: Exception) -> str:
    return str(e).splitlines()[0][:200]


MAX_REPORTED_ERRORS = 20
MAX_RAW_BODY = 5 * 1024 * 1024


def _parse_raw(body: bytes, fmt: str, service: str, multiline: bool) -> list[LogLine]:
    """Raw mode (`?format=...`): any text, one log per line (stack traces
    joined), parsed like the agent does. Nothing is rejected."""
    text = body.decode("utf-8", errors="replace")
    return parse_lines(text.split("\n"), fmt, service, multiline=multiline)


@app.post("/ingest")
async def ingest(request: Request, authorization: str = Header(default=""),
                 x_api_key: str = Header(default=""), format: str = "", service: str = "",
                 multiline: bool = True):
    denied = await _auth_error(authorization, x_api_key)
    if denied is not None:
        return denied
    body = await request.body()
    if format:
        if format not in FORMATS:
            return Response(json.dumps({"detail": f"unknown format; use one of {', '.join(FORMATS)}"}),
                            status_code=400, media_type="application/json")
        if len(body) > MAX_RAW_BODY:
            return Response(json.dumps({"detail": "body too large (max 5 MB per request)"}),
                            status_code=413, media_type="application/json")
        svc = (service or "unknown").strip()[:200] or "unknown"
        lines = await run_in_threadpool(_parse_raw, body, format, svc, multiline)
        assert _bus is not None
        if lines:
            _bus.publish_batch([l.to_json() for l in lines])
        return Response(json.dumps({"accepted": len(lines)}), status_code=202,
                        media_type="application/json")
    try:
        lines, errors = _parse(body)
    except Exception as e:  # noqa: BLE001 - surface parse errors to the client
        return Response(f"bad request: {e}", status_code=400)
    if errors and not lines:
        # Nothing usable at all: tell the client plainly.
        return Response(
            json.dumps({"accepted": 0, "rejected": len(errors), "errors": errors[:MAX_REPORTED_ERRORS]}),
            status_code=400,
            media_type="application/json",
        )
    assert _bus is not None
    _bus.publish_batch([l.to_json() for l in lines])
    payload: dict = {"accepted": len(lines)}
    if errors:
        payload.update(rejected=len(errors), errors=errors[:MAX_REPORTED_ERRORS])
    return Response(json.dumps(payload), status_code=202, media_type="application/json")
