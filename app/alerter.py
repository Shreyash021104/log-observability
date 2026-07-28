"""Runs a scheduled aggregation query — "how many errors in the last N minutes?"
— and fires a webhook when the count crosses a threshold. A cooldown prevents
alert storms: once fired, it stays quiet for one window even if the condition
persists."""
from __future__ import annotations

import signal
import time
from datetime import datetime, timedelta, timezone

import httpx

from .config import cfg
from .db import Store

CHECK_EVERY_SECONDS = 15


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


def fire(webhook: str, count: int, threshold: int, window_seconds: int) -> None:
    mins = window_seconds // 60
    text = f"🚨 Error spike: {count} error logs in the last {mins}m (threshold {threshold})"
    if not webhook:
        # Stub mode: no webhook configured, so the alert prints to stdout. The
        # pipeline is fully demo-able without Slack.
        print(f"ALERT (stub): {text}", flush=True)
        return
    try:
        resp = httpx.post(webhook, json={"text": text}, timeout=5)  # Slack-compatible
        print(f"ALERT sent ({resp.status_code}): {text}", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"alerter webhook error: {e}", flush=True)


def run() -> None:
    store = Store(cfg.database_url)
    store.migrate()
    window = timedelta(seconds=cfg.alert_window_seconds)
    print(
        f"alerter: >= {cfg.alert_threshold} errors within {cfg.alert_window_seconds}s "
        f"-> alert (cooldown {cfg.alert_window_seconds}s)",
        flush=True,
    )

    running = True

    def stop(*_):
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    last_fired: datetime | None = None
    while running:
        now = datetime.now(timezone.utc)
        try:
            count = store.error_count(now - window)
        except Exception as e:  # noqa: BLE001
            print(f"alerter query error: {e}", flush=True)
            time.sleep(CHECK_EVERY_SECONDS)
            continue
        if should_alert(count, cfg.alert_threshold, last_fired, now, window):
            fire(cfg.alert_webhook, count, cfg.alert_threshold, cfg.alert_window_seconds)
            last_fired = now
        # sleep in small steps so shutdown is responsive
        for _ in range(CHECK_EVERY_SECONDS):
            if not running:
                break
            time.sleep(1)

    store.close()


if __name__ == "__main__":
    run()
