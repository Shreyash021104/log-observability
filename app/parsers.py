"""Turn the log lines real programs write into LogScope's structured LogLine.

Before this module the agent shipped every line as-is and the ingest API only
accepted LogScope's own JSON shape, so a plain-text, nginx, Docker or pino line
was rejected and skipped. Now each line is parsed on the way in:

    json     any JSON object. Common key names from popular loggers are mapped
             (pino/bunyan, zap, logrus, winston, structlog, journald -o json).
    docker   Docker's json-file driver: {"log": ..., "stream": ..., "time": ...}.
             The inner `log` text is parsed again, so JSON apps inside
             containers keep their fields.
    logfmt   key=value pairs (Go, Heroku, many CLIs).
    nginx    nginx/Apache "combined" access logs. 5xx -> error, 4xx -> warn.
    syslog   "Dec 16 12:00:00 host prog[123]: message" (BSD syslog files).
    text     anything else: an optional leading timestamp and level word are
             recognised; the rest is the message. Never rejected.
    auto     (default) picks the right one per line, in the order above.

Multiline records (Python tracebacks, Java stack traces) are joined by
`Assembler` so one exception is one log, not forty.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from .model import LogLine, normalize_level

FORMATS = ("auto", "json", "docker", "logfmt", "nginx", "syslog", "text")

MAX_FIELDS = 50
MAX_FIELD_VALUE = 1024
MAX_MESSAGE = 32 * 1024
MAX_RECORD_LINES = 500

# --- key name mapping for JSON and logfmt ---------------------------------

MESSAGE_KEYS = ("message", "msg", "MESSAGE", "event", "log", "text")
LEVEL_KEYS = ("level", "lvl", "severity", "log.level", "levelname", "loglevel", "PRIORITY", "status_text")
TIME_KEYS = ("time", "ts", "timestamp", "@timestamp", "t", "datetime", "asctime",
             "__REALTIME_TIMESTAMP")
SERVICE_KEYS = ("service", "service.name", "app", "application", "name", "logger_name",
                "SYSLOG_IDENTIFIER", "_SYSTEMD_UNIT", "container_name")
TRACE_KEYS = ("trace_id", "traceId", "trace.id", "traceID", "dd.trace_id", "trace")

# Syslog / journald PRIORITY (0 emerg ... 7 debug).
_SYSLOG_PRIORITY = {0: "error", 1: "error", 2: "error", 3: "error", 4: "warn",
                    5: "info", 6: "info", 7: "debug"}


def _numeric_level(v: float, key: str) -> Optional[str]:
    if key == "PRIORITY" or 0 <= v <= 7:
        return _SYSLOG_PRIORITY.get(int(v))
    # pino / bunyan: 10 trace, 20 debug, 30 info, 40 warn, 50 error, 60 fatal
    if v >= 50:
        return "error"
    if v >= 40:
        return "warn"
    if v >= 30:
        return "info"
    return "debug"


def _level_of(v, key: str) -> Optional[str]:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return _numeric_level(float(v), key)
    if isinstance(v, str):
        s = v.strip()
        if s.isdigit():
            return _numeric_level(float(s), key)
        return normalize_level(s)
    return None


def parse_time(v) -> Optional[datetime]:
    """ISO 8601 strings, epoch seconds/ms/us/ns (int, float or digit string)."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        if re.fullmatch(r"\d+(\.\d+)?", s):
            return parse_time(float(s))
        s = s.replace(",", ".", 1) if re.match(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d,\d", s) else s
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        # Python's fromisoformat takes at most 6 fraction digits; Docker writes 9.
        s = re.sub(r"(\.\d{6})\d+", r"\1", s)
        try:
            d = datetime.fromisoformat(s)
        except ValueError:
            return None
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    if isinstance(v, (int, float)):
        x = float(v)
        if x <= 0:
            return None
        while x > 1e11:  # ms, us or ns -> seconds
            x /= 1000.0
        try:
            return datetime.fromtimestamp(x, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    return None


def _scalar(v) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, str):
        return v[:MAX_FIELD_VALUE]
    if isinstance(v, (bool, int, float)):
        return json.dumps(v)
    return json.dumps(v, separators=(",", ":"), default=str)[:MAX_FIELD_VALUE]


def _flatten(d: dict, prefix: str = "", out: Optional[dict] = None, depth: int = 0) -> dict:
    out = {} if out is None else out
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict) and depth < 2 and v:
            _flatten(v, key + ".", out, depth + 1)
        else:
            out[key] = v
    return out


def _take(d: dict, keys) -> tuple[Optional[str], object]:
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return k, d.pop(k)
    return None, None


