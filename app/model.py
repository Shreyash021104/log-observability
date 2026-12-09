"""The structured log line that flows through the whole pipeline:
agent -> ingest API -> Redis Stream -> indexer -> Postgres -> dashboard."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from pydantic import BaseModel, Field, model_validator

# Severity is a small closed set so aggregation queries ("error rate over 5 min")
# stay cheap and consistent.
LEVELS = ("debug", "info", "warn", "error")

# Real loggers disagree on level names (Python says WARNING, syslog says crit,
# Go's zap says fatal/panic). Map the common spellings onto the closed set so
# an "ERROR" from one app and an "error" from another count as the same thing
# in charts and alerts.
_LEVEL_ALIASES = {
    "trace": "debug", "debug": "debug", "dbg": "debug",
    "info": "info", "information": "info", "informational": "info", "notice": "info",
    "warn": "warn", "warning": "warn", "wrn": "warn",
    "error": "error", "err": "error", "fatal": "error", "critical": "error",
    "crit": "error", "panic": "error", "alert": "error", "emerg": "error",
    "emergency": "error", "severe": "error",
}


def normalize_level(raw: str) -> str | None:
    """Return the canonical level for a raw level name, or None if unknown."""
    return _LEVEL_ALIASES.get((raw or "").strip().lower())


class LogLine(BaseModel):
    time: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    service: str
    level: str = "info"
    message: str
    trace_id: Optional[str] = None  # correlates with distributed traces
    fields: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _canonical_level(self) -> "LogLine":
        canon = normalize_level(self.level)
        if canon is None:
            # Unknown level: keep the original so nothing is lost, but file it
            # under "info" so it never inflates the error rate.
            self.fields = {**self.fields, "original_level": self.level}
            canon = "info"
        self.level = canon
        return self

    def to_json(self) -> str:
        return self.model_dump_json()

    @classmethod
    def from_json(cls, raw: str | bytes) -> "LogLine":
        return cls.model_validate_json(raw)
