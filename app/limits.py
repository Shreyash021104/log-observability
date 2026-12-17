"""Ingest limits and usage: how many log lines each sender may send, and how
many it actually sent.

A *sender* is one ingest API key (``key:<id>``) or, while ingest is open,
everyone who sends without a key (``open``). Each sender can have two limits:

* a **rate limit** in lines per second. It is a token bucket: the bucket holds
  up to ``BURST_SECONDS`` seconds of lines, refills at the rate, and each batch
  takes as many tokens as it has lines. Short bursts (an app restarting and
  logging a stack trace) pass; a sustained flood is slowed down.
* a **daily quota** in lines per UTC day. Once reached, further batches are
  refused until midnight UTC. This is what stops one noisy service, or a
  developer who left DEBUG on, from filling the disk.

Both are answered with ``429 Too Many Requests`` and a ``Retry-After`` header.
Nothing is lost: the agent keeps the lines (they stay in the log file on disk)
and retries after that many seconds.

State lives in Redis, which every ingest process already uses, so several
ingest processes share one bucket and one counter per sender. The check and
the counting happen in one Lua script, so two processes cannot both spend the
last tokens.

Usage is counted for every sender, limited or not: lines today, lines per
minute for the last hour, and how many batches were throttled today. The
dashboard shows it, and the alerter warns at 80% and 100% of a daily quota.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, Optional

PREFIX = "logscope:limits:"
OPEN_SENDER = "open"
# A full bucket holds this many seconds' worth of lines.
BURST_SECONDS = 10
MINUTES_SHOWN = 60
# Counters outlive the day/minute they count by a margin, then expire.
DAY_TTL = 3 * 86400
MINUTE_TTL = 2 * 3600
NOTICE_TTL = 2 * 86400


def sender_for_key(key_id: Optional[int]) -> str:
    return OPEN_SENDER if key_id is None else f"key:{key_id}"


@dataclass(frozen=True)
class Limits:
    """0 means "no limit"."""
    rate: int = 0          # lines per second
    daily_quota: int = 0   # lines per UTC day

    @property
    def burst(self) -> int:
        return self.rate * BURST_SECONDS

    @property
    def any(self) -> bool:
        return bool(self.rate or self.daily_quota)


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str = ""          # "" | "rate" | "quota"
    retry_after: int = 0      # whole seconds, at least 1 when refused
    used_today: int = 0


def day_of(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")


def seconds_until_reset(now: float) -> int:
    """Seconds until the next UTC midnight, when daily quotas reset."""
    return max(1, int(86400 - (now % 86400)))


# KEYS: 1 bucket hash, 2 lines-today, 3 lines-this-minute, 4 throttled-today,
#       5 quota-refusals-today
# ARGV: 1 lines, 2 rate, 3 capacity, 4 quota, 5 now (ms), 6 day ttl, 7 minute ttl
# Returns {status, wait_ms, used_today}; status 0 ok, 1 rate, 2 quota.
_SCRIPT = """
local n = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])
local cap = tonumber(ARGV[3])
local quota = tonumber(ARGV[4])
local now = tonumber(ARGV[5])
local used = tonumber(redis.call('GET', KEYS[2]) or '0')
if quota > 0 and used + n > quota then
  redis.call('INCR', KEYS[4])
  redis.call('EXPIRE', KEYS[4], ARGV[6])
  redis.call('INCR', KEYS[5])
  redis.call('EXPIRE', KEYS[5], ARGV[6])
  return {2, 0, used}
end
if rate > 0 then
  local b = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
  local tokens = tonumber(b[1])
  local ts = tonumber(b[2])
  if tokens == nil or ts == nil then
    tokens = cap
  else
    tokens = math.min(cap, tokens + math.max(0, now - ts) * rate / 1000)
  end
  -- A batch bigger than the whole bucket needs a full bucket, not more:
  -- otherwise it could never pass.
  local cost = math.min(n, cap)
  if tokens < cost then
    redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', tostring(now))
    redis.call('PEXPIRE', KEYS[1], math.ceil(cap / rate * 1000) + 60000)
    redis.call('INCR', KEYS[4])
    redis.call('EXPIRE', KEYS[4], ARGV[6])
    return {1, math.ceil((cost - tokens) * 1000 / rate), used}
  end
  redis.call('HSET', KEYS[1], 'tokens', tostring(tokens - cost), 'ts', tostring(now))
  redis.call('PEXPIRE', KEYS[1], math.ceil(cap / rate * 1000) + 60000)
