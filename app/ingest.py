"""Front door: an HTTP endpoint that accepts batches of structured logs and
pushes them onto the Redis Stream buffer. It does no parsing beyond JSON
decoding and never touches Postgres, so it stays fast and absorbs spikes — the
buffer, not the database, takes the burst."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response

from .bus import Bus
from .config import cfg
from .model import LogLine

_bus: Bus | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _bus
    _bus = Bus(cfg.redis_url, cfg.stream_key, cfg.consumer_group)
    _bus.ensure_group()
    yield
    _bus.close()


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


@app.post("/ingest")
async def ingest(request: Request):
    body = await request.body()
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