def from_mapping(obj: dict, service: str) -> dict:
    """Map a decoded JSON or logfmt object onto LogLine fields. Unknown keys
    become string fields. A line that is already LogScope-shaped maps onto
    itself unchanged."""
    obj = dict(obj)
    nested = obj.pop("fields", None)  # LogScope's own shape: keep keys as-is
    d = _flatten(obj)
    if isinstance(nested, dict):
        d = {**nested, **d}
    out: dict = {}
    k, msg = _take(d, MESSAGE_KEYS)
    out["message"] = (msg if isinstance(msg, str) else _scalar(msg) or "")[:MAX_MESSAGE]
    if isinstance(msg, str) and k == "log":
        out["message"] = msg.rstrip("\n")
    lk, lv = _take(d, LEVEL_KEYS)
    lvl = _level_of(lv, lk or "") if lk else None
    if lk and lvl is None:
        d["original_level"] = lv
    out["level"] = lvl or "info"
    tk, tv = _take(d, TIME_KEYS)
    ts = parse_time(tv)
    if ts is not None:
        out["time"] = ts
    elif tk:
        d[tk] = tv
    sk, sv = _take(d, SERVICE_KEYS)
    out["service"] = (str(sv) if sv is not None else service)[:200] or service
    _, tr = _take(d, TRACE_KEYS)
    if tr is not None:
        out["trace_id"] = str(tr)[:200]
    fields: dict[str, str] = {}
    for key, v in d.items():
        if len(fields) >= MAX_FIELDS:
            fields["truncated_fields"] = "true"
            break
        s = _scalar(v)
        if s is not None and key:
            fields[str(key)[:100]] = s
    out["fields"] = fields
    return out


# --- per-format parsers ---------------------------------------------------

def _json_obj(line: str) -> Optional[dict]:
    if not line.startswith("{"):
        return None
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def is_docker(obj: dict) -> bool:
    return isinstance(obj.get("log"), str) and "stream" in obj and "time" in obj


def parse_docker(obj: dict, service: str) -> dict:
    inner = obj["log"].rstrip("\n")
    rec = parse_one(inner, "auto", service, allow_docker=False)
    if "time" not in rec or rec.get("_guessed_time"):
        ts = parse_time(obj.get("time"))
        if ts is not None:
            rec["time"] = ts
    rec.pop("_guessed_time", None)
    rec["fields"] = {**rec.get("fields", {}), "stream": str(obj.get("stream"))}
    for k, v in (obj.get("attrs") or {}).items():
        rec["fields"].setdefault(str(k), _scalar(v) or "")
    return rec


_LOGFMT = re.compile(r'([A-Za-z_@][\w.\-/@]*)=("(?:[^"\\]|\\.)*"|\S*)')


def parse_logfmt_pairs(line: str) -> Optional[dict]:
    pairs = _LOGFMT.findall(line)
    if len(pairs) < 2 or not line.lstrip().startswith(pairs[0][0] + "="):
        return None
    out = {}
    for k, v in pairs:
        if v.startswith('"') and v.endswith('"') and len(v) >= 2:
            try:
                v = json.loads(v)
            except ValueError:
                v = v[1:-1]
        out[k] = v
    return out


# nginx / Apache "combined": ip - user [time] "req" status bytes "ref" "ua"
_COMBINED = re.compile(
    r'^(?P<remote_addr>\S+) \S+ (?P<remote_user>\S+) \[(?P<time>[^\]]+)\] '
    r'"(?P<request>[^"]*)" (?P<status>\d{3}) (?P<bytes>\d+|-)'
    r'(?: "(?P<referer>[^"]*)" "(?P<user_agent>[^"]*)")?(?P<rest>.*)$'
)


def parse_nginx(line: str, service: str) -> Optional[dict]:
    m = _COMBINED.match(line)
    if not m:
        return None
    g = m.groupdict()
    try:
        ts = datetime.strptime(g["time"], "%d/%b/%Y:%H:%M:%S %z")
    except ValueError:
        ts = None
    status = int(g["status"])
    parts = g["request"].split(" ")
    fields = {"remote_addr": g["remote_addr"], "status": g["status"], "bytes": g["bytes"]}
    if len(parts) >= 2:
        fields["method"], fields["path"] = parts[0], parts[1][:MAX_FIELD_VALUE]
    if g.get("referer") and g["referer"] != "-":
        fields["referer"] = g["referer"][:MAX_FIELD_VALUE]
    if g.get("user_agent"):
        fields["user_agent"] = g["user_agent"][:MAX_FIELD_VALUE]
    if g["remote_user"] != "-":
        fields["remote_user"] = g["remote_user"]
    rest = (g.get("rest") or "").strip()
    if rest:
        fields["extra"] = rest[:MAX_FIELD_VALUE]
    rec = {
        "service": service,
        "level": "error" if status >= 500 else "warn" if status >= 400 else "info",
        "message": f'{g["request"]} {status}'.strip(),
        "fields": fields,
    }
    if ts:
        rec["time"] = ts
    return rec


