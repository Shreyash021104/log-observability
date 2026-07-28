"""The structured log line that flows through the whole pipeline:
agent -> ingest API -> Redis Stream -> indexer -> Postgres -> dashboard."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from pydantic import BaseModel, Field

# Severity is a small closed set so aggregation queries ("error rate over 5 min")
# stay cheap and consistent.
LEVELS = ("debug", "info", "warn", "error")


class LogLine(BaseModel):
    time: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    service: str
    level: str = "info"
    message: str
    trace_id: Optional[str] = None  # correlates with distributed traces (Project 4)
    fields: dict[str, str] = Field(default_factory=dict)

    def to_json(self) -> str:
        return self.model_dump_json()

    @classmethod
    def from_json(cls, raw: str | bytes) -> "LogLine":
        return cls.model_validate_json(raw)
