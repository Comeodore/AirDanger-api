import os
from datetime import UTC, datetime, timedelta

import pytest

from app.db import Database
from test_pipeline import make_ctx

TEST_DSN = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not TEST_DSN, reason="TEST_DATABASE_URL is unset")

LA_START, LA_UPDATE = "c1" * 40, "c2" * 40


@pytest.fixture
async def db():
    database = await Database.connect(TEST_DSN)
    await database._pool.execute("TRUNCATE devices, pushes, feedback")
    yield database
    await database.close()


async def test_device_upsert_and_tokens(db):
    await db.upsert_device("aa" * 32)
    await db.upsert_device("aa" * 32)
    await db.upsert_device("bb" * 32)
    devices = sorted(await db.tokens(), key=lambda d: d["token"])
    assert [d["token"] for d in devices] == ["aa" * 32, "bb" * 32]
    assert all(d["warnings"] is True and d["sound"] == "alert.caf" for d in devices)


async def test_every_preference_has_a_default_and_stays_until_it_is_sent_again(db):
    for i, (column, default, *values) in enumerate((
        ("warnings", True, False, True),
        ("sound", "alert.caf", "opovishchennia.caf", "pulse.caf"),
        ("critical", False, True, False),
        ("critical_volume", 1.0, 0.4, 0.7),
        ("muted", False, True, False),
        ("la_start_token", None, LA_START, LA_UPDATE),
        ("la_update_token", None, LA_UPDATE, LA_START),
    )):
        token, registered_with_it = f"{i:064x}", f"{i + 100:064x}"
        other = {"sound": "pulse.caf"} if column == "warnings" else {"warnings": False}

        async def stored(device):
            return await db._pool.fetchval(f"SELECT {column} FROM devices WHERE token = $1", device)

        await db.upsert_device(token)
        assert await stored(token) == default, column
        for write in (db.update_device_prefs, db.upsert_device):
            for value in values:
                case = (column, value, write.__name__)
                assert await write(token, **{column: value}) is not False, case
                assert await stored(token) == value, case
                await db.upsert_device(token, model="iPhone17,1")
                assert await db.update_device_prefs(token, **other) is True, case
                assert await stored(token) == value, case
        await db.upsert_device(registered_with_it, **{column: values[0]})
        assert await stored(registered_with_it) == values[0], column
    assert await db.update_device_prefs("bb" * 32, warnings=True) is False

    phone = {"token": "aa" * 32, "warnings": False, "sound": "pulse.caf", "critical": True,
             "critical_volume": 0.4, "model": "iPhone17,1", "ios_version": "26.0.1"}
    await db.upsert_device(**phone)
    assert phone in await db.tokens()


async def test_a_deleted_device_gets_no_pushes_and_its_mark_stays(db):
    await db.upsert_device("aa" * 32)
    push_id = await _one_push(db)
    await db.add_feedback(push_id, "aa" * 32, "siren")
    await db.delete_device("aa" * 32)
    assert await db.tokens() == []
    assert await db._pool.fetchval("SELECT count(*) FROM feedback") == 1


async def test_recent_pushes_newest_first_with_limit(db):
    now = datetime.now(UTC)
    for i in range(3):
        await db.insert_push("rocketskyiv", "ballistic", "inbound", f"Ціль {i}",
                             now - timedelta(minutes=i))
    await db.insert_push("rocketskyiv", "ballistic", "inbound", "Тиха ціль",
                         now - timedelta(seconds=30), pushed=False)
    await db.insert_push("rocketskyiv", "ballistic", "inbound", "Стара ціль",
                         now - timedelta(hours=25))

    rows = await db.recent_pushes(10)
    assert [r["text"] for r in rows] == [
        "Ціль 0", "Тиха ціль", "Ціль 1", "Ціль 2", "Стара ціль",
    ]
    assert set(rows[0]) == {"id", "channel", "type", "severity", "text", "ts", "pushed",
                            "msg_id", "review_verdict"}

    rows = await db.recent_pushes(2)
    assert [r["text"] for r in rows] == ["Ціль 0", "Тиха ціль"]


