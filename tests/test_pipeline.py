from datetime import UTC, datetime, timedelta

from app.config import Config
from app.danger_service import DangerService
from app.main import AppContext
from app.state import PushLedger, SkyContext

T0 = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)


def make_config(push_warnings: bool = True, push_escalation: bool = True) -> Config:
    return Config(
        channels=["rocketskyiv"],
        database_url="postgresql://unused",
        apns_key_p8_b64="", apns_key_id="", apns_team_id="",
        apns_topic="t", apns_sandbox=True, api_key=None,
        critical_alerts=False,
        push_cooldown_sec=120,
        push_escalation=push_escalation,
        push_warnings=push_warnings,
        push_types=frozenset({"ballistic", "irbm"}),
        poll_sec=5.0, max_age_sec=300.0, health_window_sec=60.0,
        context_ttl_min=20,
        all_clear_window_min=90,
        la_timeout_min=15,
    )


class FakeDB:
    def __init__(self, devices: int = 1, la_devices: int = 0) -> None:
        self.pushes: list[tuple] = []
        self.msg_ids: list[int | None] = []
        self.devices = devices
        self.la_devices = la_devices
        self.la_update_cleared = 0
        self._pushed_at: list[tuple] = []

    async def la_start_tokens(self):
        return [f"{i + 40:02x}" * 40 for i in range(self.la_devices)]

    async def la_update_tokens(self):
        return [f"{i + 60:02x}" * 40 for i in range(self.la_devices)]

    async def clear_la_update_tokens(self):
        self.la_update_cleared += 1

    async def insert_push(self, channel, type_, severity, text, ts, pushed=True, msg_id=None):
        self.pushes.append((channel, type_, severity, text, pushed))
        self.msg_ids.append(msg_id)
        if pushed:
            self._pushed_at.append((type_, ts))

    async def tokens(self):
        return [
            {"token": f"{i + 10:02x}" * 32, "warnings": True, "sound": "alert.caf"}
            for i in range(self.devices)
        ]

    async def last_pushed_threat(self):
        stamps = [ts for type_, ts in self._pushed_at if type_ != "all_clear"]
        return max(stamps) if stamps else None

    async def last_pushed_clear(self):
        stamps = [ts for type_, ts in self._pushed_at if type_ == "all_clear"]
        return max(stamps) if stamps else None

class FakePush:
    def __init__(self, delivered: int = 1) -> None:
        self.sent: list[str] = []
        self.cleared: list[str] = []
        self.activity: list[tuple] = []
        self.activity_priorities: list[int] = []
        self.delivered = delivered

    async def send_detection(self, tokens, threat, ts, source=None):
        self.sent.append(threat.text)
        return self.delivered

    async def send_all_clear(self, tokens, text, ts, source=None):
        self.cleared.append(text)
        return self.delivered

    async def send_live_activity(self, tokens, event, content_state, ts,
                                 attributes=None, dismissal_at=None, priority=10):
        self.activity.append((event, content_state, dismissal_at))
        self.activity_priorities.append(priority)
        return self.delivered

def make_ctx(push_warnings: bool = True, delivered: int = 1,
             devices: int = 1, push_escalation: bool = True,
             la_devices: int = 0) -> AppContext:
    return AppContext(
        config=make_config(push_warnings, push_escalation),
        db=FakeDB(devices, la_devices),
        danger=DangerService(),
        ledger=PushLedger(cooldown=timedelta(seconds=120),
                          escalate=push_escalation),
        push=FakePush(delivered),
        ingest=None,
        sky=SkyContext(ttl=timedelta(minutes=20)),
    )

async def test_partial_delivery_is_recorded_and_starts_cooldown():
    ctx = make_ctx(delivered=1, devices=3)
    await ctx.handle_message("rocketskyiv", "Балістика на Київ", T0)
    assert len(ctx.db.pushes) == 1
    await ctx.handle_message("rocketskyiv", "Ще Циркон на Київ", T0 + timedelta(seconds=10))
    assert len(ctx.push.sent) == 1

