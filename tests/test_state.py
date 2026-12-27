from datetime import UTC, datetime, timedelta

from app.danger_service import DetectedThreat
from app.state import PushLedger

T0 = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)


def threat(type_="ballistic"):
    return DetectedThreat(type=type_, text="msg")

def ledger():
    return PushLedger(cooldown=timedelta(seconds=60))

def pushed(led, th, ts):
    if not led.should_notify(th, ts):
        return False
    led.note(th, ts)
    return True

def test_mention_after_cooldown_pushes_again():
    led = ledger()
    pushed(led, threat(), T0)
    assert pushed(led, threat(), T0 + timedelta(seconds=60)) is True

def test_an_irbm_alert_breaks_a_ballistic_cooldown():
    led = ledger()
    assert pushed(led, threat(), T0) is True
    assert pushed(led, threat(type_="irbm"), T0 + timedelta(seconds=30)) is True
    assert pushed(led, threat(type_="irbm"), T0 + timedelta(seconds=40)) is False
    assert pushed(led, threat(), T0 + timedelta(seconds=50)) is False


def test_seed_primes_cooldown_from_feed_rows_after_restart():
    led = ledger()
    led.seed([{"channel": "ch", "type": "ballistic", "severity": "inbound",
               "text": "т", "ts": T0}])
    assert pushed(led, threat(), T0 + timedelta(seconds=30)) is False
    assert pushed(led, threat(), T0 + timedelta(seconds=90)) is True
