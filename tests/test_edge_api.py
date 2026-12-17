import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
from fastapi import FastAPI

from app.api import EDGE_SILENT_SEC, router
from test_pipeline import FakeDB, make_ctx

KEY = "edge-secret"


class EdgeDB(FakeDB):
    def __init__(self, devices: int = 1) -> None:
        super().__init__(devices=devices, la_devices=1)
        self.deleted: list[str] = []
        self.keys: set[tuple] = set()

    async def has_push(self, channel, type_, ts, text):
        return (channel, type_, ts, text) in self.keys

    async def insert_push(self, channel, type_, severity, text, ts, pushed=True, msg_id=None):
        await super().insert_push(channel, type_, severity, text, ts, pushed=pushed,
                                  msg_id=msg_id)
        self.keys.add((channel, type_, ts, text))

    async def delete_device(self, token):
        self.deleted.append(token)


def make_app(ctx) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.state.ctx = ctx
    return app


def client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def edge_ctx(edge_key: str = KEY):
    ctx = make_ctx(push_warnings=True, la_devices=1)
    ctx.db = EdgeDB()
    ctx.config.edge_key = edge_key
    return ctx


async def test_edge_routes_reject_a_missing_or_wrong_key():
    app = make_app(edge_ctx())
    async with client(app) as http:
        assert (await http.get("/edge/devices")).status_code == 401
        assert (await http.get("/edge/devices", headers={"x-edge-key": "nope"})).status_code == 401


async def test_edge_routes_are_closed_when_no_key_is_configured():
    app = make_app(edge_ctx(edge_key=""))
    async with client(app) as http:
        assert (await http.get("/edge/devices", headers={"x-edge-key": ""})).status_code == 401


async def test_edge_gets_the_device_list():
    app = make_app(edge_ctx())
    async with client(app) as http:
        response = await http.get("/edge/devices", headers={"x-edge-key": KEY})
    assert response.status_code == 200
    assert len(response.json()["devices"]) == 1


async def test_a_reported_alert_lands_in_the_feed_once_and_starts_a_live_activity():
    ctx = edge_ctx()
    app = make_app(ctx)
    now = datetime.now(UTC)
    decision = {"channel": "kpszsu", "type": "ballistic", "severity": "inbound",
                "text": "Балістика на Київ", "push_text": "Балістика на Київ",
                "ts": now.isoformat(), "pushed": True}
    async with client(app) as http:
        first = await http.post("/edge/report", headers={"x-edge-key": KEY},
                                json={"decisions": [decision], "dead_tokens": ["AA" * 32]})
        again = await http.post("/edge/report", headers={"x-edge-key": KEY},
                                json={"decisions": [decision]})
    assert first.json() == {"stored": 1, "removed": 1}
    assert again.json() == {"stored": 0, "removed": 0}
    assert ctx.db.pushes == [("kpszsu", "ballistic", "inbound", "Балістика на Київ", True)]
    assert ctx.db.deleted == ["aa" * 32]
    assert [event for event, _, _ in ctx.push.activity] == ["start"]


async def test_a_reported_message_id_is_stored_and_an_old_edge_without_it_still_reports():
    ctx = edge_ctx()
    app = make_app(ctx)
    now = datetime.now(UTC)
    base = {"channel": "kpszsu", "type": "ballistic", "severity": "warning",
            "push_text": "", "pushed": False}
    async with client(app) as http:
        response = await http.post("/edge/report", headers={"x-edge-key": KEY}, json={
            "decisions": [
                {**base, "text": "Балістика", "ts": now.isoformat(), "msg_id": 102189},
                {**base, "text": "Балістика 2", "ts": now.isoformat()},
            ],
        })
        bad = await http.post("/edge/report", headers={"x-edge-key": KEY}, json={
            "decisions": [{**base, "text": "x", "ts": now.isoformat(), "msg_id": 0}],
        })
    assert response.json()["stored"] == 2
    assert ctx.db.msg_ids == [102189, None]
    assert bad.status_code == 422


async def test_a_wrong_key_of_the_same_length_is_rejected():
    app = make_app(edge_ctx())
    async with client(app) as http:
        wrong = "x" * len(KEY)
        assert (await http.get("/edge/devices", headers={"x-edge-key": wrong})).status_code == 401


async def test_two_posts_in_the_same_second_both_reach_the_feed():
    ctx = edge_ctx()
    now = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=10)
    first = await ctx.record_edge_decision(
        "war_monitor", "ballistic", "inbound", "☄ Вихід балістики на Київ", "", now, True)
    second = await ctx.record_edge_decision(
        "war_monitor", "ballistic", "inbound", "‼️ Балістика на Київ", "", now, True)
    again = await ctx.record_edge_decision(
        "war_monitor", "ballistic", "inbound", "‼️ Балістика на Київ", "", now, True)
    assert (first, second, again) == (True, True, False)
    assert len(ctx.db.pushes) == 2


