import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from aioapns import PushType

from app.config import Config
from app.danger_service import DetectedThreat
from app.push import PushService, SendOutcome

TOKEN_A = "aa" * 32
TOKEN_B = "bb" * 32
TOKEN_C = "cc" * 32

TS = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)
LAUNCH = DetectedThreat(type="ballistic", text="Балістика на Київ")
WARNING = DetectedThreat(type="ballistic", text="Загроза балістики", severity="warning")


def device(
    token: str, warnings: bool = True, sound: str = "alert.caf",
    critical: bool = False, critical_volume: float | None = None,
) -> dict:
    return {
        "token": token, "warnings": warnings, "sound": sound,
        "critical": critical, "critical_volume": critical_volume,
    }


def make_service(critical_alerts: bool = True) -> tuple[PushService, list[str]]:
    removed: list[str] = []

    async def on_dead(token: str) -> None:
        removed.append(token)

    config = Config(
        channels=["rocketskyiv"], database_url="postgresql://unused",
        apns_key_p8_b64="", apns_key_id="", apns_team_id="",
        apns_topic="comeodore.airdanger", apns_sandbox=False, api_key=None,
        critical_alerts=critical_alerts, push_cooldown_sec=120,
        push_escalation=True, push_warnings=False,
        push_types=frozenset({"ballistic", "irbm"}),
        poll_sec=5.0, max_age_sec=300.0, health_window_sec=60.0,
    )
    return PushService(config, on_dead_token=on_dead), removed


def watch_requests(service: PushService, answers: dict | None = None) -> list:
    requests: list = []

    class FakeAPNs:
        async def send_notification(self, request):
            requests.append(request)
            answer = (answers or {}).get(request.device_token)
            if isinstance(answer, Exception):
                raise answer
            return SimpleNamespace(is_successful=answer is None, description=answer)

    service._apns = FakeAPNs()
    return requests


async def test_only_an_unregistered_token_loses_its_device():
    crash = ConnectionError("no route to APNs")
    for answers, gone in (
        ([None, "Unregistered"], [TOKEN_B]),
        (["Unregistered", "Unregistered"], [TOKEN_A, TOKEN_B]),
        (["Unregistered", "BadDeviceToken"], [TOKEN_A]),
        ([None, "BadDeviceToken"], []),
        (["BadDeviceToken", "BadDeviceToken", "BadDeviceToken"], []),
        ([None, "DeviceTokenNotForTopic"], []),
        (["TooManyRequests", "ServiceUnavailable"], []),
        ([crash, crash], []),
    ):
        service, removed = make_service()
        tokens = [TOKEN_A, TOKEN_B, TOKEN_C][:len(answers)]
        watch_requests(service, dict(zip(tokens, answers)))
        reached = await service.send_detection([device(token) for token in tokens], LAUNCH, TS)
        assert (reached, removed) == (answers.count(None), gone), answers


async def test_only_a_token_apns_calls_unusable_is_refused_at_registration():
    for answer, usable in (
        ("BadDeviceToken", False),
        ("DeviceTokenNotForTopic", False),
        ("Unregistered", False),
        (None, True),
        ("TooManyRequests", True),
        ("ServiceUnavailable", True),
        ("InternalServerError", True),
        (ConnectionError("no route to APNs"), True),
    ):
        service, _ = make_service()
        watch_requests(service, {TOKEN_A: answer})
        assert await service.token_is_usable(TOKEN_A) is usable, answer


async def test_the_registration_probe_is_invisible_on_the_phone():
    service, _ = make_service()
    requests = watch_requests(service)
    await service.token_is_usable(TOKEN_A)
    [probe] = requests
    assert probe.message == {"aps": {"content-available": 1}}
    assert (probe.push_type, probe.priority, probe.time_to_live) == (PushType.BACKGROUND, 5, 0)


