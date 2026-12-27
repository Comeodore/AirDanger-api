import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
from fastapi import FastAPI

from app.api import router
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


def sources(mtproto="ok", tme="ok", **channels):
    report = {ch: {"tme": tme, "mtproto": mtproto} for ch in ("rocketskyiv", "war_monitor", "kpszsu")}
    return {"mtproto": mtproto, "channels": {**report, **channels}}


EDGE_ROUTES = (
    ("GET", "/edge/devices", None),
    ("POST", "/edge/report", {}),
    ("POST", "/edge/health", sources()),
)


async def test_every_edge_route_needs_the_edge_key_and_a_health_report_sane_states():
    for configured, headers in (
        (KEY, {}),
        (KEY, {"x-edge-key": ""}),
        (KEY, {"x-edge-key": "nope"}),
        (KEY, {"x-edge-key": "x" * len(KEY)}),
        ("", {}),
        ("", {"x-edge-key": ""}),
    ):
        ctx = edge_ctx(edge_key=configured)
        async with client(make_app(ctx)) as http:
            for method, path, body in EDGE_ROUTES:
                response = await http.request(method, path, json=body, headers=headers)
                assert response.status_code == 401, (configured, headers, path)
        assert ctx.edge_health is None, (configured, headers)

    ctx = edge_ctx()
    async with client(make_app(ctx)) as http:
        odd = await http.post("/edge/health", headers={"x-edge-key": KEY},
                              json={"mtproto": "OK!", "channels": {}})
    assert odd.status_code == 422
    assert ctx.edge_health is None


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


async def test_health_turns_red_when_the_edge_is_silent_for_five_minutes():
    for uptime, last_visit, status, edge in (
        (0, None, "ok", "waiting"),
        (290, None, "ok", "waiting"),
        (310, None, "degraded", "silent"),
        (3600, 0, "ok", "ok"),
        (3600, 290, "ok", "ok"),
        (3600, 301, "degraded", "silent"),
    ):
        ctx = edge_only_ctx(started_ago=uptime)
        if last_visit is not None:
            ctx.edge_seen_at = time.time() - last_visit
            ctx.edge_health, ctx.edge_health_at = sources(), time.time()
        body = await health_of(ctx)
        assert (body["status"], body["edge"], body["edge_last_seen_sec"], body["ingest"]) == (
            status, edge, last_visit, "off"), (uptime, last_visit)

    for method, path, sent in EDGE_ROUTES:
        for key, edge in ((KEY, "ok"), ("nope", "silent")):
            ctx = edge_only_ctx(started_ago=3600)
            async with client(make_app(ctx)) as http:
                await http.request(method, path, json=sent, headers={"x-edge-key": key})
            assert (await health_of(ctx))["edge"] == edge, (path, key)


async def test_health_follows_the_sources_the_edge_reports():
    for report, status, mtproto, tme in (
        (sources(), "ok", "ok", "ok"),
        (sources(mtproto="starting", tme="starting"), "ok", "starting", "starting"),
        (sources(kpszsu={"tme": "unreachable", "mtproto": "ok"}), "degraded", "ok", "down"),
        (sources(war_monitor={"tme": "blind", "mtproto": "ok"}), "degraded", "ok", "down"),
        (sources(rocketskyiv={"tme": "ok", "mtproto": "failing"}), "degraded", "failing", "ok"),
        (sources(mtproto="rejected"), "degraded", "rejected", "ok"),
        (sources(mtproto="down"), "degraded", "down", "ok"),
    ):
        async with client(make_app(edge_only_ctx(started_ago=3600))) as http:
            response = await http.post("/edge/health", headers={"x-edge-key": KEY}, json=report)
            assert response.status_code == 200, report
            body = (await http.get("/health")).json()
        assert (body["status"], body["mtproto"], body["tme"], body["channels"]) == (
            status, mtproto, tme, report["channels"]), report

    for uptime, report_age, status, state in (
        (0, None, "ok", "waiting"),
        (3600, None, "degraded", "unknown"),
        (3600, 301, "degraded", "unknown"),
    ):
        ctx = edge_only_ctx(started_ago=uptime)
        ctx.edge_seen_at = time.time()
        if report_age is not None:
            ctx.edge_health, ctx.edge_health_at = sources(), time.time() - report_age
        body = await health_of(ctx)
        assert (body["status"], body["edge"], body["mtproto"], body["tme"]) == (
            status, "ok", state, state), (uptime, report_age)


async def test_home_polling_reports_its_own_tme_state_whether_the_edge_comes_or_not():
    for uptime, edge in ((0, "waiting"), (3600, "silent")):
        ctx = edge_ctx()
        ctx.started_at = time.time() - uptime
        ctx.ingest = SimpleNamespace(connected=True, last_message_at={},
                                     channel_state=lambda channel: "ok")
        body = await health_of(ctx)
        assert (body["status"], body["tme"], body["edge"]) == ("ok", "ok", edge), uptime
