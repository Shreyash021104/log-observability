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


def _parse(body: bytes) -> list[LogLine]:
    """Accept a JSON array of log lines OR newline-delimited JSON (NDJSON),
    which is what most log agents emit."""
    text = body.strip()
    if not text:
        return []
    if text[:1] == b"[":
        return [LogLine.model_validate(x) for x in json.loads(text)]
    lines = []
    for raw in text.split(b"\n"):
        raw = raw.strip()
        if raw:
            lines.append(LogLine.from_json(raw))
    return lines


@app.post("/ingest")
async def ingest(request: Request):
    body = await request.body()
    try:
        lines = _parse(body)
    except Exception as e:  # noqa: BLE001 - surface parse errors to the client
        return Response(f"bad request: {e}", status_code=400)
    assert _bus is not None
    _bus.publish_batch([l.to_json() for l in lines])
    return Response(
        json.dumps({"accepted": len(lines)}),
        status_code=202,
        media_type="application/json",
    )