async def test_a_burst_of_hanging_probes_does_not_delay_a_push():
    service, _ = make_service()
    hanging: list[str] = []

    class HangsOnProbes:
        async def send_notification(self, request):
            if request.push_type is PushType.BACKGROUND:
                hanging.append(request.device_token)
                await asyncio.Event().wait()
            return SimpleNamespace(is_successful=True, description=None)

    service._apns = HangsOnProbes()
    probes = [asyncio.create_task(service.token_is_usable(f"{i:064x}")) for i in range(100)]
    try:
        await asyncio.sleep(0)
        assert hanging
        reached = await asyncio.wait_for(
            service.send_detection([device(TOKEN_A), device(TOKEN_B)], LAUNCH, TS), timeout=2)
    finally:
        for task in probes:
            task.cancel()
        await asyncio.gather(*probes, return_exceptions=True)
    assert reached == 2


async def test_alerts_expire_instead_of_arriving_stale():
    service, _ = make_service()
    requests = watch_requests(service)
    await service.send_detection([device(TOKEN_A)], LAUNCH, TS)
    await service.send_detection([device(TOKEN_A)], WARNING, TS)
    await service.send_all_clear([device(TOKEN_A)], "Відбій", TS)
    assert [r.time_to_live for r in requests] == [60, 300, 300]


async def test_a_warning_and_an_all_clear_vibrate_without_sound_on_every_phone():
    phones = [device(TOKEN_A), device(TOKEN_B, critical=True), device(TOKEN_C, warnings=False)]
    for title, send, reached in (
        ("Загроза балістики", lambda service: service.send_detection(phones, WARNING, TS),
         [TOKEN_A, TOKEN_B]),
        ("Відбій тривоги", lambda service: service.send_all_clear(phones, "Відбій тривоги", TS),
         [TOKEN_A, TOKEN_B, TOKEN_C]),
    ):
        service, _ = make_service()
        requests = watch_requests(service)
        assert await send(service) == len(reached), title
        assert [r.device_token for r in requests] == reached, title
        for request in requests:
            assert request.message["aps"] == {
                "alert": {"title": title}, "sound": "silent.caf",
                "interruption-level": "time-sensitive",
            }, (title, request.device_token)


async def test_the_comet_turns_purple_in_a_threat_and_a_rocket_in_a_launch_but_not_in_the_feed():
    service, _ = make_service()
    requests = watch_requests(service)
    for text, severity in (
        ("☄️ Загроза застосування балістичного озброєння з півночі!", "warning"),
        ("☄ Виходи Курськ\nдалі ☄ на Чернігів", "warning"),
        ("☄ 6х Балістичних ракет у напрямку Бровари Київ", "inbound"),
    ):
        await service.send_detection(
            [device(TOKEN_A)],
            DetectedThreat(type="ballistic", text=text, severity=severity), TS,
        )
    threat, launch_elsewhere, launch = (r.message for r in requests)
    assert threat["aps"]["alert"]["title"] == "🟣 Загроза застосування балістичного озброєння з півночі!"
    assert threat["text"] == "☄️ Загроза застосування балістичного озброєння з півночі!"
    assert launch_elsewhere["aps"]["alert"] == {"title": "🟣 Виходи Курськ", "body": "далі 🟣 на Чернігів"}
    assert launch["aps"]["alert"]["title"] == "🚀 6х Балістичних ракет у напрямку Бровари Київ"
    for message in (threat, launch_elsewhere, launch):
        assert "☄" not in json.dumps(message["aps"], ensure_ascii=False)


async def test_a_launch_push_carries_the_whole_message_at_high_priority():
    service, _ = make_service()
    requests = watch_requests(service)
    reached = await service.send_detection([device(TOKEN_A)], LAUNCH, TS, source="rocketskyiv")
    assert reached == 1
    [request] = requests
    assert (request.push_type, request.priority) == (PushType.ALERT, 10)
    assert request.message == {
        "aps": {
            "alert": {"title": "Балістика на Київ"},
            "sound": "alert.caf",
            "interruption-level": "time-sensitive",
        },
        "kind": "detection",
        "type": "ballistic",
        "severity": "inbound",
        "source": "rocketskyiv",
        "text": "Балістика на Київ",
        "ts": "2026-08-01T15:00:00+03:00",
    }


async def test_warning_skips_devices_that_muted_warnings():
    service, _ = make_service()
    requests = watch_requests(service)
    delivered = await service.send_detection(
        [device(TOKEN_A, warnings=False), device(TOKEN_B)],
        DetectedThreat(type="ballistic", text="Загроза балістики", severity="warning"),
        TS,
    )
    assert delivered == 1
    assert [r.device_token for r in requests] == [TOKEN_B]


