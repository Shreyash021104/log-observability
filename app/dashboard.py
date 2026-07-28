"""Serves the observability UI: volume/error-rate charts, a live buffer-depth
readout, and a full-text log explorer. The HTML is a single embedded page; these
JSON endpoints back it."""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from .bus import Bus
from .config import cfg
from .db import Store

PAGE = (Path(__file__).parent / "page.html").read_text()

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