async def test_no_registered_devices_means_no_send_but_feed_records():
    ctx = make_ctx(devices=0)
    await ctx.handle_message("rocketskyiv", "Балістика на Київ", T0)
    assert ctx.push.sent == []
    assert ctx.db.pushes == [
        ("rocketskyiv", "ballistic", "inbound", "Балістика на Київ", False),
    ]

async def test_undelivered_push_keeps_cooldown_open_and_records_unpushed():
    ctx = make_ctx(delivered=0)
    await ctx.handle_message("rocketskyiv", "Балістика на Київ", T0)
    assert ctx.db.pushes == [
        ("rocketskyiv", "ballistic", "inbound", "Балістика на Київ", False),
    ]
    await ctx.handle_message("rocketskyiv", "Ще Циркон на Київ", T0 + timedelta(seconds=10))
    assert len(ctx.push.sent) == 2

async def test_mentions_inside_cooldown_are_silent_but_feed_records():
    ctx = make_ctx()
    await ctx.handle_message("rocketskyiv", "Швидкісна ціль на Київ!", T0)
    await ctx.handle_message("rocketskyiv", "Ще балістика", T0 + timedelta(seconds=20))
    await ctx.handle_message("rocketskyiv", "Балістика + Циркони", T0 + timedelta(seconds=40))
    assert len(ctx.push.sent) == 1
    assert [p[4] for p in ctx.db.pushes] == [True, False, False]

async def test_warnings_are_silent_when_disabled():
    ctx = make_ctx(push_warnings=False)
    for minute, text in ((0, "Загроза балістики з Курська"), (1, "Балістика на Київ"),
                         (4, "Ще можуть бути пуски на Київ"), (5, "Підлітають до нас")):
        await ctx.handle_message("rocketskyiv", text, T0 + timedelta(minutes=minute))
    assert [p[2:4] for p in ctx.db.pushes] == [("inbound", "Балістика на Київ"), ("inbound", "Підлітають до нас")]

async def test_all_clear_closes_a_pushed_episode():
    ctx = make_ctx()
    await ctx.handle_message("rocketskyiv", "Балістика на Київ", T0)
    await ctx.handle_message("rocketskyiv", "Відбій", T0 + timedelta(minutes=5))
    assert ctx.push.cleared == ["Відбій"]
    assert ctx.db.pushes == [
        ("rocketskyiv", "ballistic", "inbound", "Балістика на Київ", True),
        ("rocketskyiv", "all_clear", "clear", "Відбій", True),
    ]

async def test_all_clear_without_episode_is_silent():
    ctx = make_ctx()
    await ctx.handle_message("rocketskyiv", "Відбій", T0)
    assert ctx.push.cleared == []
    assert ctx.db.pushes == []

async def test_second_all_clear_in_episode_is_suppressed():
    ctx = make_ctx()
    await ctx.handle_message("rocketskyiv", "Балістика на Київ", T0)
    await ctx.handle_message("rocketskyiv", "Відбій", T0 + timedelta(minutes=5))
    await ctx.handle_message("war_monitor", "⚪️ Відбій небезпеки", T0 + timedelta(minutes=6))
    assert ctx.push.cleared == ["Відбій"]

async def test_post_attack_reports_are_not_all_clear():
    ctx = make_ctx()
    await ctx.handle_message("rocketskyiv", "Балістика на Київ", T0)
    await ctx.handle_message("rocketskyiv", "Уламки, є постраждалі", T0 + timedelta(minutes=5))
    assert ctx.push.cleared == []

async def test_all_clear_for_another_place_is_silent():
    ctx = make_ctx()
    await ctx.handle_message("rocketskyiv", "Балістика на Київ", T0)
    await ctx.handle_message("war_monitor", "⚪️ Відбій небезпеки (Суми)", T0 + timedelta(minutes=5))
    assert ctx.push.cleared == []