async def test_inbound_reaches_devices_that_muted_warnings():
    service, _ = make_service()
    requests = watch_requests(service)
    delivered = await service.send_detection(
        [device(TOKEN_A, warnings=False), device(TOKEN_B)],
        DetectedThreat(type="ballistic", text="Балістика на Київ"),
        TS,
    )
    assert delivered == 2
    assert sorted(r.device_token for r in requests) == [TOKEN_A, TOKEN_B]


async def test_the_siren_follows_the_sound_volume_and_critical_switch_of_each_phone():
    def critical(name: str, volume: float) -> dict:
        return {"critical": 1, "name": name, "volume": volume}

    for critical_alerts, rows in (
        (True, [
            ({}, "alert.caf", "time-sensitive"),
            ({"sound": "alert.caf", "critical": False}, "alert.caf", "time-sensitive"),
            ({"sound": "opovishchennia.caf"}, "opovishchennia.caf", "time-sensitive"),
            ({"critical": True, "critical_volume": None}, critical("alert.caf", 1.0), "critical"),
            ({"critical": True, "critical_volume": 0.35}, critical("alert.caf", 0.35), "critical"),
            ({"critical": True, "critical_volume": 7.0}, critical("alert.caf", 1.0), "critical"),
            ({"critical": True, "critical_volume": 0.0}, critical("alert.caf", 0.0), "critical"),
            ({"critical": True, "sound": "pulse.caf"}, critical("pulse.caf", 1.0), "critical"),
        ]),
        (False, [
            ({"critical": True, "critical_volume": 0.5}, "alert.caf", "time-sensitive"),
        ]),
    ):
        service, _ = make_service(critical_alerts)
        requests = watch_requests(service)
        phones = [{"token": f"{i:064x}", **prefs} for i, (prefs, _, _) in enumerate(rows)]
        assert await service.send_detection(phones, LAUNCH, TS) == len(rows)
        aps = {r.device_token: r.message["aps"] for r in requests}
        for phone, (prefs, sound, level) in zip(phones, rows):
            sent = aps[phone["token"]]
            assert (sent["sound"], sent["interruption-level"]) == (sound, level), prefs


async def test_live_activity_start_payload_targets_the_la_topic():
    service, _ = make_service()
    requests = watch_requests(service)
    state = {"state": "active", "severity": "inbound", "count": 1}
    delivered = await service.send_live_activity(
        [TOKEN_A], "start", state, TS, attributes={"episode": 1},
    )
    assert delivered == 1
    request = requests[0]
    assert request.push_type is PushType.LIVEACTIVITY
    assert request.apns_topic == "comeodore.airdanger.push-type.liveactivity"
    aps = request.message["aps"]
    assert aps["event"] == "start"
    assert aps["attributes-type"] == "ThreatActivityAttributes"
    assert aps["attributes"] == {"episode": 1}
    assert aps["content-state"] == state
    assert aps["timestamp"] == int(TS.timestamp())
    assert aps["stale-date"] == int(TS.timestamp()) + 1800


async def test_live_activity_text_and_banner_swap_the_comet_by_the_episode_severity():
    service, _ = make_service()
    requests = watch_requests(service)
    warning = {"state": "active", "type": "ballistic", "severity": "warning", "text": "☄ Виходи Курськ"}
    inbound = {**warning, "severity": "inbound", "text": "☄ Балістика на Київ"}
    await service.send_live_activity([TOKEN_A], "start", warning, TS)
    await service.send_live_activity([TOKEN_A], "update", inbound, TS)
    started, updated = (r.message["aps"] for r in requests)
    assert started["content-state"]["text"] == "🟣 Виходи Курськ"
    assert started["alert"]["body"] == "🟣 Виходи Курськ"
    assert updated["content-state"]["text"] == "🚀 Балістика на Київ"
    assert warning["text"] == "☄ Виходи Курськ"


