from datetime import datetime, timedelta, timezone

from app.alerter import should_alert

NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
COOLDOWN = timedelta(minutes=5)


def test_below_threshold_does_not_fire():
    assert should_alert(5, 20, None, NOW, COOLDOWN) is False


def test_at_threshold_fires_when_never_fired():
    assert should_alert(20, 20, None, NOW, COOLDOWN) is True


def test_over_threshold_but_within_cooldown_stays_quiet():
    last = NOW - timedelta(minutes=2)  # 2 < 5 min cooldown
    assert should_alert(99, 20, last, NOW, COOLDOWN) is False


def test_over_threshold_after_cooldown_fires_again():
    last = NOW - timedelta(minutes=6)  # past cooldown
    assert should_alert(99, 20, last, NOW, COOLDOWN) is True