async def test_a_report_with_an_unknown_type_or_a_bad_token_is_refused():
    app = make_app(edge_ctx())
    now = datetime.now(UTC).isoformat()
    bad_type = {"channel": "kpszsu", "type": "drone", "severity": "inbound",
                "text": "x", "ts": now, "pushed": True}
    async with client(app) as http:
        typed = await http.post("/edge/report", headers={"x-edge-key": KEY},
                                json={"decisions": [bad_type]})
        tokened = await http.post("/edge/report", headers={"x-edge-key": KEY},
                                  json={"dead_tokens": ["not-a-token"]})
    assert typed.status_code == 422
    assert tokened.status_code == 422


async def test_an_old_reported_alert_fills_the_feed_without_a_live_activity():
    ctx = edge_ctx()
    old = datetime.now(UTC) - timedelta(minutes=10)
    stored = await ctx.record_edge_decision(
        "kpszsu", "ballistic", "inbound", "Балістика на Київ", "", old, True)
    assert stored
    assert ctx.db.pushes == [("kpszsu", "ballistic", "inbound", "Балістика на Київ", True)]
    assert ctx.push.activity == []


async def test_a_reported_all_clear_ends_the_live_activity():
    ctx = edge_ctx()
    now = datetime.now(UTC)
    await ctx.record_edge_decision("kpszsu", "ballistic", "inbound", "Балістика на Київ",
                                   "Балістика на Київ", now - timedelta(minutes=1), True)
    await ctx.record_edge_decision("kpszsu", "all_clear", "clear", "Відбій", "", now, True)
    assert [event for event, _, _ in ctx.push.activity] == ["start", "end"]


async def health_of(ctx) -> dict:
    async with client(make_app(ctx)) as http:
        return (await http.get("/health")).json()


def edge_only_ctx(started_ago: float = 0.0):
    ctx = edge_ctx()
    ctx.config.ingest_enabled = False
    ctx.started_at = time.time() - started_ago
    return ctx


async def test_health_does_not_degrade_when_ingest_is_switched_off():
    body = await health_of(edge_only_ctx())
    assert body["status"] == "ok"
    assert body["ingest"] == "off"


async def test_health_gives_the_edge_five_minutes_after_a_restart():
    body = await health_of(edge_only_ctx(started_ago=EDGE_SILENT_SEC - 10))
    assert (body["status"], body["edge"], body["edge_last_seen_sec"]) == ("ok", "waiting", None)


async def test_health_degrades_when_the_edge_never_comes():
    body = await health_of(edge_only_ctx(started_ago=EDGE_SILENT_SEC + 10))
    assert (body["status"], body["edge"]) == ("degraded", "silent")


def sources(mtproto="ok", tme="ok", **channels):
    report = {ch: {"tme": tme, "mtproto": "ok" if mtproto == "ok" else mtproto}
              for ch in ("rocketskyiv", "war_monitor", "kpszsu")}
    for ch, states in channels.items():
        report[ch] = states
    return {"mtproto": mtproto, "channels": report}


async def reported(ctx, body) -> dict:
    async with client(make_app(ctx)) as http:
        response = await http.post("/edge/health", headers={"x-edge-key": KEY}, json=body)
        assert response.status_code == 200
        return (await http.get("/health")).json()


async def test_an_edge_visit_keeps_health_green():
    ctx = edge_only_ctx(started_ago=3600)
    async with client(make_app(ctx)) as http:
        await http.get("/edge/devices", headers={"x-edge-key": KEY})
        await http.post("/edge/health", headers={"x-edge-key": KEY}, json=sources())
        body = (await http.get("/health")).json()
    assert (body["status"], body["edge"], body["edge_last_seen_sec"]) == ("ok", "ok", 0)


async def test_health_shows_mtproto_and_tme_from_the_edge():
    body = await reported(edge_only_ctx(started_ago=3600), sources())
    assert (body["status"], body["mtproto"], body["tme"]) == ("ok", "ok", "ok")
    assert body["channels"]["kpszsu"] == {"tme": "ok", "mtproto": "ok"}


async def test_one_unreachable_tme_channel_degrades_health():
    body = await reported(edge_only_ctx(started_ago=3600),
                          sources(kpszsu={"tme": "unreachable", "mtproto": "ok"}))
    assert (body["status"], body["mtproto"], body["tme"]) == ("degraded", "ok", "down")
    assert body["channels"]["kpszsu"]["tme"] == "unreachable"


