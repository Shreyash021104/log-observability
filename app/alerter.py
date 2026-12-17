"""Evaluates alert rules on a schedule and fires a webhook when one trips.

Two kinds of rule are checked every CHECK_EVERY_SECONDS:

* the built-in error-spike rule from the environment
  (ALERT_THRESHOLD errors within ALERT_WINDOW_SECONDS -> ALERT_WEBHOOK), and
* user-defined rules created from the dashboard or the API: any full-text
  search + service + level filter, with its own threshold, window and webhook.

A cooldown equal to the rule's window prevents alert storms: once fired, a rule
stays quiet for one window even if the condition persists. For user rules the
last-fired time is stored in Postgres, so restarting the alerter does not
re-page anyone for an incident that already paged them. Every fire is written
to the alert_events table, which the dashboard shows as alert history.

Ingest quota warnings: every check also looks at each sender's daily quota
(app/limits.py). At 80% it sends one warning and at 100% (or the first batch
refused for the quota) one more, to ALERT_WEBHOOK, once per sender per UTC
day. Both are recorded in alert history like any other alert."""
from __future__ import annotations

import signal
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

import httpx

from .config import cfg
from .db import Store
from .limits import OPEN_SENDER, Limiter, day_of, sender_for_key

CHECK_EVERY_SECONDS = 15
BUILTIN_RULE_NAME = "Built-in: error spike"


def should_alert(
    count: int,
    threshold: int,
    last_fired: datetime | None,
    now: datetime,
    cooldown: timedelta,
) -> bool:
    """Pure decision function (unit-tested in isolation): fire when the count is
    at/over threshold and we're past the cooldown since the last fire."""
    if count < threshold:
        return False
    return last_fired is None or (now - last_fired) >= cooldown


def describe_window(seconds: int) -> str:
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def alert_text(rule: dict, count: int) -> str:
    """Human-readable alert message (Slack/Discord/Teams-compatible text)."""
    filters = []
    if rule.get("query"):
        filters.append(f'search "{rule["query"]}"')
    if rule.get("service"):
        filters.append(f"service={rule['service']}")
    if rule.get("level"):
        filters.append(f"level={rule['level']}")
    for k, v in (rule.get("fields") or {}).items():
        filters.append(f"{k}={v}")
    where = f" ({', '.join(filters)})" if filters else ""
    return (
        f"🚨 {rule['name']}: {count} matching logs in the last "
        f"{describe_window(rule['window_seconds'])}{where}, threshold {rule['threshold']}"
    )


def deliver(webhook: str, text: str) -> str:
    """Send the alert and return a short delivery status for the history log.
    Without a webhook the alert prints to stdout (stub mode), so the pipeline is
    fully demo-able without Slack."""
    if not webhook:
        print(f"ALERT (stub): {text}", flush=True)
        return "stdout"
    try:
        # Redirects are not followed (httpx default), so a webhook can't bounce
        # the alerter to some other internal address.
        resp = httpx.post(webhook, json={"text": text}, timeout=5)
        print(f"ALERT sent ({resp.status_code}): {text}", flush=True)
        return f"webhook {resp.status_code}"
    except Exception as e:  # noqa: BLE001
        print(f"alerter webhook error: {e}", flush=True)
        return f"webhook error: {type(e).__name__}"


# Kept for backwards compatibility with anything that imported it.
def fire(webhook: str, count: int, threshold: int, window_seconds: int) -> str:
    rule = {"name": "Error spike", "threshold": threshold, "window_seconds": window_seconds}
    return deliver(webhook, alert_text(rule, count))


def evaluate_rules(
    store: Store,
    now: datetime,
    send: Callable[[str, str], str] = deliver,
) -> list[dict]:
    """Check every enabled user rule once. Fires (and records) the ones whose
    count reached the threshold outside their cooldown. Returns what fired.
    One broken rule never stops the others from being checked."""
    fired: list[dict] = []
    for rule in store.list_rules(enabled_only=True):
        window = timedelta(seconds=rule["window_seconds"])
        try:
            count = store.count_matching(
                now - window, query=rule["query"], service=rule["service"], level=rule["level"],
                fields=rule.get("fields") or None,
            )
        except Exception as e:  # noqa: BLE001
            print(f"alerter: rule {rule['id']} query failed: {e}", flush=True)
            continue
        last = datetime.fromisoformat(rule["last_fired_at"]) if rule["last_fired_at"] else None
        if not should_alert(count, rule["threshold"], last, now, window):
            continue
        status = send(rule["webhook"], alert_text(rule, count))
        store.mark_rule_fired(rule["id"], now)
        store.record_alert(rule["id"], rule["name"], count, rule["threshold"],
                           rule["window_seconds"], status, now)
        fired.append({"rule_id": rule["id"], "name": rule["name"], "count": count, "delivery": status})
    return fired