async def test_recent_pushes_before_cursor_continues_without_gaps(db):
    now = datetime.now(UTC)
    for i in range(5):
        await db.insert_push("rocketskyiv", "ballistic", "inbound", f"Ціль {i}",
                             now - timedelta(minutes=i))

    first = await db.recent_pushes(2)
    second = await db.recent_pushes(2, before=first[-1]["id"])
    third = await db.recent_pushes(2, before=second[-1]["id"])
    texts = [r["text"] for r in first + second + third]
    assert texts == ["Ціль 0", "Ціль 1", "Ціль 2", "Ціль 3", "Ціль 4"]


async def test_two_posts_in_the_same_second_both_reach_the_feed_and_a_repeat_does_not(db):
    ctx = make_ctx()
    ctx.db = db
    at = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=10)
    first, second = "☄ Вихід балістики на Київ", "‼️ Балістика на Київ"
    stored = [await ctx.record_edge_decision("war_monitor", "ballistic", "inbound", text, "", at, True)
              for text in (first, second, second)]
    assert stored == [True, True, False]
    assert [r["text"] for r in await db.recent_pushes(10)] == [second, first]


async def test_only_pushed_threats_seed_the_cooldown_after_a_restart(db):
    now = datetime.now(UTC)
    for type_, severity, text, minutes, pushed in (
        ("ballistic", "inbound", "Ціль на Київ", 10, True),
        ("all_clear", "clear", "Відбій", 5, True),
        ("irbm", "warning", "Загроза МБР", 1, True),
        ("ballistic", "inbound", "Тиха ціль", 0.5, False),
    ):
        await db.insert_push("rocketskyiv", type_, severity, text,
                             now - timedelta(minutes=minutes), pushed=pushed)
    assert [r["text"] for r in await db.recent_pushes(10)] == [
        "Тиха ціль", "Загроза МБР", "Відбій", "Ціль на Київ"]
    assert [r["text"] for r in await db.pushes_since(now - timedelta(hours=1))] == [
        "Ціль на Київ", "Загроза МБР"]
    [row] = await db.pushes_since(now - timedelta(minutes=2))
    assert (row["channel"], row["type"], row["severity"]) == ("rocketskyiv", "irbm", "warning")


async def test_last_pushed_threat_and_clear(db):
    now = datetime.now(UTC)
    assert await db.last_pushed_threat() is None
    assert await db.last_pushed_clear() is None

    await db.insert_push("rocketskyiv", "ballistic", "inbound", "Ціль на Київ",
                         now - timedelta(minutes=10))
    await db.insert_push("rocketskyiv", "ballistic", "inbound", "Тиха ціль",
                         now - timedelta(minutes=2), pushed=False)
    await db.insert_push("rocketskyiv", "all_clear", "clear", "Відбій",
                         now - timedelta(minutes=5))

    threat_at = await db.last_pushed_threat()
    clear_at = await db.last_pushed_clear()
    assert abs((threat_at - (now - timedelta(minutes=10))).total_seconds()) < 1
    assert abs((clear_at - (now - timedelta(minutes=5))).total_seconds()) < 1


async def _one_push(db, **kwargs) -> int:
    await db.insert_push("kpszsu", "ballistic", "inbound", "Балістика на Київ",
                         datetime.now(UTC), **kwargs)
    return (await db.recent_pushes(1))[0]["id"]


async def test_message_id_and_review_reach_the_feed(db):
    push_id = await _one_push(db, pushed=False, msg_id=102189)
    await db._pool.execute(
        "UPDATE pushes SET review_verdict = 'nothing' WHERE id = $1", push_id)
    row = (await db.recent_pushes(1))[0]
    assert (row["pushed"], row["msg_id"], row["review_verdict"]) == (False, 102189, "nothing")