async def test_a_live_activity_end_waits_hours_for_an_offline_phone_and_then_goes_away():
    service, _ = make_service()
    requests = watch_requests(service)
    await service.send_live_activity(
        [TOKEN_A], "end", {"state": "clear", "startedAt": TS.timestamp()}, TS,
        dismissal_at=TS + timedelta(seconds=600),
    )
    [request] = requests
    aps = request.message["aps"]
    assert aps["event"] == "end"
    assert "attributes-type" not in aps
    assert aps["dismissal-date"] == int(TS.timestamp()) + 600
    assert aps["relevance-score"] == TS.timestamp()
    assert request.time_to_live == 14400


async def test_live_activity_update_priority_passes_through():
    service, _ = make_service()
    requests = watch_requests(service)
    await service.send_live_activity(
        [TOKEN_A], "update", {"count": 2}, TS, priority=5,
    )
    assert requests[0].priority == 5
    assert requests[0].time_to_live == 300


# `TestPushText` in the app: the phone looks the test push up by these exact keys.
TEST_TITLE = "Тестове сповіщення"
TEST_BODY_CRITICAL = (
    "Так виглядатиме сповіщення про підтверджений пуск — воно лунає навіть у "
    "беззвучному режимі та в «Не турбувати»."
)
TEST_BODY = "Так виглядатиме сповіщення про підтверджений пуск — з гучністю дзвінка."


async def test_a_test_push_is_a_launch_push_with_the_apps_own_texts():
    service, _ = make_service()
    requests = watch_requests(service)
    outcome = await service.send_test(device(TOKEN_A, sound="pulse.caf"))
    await service.send_detection(
        [device(TOKEN_A, sound="pulse.caf")],
        DetectedThreat(type="ballistic", text="Пуск", severity="inbound"), datetime.now(UTC),
    )
    test, launch = requests
    assert outcome == SendOutcome(TOKEN_A, True)
    assert test.message == {
        "aps": {
            "alert": {"title-loc-key": TEST_TITLE, "loc-key": TEST_BODY},
            "sound": "pulse.caf",
            "interruption-level": "time-sensitive",
        },
        "test": True,
    }
    assert (test.device_token, test.collapse_key) == (TOKEN_A, "test")
    for field in ("push_type", "priority", "time_to_live", "apns_topic"):
        assert getattr(test, field) == getattr(launch, field)
    assert (test.push_type, test.priority, test.time_to_live) == (PushType.ALERT, 10, 60)
    assert launch.collapse_key is None


async def test_a_test_push_is_critical_at_the_devices_volume_like_its_launch_push():
    service, _ = make_service()
    requests = watch_requests(service)
    phone = device(TOKEN_A, sound="opovishchennia.caf", critical=True, critical_volume=0.4)
    await service.send_test(phone)
    await service.send_detection(
        [phone], DetectedThreat(type="ballistic", text="Пуск", severity="inbound"),
        datetime.now(UTC),
    )
    test, launch = (r.message["aps"] for r in requests)
    assert test == {
        "alert": {"title-loc-key": TEST_TITLE, "loc-key": TEST_BODY_CRITICAL},
        "sound": {"critical": 1, "name": "opovishchennia.caf", "volume": 0.4},
        "interruption-level": "critical",
    }
    assert (test["sound"], test["interruption-level"]) == (
        launch["sound"], launch["interruption-level"])


async def test_a_test_push_does_not_promise_a_siren_the_server_has_switched_off():
    service, _ = make_service(critical_alerts=False)
    requests = watch_requests(service)
    await service.send_test(device(TOKEN_A, critical=True, critical_volume=0.4))
    aps = requests[0].message["aps"]
    assert aps["alert"]["loc-key"] == TEST_BODY
    assert (aps["sound"], aps["interruption-level"]) == ("alert.caf", "time-sensitive")


async def test_a_refused_test_push_retires_only_a_token_apns_confirms_dead():
    for reason, gone in (("Unregistered", [TOKEN_A]), ("BadDeviceToken", []),
                         ("TooManyRequests", [])):
        service, removed = make_service()
        watch_requests(service, {TOKEN_A: reason})
        assert await service.send_test(device(TOKEN_A)) == SendOutcome(TOKEN_A, False, reason)
        assert removed == gone