def evaluate_builtin(
    store: Store,
    now: datetime,
    last_fired: Optional[datetime],
    threshold: int,
    window_seconds: int,
    webhook: str,
    send: Callable[[str, str], str] = deliver,
) -> Optional[datetime]:
    """The original env-configured error-spike rule. Returns the new
    last-fired time (unchanged if it did not fire)."""
    window = timedelta(seconds=window_seconds)
    count = store.error_count(now - window)
    if not should_alert(count, threshold, last_fired, now, window):
        return last_fired
    rule = {"name": BUILTIN_RULE_NAME, "threshold": threshold,
            "window_seconds": window_seconds, "level": "error"}
    status = send(webhook, alert_text(rule, count))
    store.record_alert(None, BUILTIN_RULE_NAME, count, threshold, window_seconds, status, now)
    return now


QUOTA_WARN_PCT = 80


def quota_text(name: str, used: int, quota: int, level: int) -> str:
    if level >= 100:
        return (f"⛔ Ingest quota reached for {name}: {used:,} of {quota:,} lines today. "
                f"New logs from it are refused (and held by the agent) until 00:00 UTC.")
    return (f"⚠️ Ingest quota {level}% used for {name}: {used:,} of {quota:,} lines today. "
            f"At 100% new logs from it are refused until 00:00 UTC.")


def evaluate_quotas(
    store: Store,
    limiter: Limiter,
    now: datetime,
    webhook: str,
    open_quota: int = 0,
    send: Callable[[str, str], str] = deliver,
) -> list[dict]:
    """Warn once per sender per UTC day at 80% and at 100% of its daily
    quota. Returns the warnings sent."""
    senders = [(sender_for_key(k["id"]), k["name"], k["daily_quota"])
               for k in store.list_keys()
               if k["scope"] == "ingest" and k["active"] and k["daily_quota"]]
    if open_quota:
        senders.append((OPEN_SENDER, "No key (open ingest)", open_quota))
    if not senders:
        return []
    usage = limiter.usage([s for s, _, _ in senders], now.timestamp())
    day = day_of(now.timestamp())
    sent: list[dict] = []
    for sender, name, quota in senders:
        u = usage[sender]
        used = u["today"]
        if used >= quota or u["quotaRefusedToday"]:
            level = 100
        elif used * 100 >= quota * QUOTA_WARN_PCT:
            level = QUOTA_WARN_PCT
        else:
            continue
        if not limiter.mark_notice(sender, day, level):
            continue
        if level == 100:
            limiter.mark_notice(sender, day, QUOTA_WARN_PCT)  # skip a late 80% warning
        status = send(webhook, quota_text(name, used, quota, level))
        store.record_alert(None, f"Ingest quota {level}%: {name}", used, quota, 86400, status, now)
        sent.append({"sender": sender, "level": level, "used": used, "delivery": status})
    return sent


def run() -> None:
    store = Store(cfg.database_url)
    store.migrate()
    import redis

    limiter = Limiter(redis.Redis.from_url(cfg.redis_url, decode_responses=True))
    print(
        f"alerter: built-in rule >= {cfg.alert_threshold} errors within "
        f"{cfg.alert_window_seconds}s; plus user rules from the dashboard",
        flush=True,
    )

    running = True

    def stop(*_):
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    last_builtin: datetime | None = None
    while running:
        now = datetime.now(timezone.utc)
        try:
            last_builtin = evaluate_builtin(
                store, now, last_builtin, cfg.alert_threshold,
                cfg.alert_window_seconds, cfg.alert_webhook,
            )
            evaluate_rules(store, now)
            evaluate_quotas(store, limiter, now, cfg.alert_webhook, cfg.open_daily_quota)
        except Exception as e:  # noqa: BLE001
            print(f"alerter query error: {e}", flush=True)
        # sleep in small steps so shutdown is responsive
        for _ in range(CHECK_EVERY_SECONDS):
            if not running:
                break
            time.sleep(1)

    store.close()


if __name__ == "__main__":
    run()