end
used = redis.call('INCRBY', KEYS[2], n)
redis.call('EXPIRE', KEYS[2], ARGV[6])
redis.call('INCRBY', KEYS[3], n)
redis.call('EXPIRE', KEYS[3], ARGV[7])
return {0, 0, used}
"""


class Limiter:
    """Checks and counts batches against a sender's limits. ``r`` is a
    redis-py client (the ingest Bus's ``r``). ``prefix`` lets tests isolate
    their counters."""

    def __init__(self, r, prefix: str = PREFIX):
        self.r = r
        self.prefix = prefix
        self._script = r.register_script(_SCRIPT)

    def _k(self, sender: str, *parts: str) -> str:
        return self.prefix + sender + ":" + ":".join(parts)

    def check(self, sender: str, lines: int, limits: Limits,
              now: Optional[float] = None) -> Decision:
        """Admit or refuse a batch of ``lines`` lines and, if admitted, count
        it. Refused batches are not counted as usage (they were not stored)."""
        if lines <= 0:
            return Decision(True)
        now = time.time() if now is None else now
        day = day_of(now)
        minute = str(int(now // 60))
        status, wait_ms, used = self._script(
            keys=[self._k(sender, "bucket"), self._k(sender, "day", day),
                  self._k(sender, "min", minute), self._k(sender, "throttled", day),
                  self._k(sender, "quotahit", day)],
            args=[lines, max(0, limits.rate), max(0, limits.burst), max(0, limits.daily_quota),
                  int(now * 1000), DAY_TTL, MINUTE_TTL],
        )
        status, wait_ms, used = int(status), int(wait_ms), int(used)
        if status == 0:
            return Decision(True, used_today=used)
        if status == 2:
            return Decision(False, "quota", seconds_until_reset(now), used)
        return Decision(False, "rate", max(1, math.ceil(wait_ms / 1000)), used)

    def usage(self, senders: Iterable[str], now: Optional[float] = None) -> dict:
        """{sender: {"today", "throttledToday", "quotaRefusedToday",
        "perMinute": [60 ints, oldest first, current minute last]}} in one
        Redis round trip."""
        senders = list(senders)
        now = time.time() if now is None else now
        day = day_of(now)
        cur = int(now // 60)
        minutes = [str(m) for m in range(cur - MINUTES_SHOWN + 1, cur + 1)]
        keys: list[str] = []
        for s in senders:
            keys.append(self._k(s, "day", day))
            keys.append(self._k(s, "throttled", day))
            keys.append(self._k(s, "quotahit", day))
            keys.extend(self._k(s, "min", m) for m in minutes)
        vals = self.r.mget(keys) if keys else []
        out: dict = {}
        step = 3 + len(minutes)
        for i, s in enumerate(senders):
            chunk = [int(v or 0) for v in vals[i * step:(i + 1) * step]]
            out[s] = {"today": chunk[0], "throttledToday": chunk[1],
                      "quotaRefusedToday": chunk[2], "perMinute": chunk[3:]}
        return out

    def mark_notice(self, sender: str, day: str, level: int) -> bool:
        """True the first time this (sender, day, level) is marked, so the
        alerter sends each quota warning once per day."""
        return bool(self.r.set(self._k(sender, "notice", day, str(level)), "1",
                               nx=True, ex=NOTICE_TTL))

    def reset(self, sender: str) -> None:
        """Forget a sender's counters (used by tests)."""
        for key in self.r.scan_iter(match=self._k(sender, "*")):
            self.r.delete(key)