async def test_new_episode_gets_its_own_all_clear():
    ctx = make_ctx()
    await ctx.handle_message("rocketskyiv", "Балістика на Київ", T0)
    await ctx.handle_message("rocketskyiv", "Відбій", T0 + timedelta(minutes=5))
    await ctx.handle_message("rocketskyiv", "Ще Циркон на Київ", T0 + timedelta(minutes=8))
    await ctx.handle_message("rocketskyiv", "Відбій, цілі зникли", T0 + timedelta(minutes=12))
    assert ctx.push.cleared == ["Відбій", "Відбій, цілі зникли"]

async def test_undelivered_all_clear_can_retry():
    ctx = make_ctx()
    await ctx.handle_message("rocketskyiv", "Балістика на Київ", T0)
    ctx.push.delivered = 0
    await ctx.handle_message("rocketskyiv", "Відбій", T0 + timedelta(minutes=5))
    ctx.push.delivered = 1
    await ctx.handle_message("rocketskyiv", "Відбій, цілі зникли", T0 + timedelta(minutes=6))
    assert ctx.push.cleared == ["Відбій", "Відбій, цілі зникли"]
    assert [p[4] for p in ctx.db.pushes] == [True, False, True]

async def test_forecast_of_all_clear_is_not_announced():
    ctx = make_ctx()
    await ctx.handle_message("rocketskyiv", "Балістика на Київ", T0)
    await ctx.handle_message("rocketskyiv", "Скоро буде відбій", T0 + timedelta(minutes=4))
    await ctx.handle_message("rocketskyiv", "Очікуємо на відбій", T0 + timedelta(minutes=5))
    await ctx.handle_message("rocketskyiv", "Києву не дали відбій, через Бандеролі", T0 + timedelta(minutes=6))
    assert ctx.push.cleared == []

async def test_drone_only_clear_does_not_close_ballistic_episode():
    ctx = make_ctx()
    await ctx.handle_message("rocketskyiv", "Балістика на Київ", T0)
    await ctx.handle_message("war_monitor", "⚪️ Відбій загрози БпЛА.", T0 + timedelta(minutes=5))
    assert ctx.push.cleared == []
    await ctx.handle_message("war_monitor", "⚪️ Відбій загрози балістики.", T0 + timedelta(minutes=6))
    assert ctx.push.cleared == ["⚪️ Відбій загрози балістики."]

async def test_all_clear_with_no_devices_is_recorded_unpushed():
    ctx = make_ctx()
    await ctx.handle_message("rocketskyiv", "Балістика на Київ", T0)
    ctx.db.devices = 0
    await ctx.handle_message("rocketskyiv", "Відбій", T0 + timedelta(minutes=5))
    assert ctx.push.cleared == []
    assert ctx.db.pushes[-1] == ("rocketskyiv", "all_clear", "clear", "Відбій", False)

async def test_identical_repeat_after_cooldown_pushes_again():
    ctx = make_ctx()
    await ctx.handle_message("rocketskyiv", "Швидкісна ціль на Київ!", T0)
    await ctx.handle_message("rocketskyiv", "Швидкісна ціль на Київ!", T0 + timedelta(seconds=121))
    assert len(ctx.push.sent) == 2

async def test_ballistic_after_drones_reopens_bare_pushes():
    ctx = make_ctx()
    await ctx.handle_message("rocketskyiv", "Шахеди на Київ", T0)
    await ctx.handle_message("rocketskyiv", "Загроза балістики з Брянська", T0 + timedelta(minutes=5))
    await ctx.handle_message("rocketskyiv", "3 на Київ", T0 + timedelta(minutes=6))
    assert [p[2:4] for p in ctx.db.pushes] == [
        ("warning", "Загроза балістики з Брянська"), ("inbound", "3 на Київ")]

async def test_one_cooldown_applies_to_weapon_and_context_alike():
    ctx = make_ctx()
    await ctx.handle_message("rocketskyiv", "Балістика на Київ", T0)
    await ctx.handle_message("rocketskyiv", "Підлітають до нас", T0 + timedelta(seconds=90))
    await ctx.handle_message("rocketskyiv", "Ще Циркон на Київ", T0 + timedelta(seconds=110))
    assert len(ctx.push.sent) == 1
    await ctx.handle_message("rocketskyiv", "Підлітають до нас", T0 + timedelta(seconds=121))
    assert len(ctx.push.sent) == 2