async def test_feedback_is_one_mark_per_device_and_a_new_verdict_requeues_it(db):
    await db.upsert_device("aa" * 32, model="iPhone18,4")
    push_id = await _one_push(db)
    assert await db.add_feedback(push_id, "bb" * 32, "nothing") == "unknown device"
    assert await db.add_feedback(push_id + 1, "aa" * 32, "nothing") == "unknown alert"
    assert await db.add_feedback(push_id, "aa" * 32, "nothing") == "ok"
    await db._pool.execute("UPDATE feedback SET request = 'r1'")
    assert await db.add_feedback(push_id, "aa" * 32, "nothing") == "ok"
    assert await db._pool.fetchval("SELECT request FROM feedback") == "r1"
    assert await db.add_feedback(push_id, "aa" * 32, "warning") == "ok"
    rows = await db._pool.fetch("SELECT expected, model, request FROM feedback")
    assert [tuple(r) for r in rows] == [("warning", "iPhone18,4", None)]


async def test_only_a_waiting_mark_can_be_withdrawn(db):
    await db.upsert_device("aa" * 32)
    push_id = await _one_push(db)
    assert await db.withdraw_feedback(push_id, "aa" * 32) == "unknown"
    await db.add_feedback(push_id, "aa" * 32, "siren")
    await db._pool.execute("UPDATE feedback SET request = 'r1'")
    assert await db.withdraw_feedback(push_id, "aa" * 32) == "taken"
    await db._pool.execute("UPDATE feedback SET request = NULL")
    assert await db.withdraw_feedback(push_id, "aa" * 32) == "ok"
    assert await db._pool.fetchval("SELECT count(*) FROM feedback") == 0


async def test_review_queue_takes_marks_and_records_a_verdict(db):
    from app.review import run

    await db.upsert_device("aa" * 32, model="iPhone18,4")
    push_id = await _one_push(db)
    await db.add_feedback(push_id, "aa" * 32, "nothing")
    async with db._pool.acquire() as conn:
        [[waiting]] = await run(conn, "pending", [])
        assert (waiting["push_id"], waiting["expected"], waiting["device"]) == (
            push_id, "nothing", "aa" * 4)
        assert await run(conn, "take", ["20261217-091500-mark", str(waiting["id"])]) == {"taken": 1}
        assert await run(conn, "pending", []) == []
        assert len(await run(conn, "marks", ["20261217-091500-mark"])) == 1
        assert await run(conn, "set", [str(push_id), "nothing", "cooldown echo"]) == {"updated": 1}
        [row] = await run(conn, "feed", ["2026-01-01T00:00:00+00:00", "2100-01-01T00:00:00+00:00"])
        assert row["review_verdict"] == "nothing"
        await run(conn, "set", [str(push_id), "right"])
    assert (await db.recent_pushes(1))[0]["review_verdict"] is None


async def test_review_devices_get_no_pushes_and_cannot_mark_until_they_come_back(db):
    await db.upsert_device("aa" * 32)
    await db.upsert_device("bb" * 32, model="iPhone17,1", reviewer=True,
                           la_start_token=LA_START, la_update_token=LA_UPDATE)
    push_id = await _one_push(db)
    assert await _senders(db) == (["aa" * 32], [], [])
    assert await db.add_feedback(push_id, "bb" * 32, "siren") == "unknown device"
    await db.upsert_device("bb" * 32)
    assert await _senders(db) == (["aa" * 32, "bb" * 32], [LA_START], [LA_UPDATE])


async def _senders(db) -> tuple[list[str], list[str], list[str]]:
    return (sorted(d["token"] for d in await db.tokens()),
            await db.la_start_tokens(), await db.la_update_tokens())