async def test_changed_markup_degrades_health():
    body = await reported(edge_only_ctx(started_ago=3600),
                          sources(war_monitor={"tme": "blind", "mtproto": "ok"}))
    assert (body["status"], body["tme"]) == ("degraded", "down")


async def test_one_channel_failing_to_pull_degrades_health():
    body = await reported(edge_only_ctx(started_ago=3600),
                          sources(rocketskyiv={"tme": "ok", "mtproto": "failing"}))
    assert (body["status"], body["mtproto"], body["tme"]) == ("degraded", "failing", "ok")


async def test_a_rejected_session_degrades_health():
    body = await reported(edge_only_ctx(started_ago=3600), sources(mtproto="rejected"))
    assert (body["status"], body["mtproto"]) == ("degraded", "rejected")


async def test_mtproto_down_degrades_health():
    body = await reported(edge_only_ctx(started_ago=3600), sources(mtproto="down"))
    assert (body["status"], body["mtproto"]) == ("degraded", "down")


async def test_sources_still_starting_keep_health_green():
    body = await reported(edge_only_ctx(started_ago=3600),
                          sources(mtproto="starting", tme="starting"))
    assert (body["status"], body["mtproto"], body["tme"]) == ("ok", "starting", "starting")


async def test_an_edge_that_never_reports_its_sources_degrades_health():
    ctx = edge_only_ctx(started_ago=3600)
    async with client(make_app(ctx)) as http:
        await http.get("/edge/devices", headers={"x-edge-key": KEY})
        body = (await http.get("/health")).json()
    assert (body["status"], body["edge"], body["mtproto"], body["tme"]) == (
        "degraded", "ok", "unknown", "unknown")


async def test_a_stale_source_report_degrades_health():
    ctx = edge_only_ctx(started_ago=3600)
    ctx.edge_health = sources()
    ctx.edge_health_at = time.time() - EDGE_SILENT_SEC - 1
    ctx.edge_seen_at = time.time()
    body = await health_of(ctx)
    assert (body["status"], body["mtproto"], body["tme"]) == ("degraded", "unknown", "unknown")


async def test_sources_wait_for_the_first_report_after_a_restart():
    body = await health_of(edge_only_ctx())
    assert (body["status"], body["mtproto"], body["tme"]) == ("ok", "waiting", "waiting")


async def test_a_source_report_needs_the_key_and_sane_states():
    ctx = edge_only_ctx(started_ago=3600)
    async with client(make_app(ctx)) as http:
        keyless = await http.post("/edge/health", json=sources())
        odd = await http.post("/edge/health", headers={"x-edge-key": KEY},
                              json={"mtproto": "OK!", "channels": {}})
    assert (keyless.status_code, odd.status_code) == (401, 422)
    assert ctx.edge_health is None


async def test_a_report_counts_as_a_visit():
    ctx = edge_only_ctx(started_ago=3600)
    async with client(make_app(ctx)) as http:
        await http.post("/edge/report", headers={"x-edge-key": KEY}, json={})
    assert (await health_of(ctx))["edge"] == "ok"


async def test_home_polling_reports_its_own_tme_state():
    ctx = edge_ctx()
    ctx.ingest = SimpleNamespace(connected=True, last_message_at={},
                                 channel_state=lambda channel: "ok")
    body = await health_of(ctx)
    assert (body["status"], body["tme"]) == ("ok", "ok")


async def test_health_degrades_after_five_silent_minutes():
    ctx = edge_only_ctx(started_ago=3600)
    ctx.edge_seen_at = time.time() - EDGE_SILENT_SEC - 1
    body = await health_of(ctx)
    assert (body["status"], body["edge"]) == ("degraded", "silent")
    assert body["edge_last_seen_sec"] >= EDGE_SILENT_SEC


async def test_a_wrong_key_is_not_a_visit():
    ctx = edge_only_ctx(started_ago=3600)
    async with client(make_app(ctx)) as http:
        await http.get("/edge/devices", headers={"x-edge-key": "nope"})
    assert (await health_of(ctx))["status"] == "degraded"


async def test_a_silent_edge_does_not_degrade_home_polling():
    ctx = edge_ctx()
    ctx.started_at = time.time() - 3600
    ctx.ingest = SimpleNamespace(connected=True, last_message_at={},
                                 channel_state=lambda channel: "ok")
    body = await health_of(ctx)
    assert (body["status"], body["edge"]) == ("ok", "silent")