_SYSLOG = re.compile(
    r"^(?P<time>[A-Z][a-z]{2} [ \d]\d \d\d:\d\d:\d\d) (?P<host>\S+) "
    r"(?P<prog>[^\s:\[]+)(?:\[(?P<pid>\d+)\])?: ?(?P<msg>.*)$"
)


def parse_syslog(line: str, service: str, now: Optional[datetime] = None) -> Optional[dict]:
    m = _SYSLOG.match(line)
    if not m:
        return None
    now = now or datetime.now(timezone.utc)
    rec = parse_text(m["msg"], m["prog"] or service)
    try:
        ts = datetime.strptime(f"{now.year} {m['time']}", "%Y %b %d %H:%M:%S").replace(tzinfo=timezone.utc)
        if ts > now.replace(microsecond=0) and (ts - now).days > 30:  # December line read in January
            ts = ts.replace(year=now.year - 1)
        rec["time"] = ts
        rec.pop("_guessed_time", None)
    except ValueError:
        pass
    rec["fields"] = {**rec["fields"], "host": m["host"]}
    if m["pid"]:
        rec["fields"]["pid"] = m["pid"]
    return rec


_TS_PREFIX = re.compile(
    r"^\[?(?P<ts>\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d)?)\]?\s*"
)
_LEVEL_WORD = re.compile(
    r"^(?:\[|<)?(?P<lvl>TRACE|DEBUG|INFO|NOTICE|WARN|WARNING|ERROR|ERR|FATAL|CRITICAL|CRIT|PANIC|SEVERE|"
    r"trace|debug|info|notice|warn|warning|error|err|fatal|critical|crit|panic|severe|"
    r"Trace|Debug|Info|Notice|Warn|Warning|Error|Fatal|Critical)(?:\]|>|:)?(?=\s|$)\s*"
)
_LEVEL_ANYWHERE = re.compile(r"\b(ERROR|FATAL|CRITICAL|WARN|WARNING|DEBUG|INFO)\b")
_INLINE_TRACE = re.compile(r"\btrace[_-]?id[=:]\s*([0-9a-fA-F-]{8,64})")


def parse_text(line: str, service: str) -> dict:
    """Plain text: optional timestamp, optional level word, the rest is the
    message. Always succeeds."""
    rest = line
    rec: dict = {"service": service, "fields": {}}
    m = _TS_PREFIX.match(rest)
    if m:
        ts = parse_time(m["ts"])
        if ts:
            rec["time"] = ts
            rest = rest[m.end():]
    if "time" not in rec:
        rec["_guessed_time"] = True
    m = _LEVEL_WORD.match(rest)
    level = None
    if m:
        level = normalize_level(m["lvl"])
        rest = rest[m.end():]
    else:
        # "app.db - ERROR - connection refused" style: a level word early on.
        m2 = _LEVEL_ANYWHERE.search(rest[:80])
        if m2:
            level = normalize_level(m2.group(1))
    rec["level"] = level or "info"
    rec["_level_set"] = level is not None
    t = _INLINE_TRACE.search(rest)
    if t:
        rec["trace_id"] = t.group(1)
    rec["message"] = rest.strip()[:MAX_MESSAGE] or line[:MAX_MESSAGE]
    return rec


def parse_one(line: str, fmt: str = "auto", service: str = "unknown",
              allow_docker: bool = True) -> dict:
    """Parse one (possibly multiline) record into LogLine keyword arguments.
    Keys starting with "_" are hints for callers (for example `_format`, the
    format that matched) and are dropped by `to_logline`."""
    if fmt not in FORMATS:
        raise ValueError(f"unknown format {fmt!r}; use one of {', '.join(FORMATS)}")
    first = line.split("\n", 1)[0]
    rec: Optional[dict] = None
    used = "text"
    if fmt in ("auto", "json", "docker"):
        obj = _json_obj(first) if "\n" not in line else _json_obj(line)
        if obj is not None:
            if allow_docker and (fmt == "docker" or (fmt == "auto" and is_docker(obj))):
                rec, used = parse_docker(obj, service), "docker"
            else:
                rec, used = from_mapping(obj, service), "json"
    if rec is None and fmt in ("auto", "logfmt") and "\n" not in line:
        kv = parse_logfmt_pairs(first)
        if kv is not None:
            rec, used = from_mapping(kv, service), "logfmt"
    if rec is None and fmt in ("auto", "nginx"):
        rec = parse_nginx(first, service)
        used = "nginx"
    if rec is None and fmt in ("auto", "syslog"):
        rec = parse_syslog(line, service)
        used = "syslog"
    if rec is None:
        rec, used = parse_text(line, service), "text"
    rec["_format"] = used
    return rec