async def test_pushed_detection_starts_a_live_activity():
    ctx = make_ctx(la_devices=1)
    await ctx.handle_message("rocketskyiv", "Балістика на Київ", T0)
    assert len(ctx.push.activity) == 1
    event, state, _ = ctx.push.activity[0]
    assert event == "start"
    assert state["state"] == "active"
    assert state["severity"] == "inbound"
    assert state["count"] == 1
    assert state["startedAt"] == T0.timestamp()
    assert ctx.db.la_update_cleared == 1

async def test_episode_starts_only_at_the_confirmed_launch():
    ctx = make_ctx(la_devices=1)
    await ctx.handle_message("rocketskyiv", "Загроза балістики з Курська", T0)
    await ctx.handle_message("rocketskyiv", "Балістика на Київ", T0 + timedelta(seconds=30))
    events = [event for event, _, _ in ctx.push.activity]
    assert events == ["start"]
    state = ctx.push.activity[0][1]
    assert state["severity"] == "inbound"
    assert state["startedAt"] == (T0 + timedelta(seconds=30)).timestamp()

async def test_every_signal_of_an_episode_counts_and_only_a_pushed_one_is_urgent():
    ctx = make_ctx(la_devices=1)
    for sec, text in ((0, "Балістика на Київ"), (30, "Ще балістика"), (40, "Загроза балістики з Курська"),
                      (180, "Ще Циркон на Київ")):
        await ctx.handle_message("rocketskyiv", text, T0 + timedelta(seconds=sec))
    assert [(event, state["count"], state["severity"]) for event, state, _ in ctx.push.activity] == [
        ("start", 1, "inbound"), ("update", 2, "inbound"), ("update", 3, "inbound"), ("update", 4, "inbound"),
    ]
    assert ctx.push.activity_priorities == [10, 5, 5, 10]

async def test_all_clear_ends_the_live_activity_green():
    ctx = make_ctx(la_devices=1)
    await ctx.handle_message("rocketskyiv", "Балістика на Київ", T0)
    await ctx.handle_message("rocketskyiv", "Відбій", T0 + timedelta(minutes=5))
    event, state, dismissal = ctx.push.activity[-1]
    assert event == "end"
    assert state["state"] == "clear"
    assert state["text"] == "Відбій"
    assert dismissal == T0 + timedelta(minutes=5, seconds=600)
    assert ctx.episode is None

async def test_quiet_gap_starts_a_fresh_episode():
    ctx = make_ctx(la_devices=1)
    await ctx.handle_message("rocketskyiv", "Балістика на Київ", T0)
    await ctx.handle_message("rocketskyiv", "Ще Циркон на Київ", T0 + timedelta(minutes=20))
    events = [event for event, _, _ in ctx.push.activity]
    assert events == ["start", "start"]
    assert ctx.push.activity[-1][1]["count"] == 1

async def test_the_quiet_gap_counts_from_the_last_signal():
    ctx = make_ctx(la_devices=1)
    for minute, text in ((0, "Балістика на Київ"), (10, "Ще балістика"), (20, "Ще Циркон на Київ")):
        await ctx.handle_message("rocketskyiv", text, T0 + timedelta(minutes=minute))
    assert [event for event, _, _ in ctx.push.activity] == ["start", "update", "update"]

async def test_watchdog_timeout_ends_the_episode_silently():
    ctx = make_ctx(la_devices=1)
    await ctx.handle_message("rocketskyiv", "Балістика на Київ", T0)
    ended_at = T0 + timedelta(minutes=16)
    await ctx.end_episode(ended_at)
    event, state, dismissal = ctx.push.activity[-1]
    assert event == "end"
    assert state["state"] == "ended"
    assert dismissal == ended_at + timedelta(seconds=600)
    assert ctx.episode is None