async def test_a_muted_device_is_in_no_senders_list_and_back_once_unmuted(db):
    await db.upsert_device("aa" * 32, la_start_token=LA_START, la_update_token=LA_UPDATE)
    await db.upsert_device("bb" * 32)

    assert await db.update_device_prefs("aa" * 32, muted=True) is True
    assert await _senders(db) == (["bb" * 32], [], [])
    assert await db.update_device_prefs("aa" * 32, muted=False) is True
    assert await _senders(db) == (["aa" * 32, "bb" * 32], [LA_START], [LA_UPDATE])

    await db.upsert_device("aa" * 32, muted=True)
    assert await _senders(db) == (["bb" * 32], [], [])
    await db.upsert_device("aa" * 32, muted=False)
    assert await _senders(db) == (["aa" * 32, "bb" * 32], [LA_START], [LA_UPDATE])


async def test_the_edge_stops_seeing_a_device_muted_through_the_api(db):
    from types import SimpleNamespace

    import httpx
    from fastapi import FastAPI

    from app.api import router

    class AcceptingPush:
        async def token_is_usable(self, token):
            return True

    app = FastAPI()
    app.include_router(router)
    app.state.ctx = SimpleNamespace(
        config=SimpleNamespace(api_key=None, edge_key="edge-secret"),
        db=db, push=AcceptingPush(), edge_seen_at=None,
    )
    token = "aa" * 32

    async def edge_tokens(http) -> list[str]:
        response = await http.get("/edge/devices", headers={"x-edge-key": "edge-secret"})
        return [d["token"] for d in response.json()["devices"]]

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://test") as http:
        assert (await http.post("/devices", json={"token": token})).status_code == 200
        assert await edge_tokens(http) == [token]
        assert (await http.patch(f"/devices/{token}", json={"muted": True})).status_code == 200
        assert await edge_tokens(http) == []
        assert (await http.post("/devices", json={"token": token})).status_code == 200
        assert await edge_tokens(http) == []
        assert (await http.post("/devices", json={"token": token, "muted": False})).status_code == 200
        assert await edge_tokens(http) == [token]
        assert (await http.post("/devices", json={"token": token, "muted": True})).status_code == 200
        assert await edge_tokens(http) == []
        assert (await http.patch(f"/devices/{token}", json={"muted": False})).status_code == 200
        assert await edge_tokens(http) == [token]


async def test_a_test_push_reaches_a_muted_and_a_review_device_and_stores_nothing(db):
    from types import SimpleNamespace

    import httpx
    from fastapi import FastAPI

    from app.api import router
    from app.push import PushService

    sent: list = []

    class AcceptingAPNs:
        async def send_notification(self, request):
            sent.append(request)
            return SimpleNamespace(is_successful=True, description=None)

    push = PushService(
        SimpleNamespace(apns_configured=False, critical_alerts=True),
        on_dead_token=db.delete_device,
    )
    push._apns = AcceptingAPNs()
    app = FastAPI()
    app.include_router(router)
    app.state.ctx = SimpleNamespace(config=SimpleNamespace(api_key=None), db=db, push=push)
    muted, reviewer = "aa" * 32, "bb" * 32
    await db.upsert_device(muted, sound="pulse.caf", critical=True, critical_volume=0.4, muted=True,
                           la_start_token=LA_START, la_update_token=LA_UPDATE)
    await db.upsert_device(reviewer, reviewer=True)
    assert await db.tokens() == []

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://test") as http:
        assert (await http.post(f"/devices/{muted}/test")).status_code == 204
        assert (await http.post(f"/devices/{reviewer}/test")).status_code == 204
        assert (await http.post(f"/devices/{'cc' * 32}/test")).status_code == 404

    assert [(r.device_token, r.message["aps"]["sound"], r.message["aps"]["interruption-level"])
            for r in sent] == [
        (muted, {"critical": 1, "name": "pulse.caf", "volume": 0.4}, "critical"),
        (reviewer, "alert.caf", "time-sensitive"),
    ]
    assert all(r.message["test"] is True and "ts" not in r.message for r in sent)
    assert await db.recent_pushes(10) == []
    assert await db._pool.fetchval("SELECT count(*) FROM devices WHERE muted") == 1