def to_logline(rec: dict) -> LogLine:
    clean = {k: v for k, v in rec.items() if not k.startswith("_")}
    return LogLine.model_validate(clean)


def parse_record_with_format(text: str, fmt: str = "auto", service: str = "unknown") -> tuple[LogLine, str]:
    """One record -> (LogLine, the format that matched). Never raises for
    content: if a mapped record is somehow invalid, it falls back to text."""
    rec = parse_one(text, fmt, service)  # raises only for an unknown fmt
    try:
        return to_logline(rec), rec["_format"]
    except ValueError:
        return to_logline(parse_text(text, service)), "text"


def parse_record(text: str, fmt: str = "auto", service: str = "unknown") -> LogLine:
    return parse_record_with_format(text, fmt, service)[0]


# --- multiline joining ----------------------------------------------------

_CONTINUATION = re.compile(
    r"^(\s+\S|Traceback \(most recent call last\)|Caused by:|During handling of the above exception|"
    r"The above exception was the direct cause|\.\.\. \d+ (more|common frames omitted))"
)
_NEW_RECORD = re.compile(
    r"^(\{|\[?\d{4}-\d\d-\d\d[T ]\d\d:\d\d|[A-Z][a-z]{2} [ \d]\d \d\d:\d\d:\d\d |\S+ \S+ \S+ \[\d\d/)"
)


# Records that begin with a timestamp may be followed by unindented lines that
# belong to them (the "ValueError: boom" at the end of a Python traceback).
_TIMESTAMPED = re.compile(r"^(\[?\d{4}-\d\d-\d\d[T ]\d\d:\d\d|[A-Z][a-z]{2} [ \d]\d \d\d:\d\d:\d\d )")


def starts_record(line: str) -> bool:
    return bool(_NEW_RECORD.match(line))


def is_continuation(line: str, pending_first: str) -> bool:
    """Should `line` be glued onto the pending record that began with
    `pending_first`? Indented lines and traceback markers always are. When the
    pending record began with a timestamp, any line that does not start a new
    timestamped record is too (this catches "ValueError: boom", the last line
    of a Python traceback). JSON records never take continuations, and access
log lines only take indented ones."""
    if pending_first.startswith("{"):
        return False
    if _CONTINUATION.match(line):
        return True
    return bool(_TIMESTAMPED.match(pending_first)) and not starts_record(line)


@dataclass
class Assembler:
    """Joins physical lines into records. Feed lines in order with `push`; it
    returns the records completed so far. Call `flush` when no more lines are
    coming for now (the agent calls it when a poll finds nothing new).

    `meta` is carried along per line (the agent uses it for byte offsets); a
    record is returned as (text, meta of its LAST line), so a record's offset is
    only committed once all of its lines are shipped."""

    multiline: bool = True
    _lines: list = field(default_factory=list)
    _meta: object = None

    def push(self, line: str, meta=None) -> list[tuple[str, object]]:
        done: list[tuple[str, object]] = []
        if (self.multiline and self._lines and len(self._lines) < MAX_RECORD_LINES
                and is_continuation(line, self._lines[0])):
            self._lines.append(line)
            self._meta = meta
            return done
        done.extend(self.flush())
        self._lines = [line]
        self._meta = meta
        return done

    def flush(self) -> list[tuple[str, object]]:
        if not self._lines:
            return []
        out = [("\n".join(self._lines), self._meta)]
        self._lines, self._meta = [], None
        return out

    @property
    def pending(self) -> int:
        return len(self._lines)


def split_records(lines: list[str], multiline: bool = True) -> list[str]:
    asm = Assembler(multiline=multiline)
    recs: list[str] = []
    for ln in lines:
        ln = ln.rstrip("\r")
        if not ln.strip():
            continue
        recs.extend(t for t, _ in asm.push(ln))
    recs.extend(t for t, _ in asm.flush())
    return recs


def parse_lines(lines: list[str], fmt: str = "auto", service: str = "unknown",
                multiline: bool = True) -> list[LogLine]:
    """A whole batch of physical lines -> LogLines (used by the ingest API's
    raw-text mode and by the dashboard preview)."""
    if fmt not in FORMATS:
        raise ValueError(f"unknown format {fmt!r}; use one of {', '.join(FORMATS)}")
    return [parse_record(t, fmt, service) for t in split_records(lines, multiline)]


def service_from_path(path: str) -> str:
    """Default service name for a file: its name without extension, or the
    short container id for Docker's <id>-json.log files."""
    base = os.path.basename(path)
    m = re.fullmatch(r"([0-9a-f]{64})-json\.log(\.\d+)?", base)
    if m:
        return m.group(1)[:12]
    stem = base.split(".")[0] or "unknown"
    return stem[:200]
