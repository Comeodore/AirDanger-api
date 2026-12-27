from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
from fastapi import FastAPI

from app.api import router
from app.push import SendOutcome

T0 = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)
TOKEN = "aa" * 32


class FakeDB:
    def __init__(self, rows: list[dict], known_tokens: tuple[str, ...] = ()) -> None:
        self.rows = rows
        self.calls: list[tuple] = []
        self.prefs: list[tuple] = []
        self.known = set(known_tokens)
        self.feedback: dict[tuple, str] = {}
        self.taken: set[tuple] = set()

    async def recent_pushes(self, limit: int, before: int | None = None) -> list[dict]:
        self.calls.append((limit, before))
        rows = self.rows
        if before is not None:
            rows = [r for r in rows if r["id"] < before]
        return rows[:limit]

    async def upsert_device(self, token, *args, **kwargs):
        self.known.add(token)

    async def tokens(self):
        return [{"token": token} for token in self.known]

    async def update_device_prefs(self, token, warnings=None, sound=None,
                                  la_start_token=None, la_update_token=None,
                                  critical=None, critical_volume=None, muted=None):
        self.prefs.append((token, {
            "warnings": warnings, "sound": sound,
            "la_start_token": la_start_token, "la_update_token": la_update_token,
            "critical": critical, "critical_volume": critical_volume, "muted": muted,
        }))
        return token in self.known

    async def device(self, token):
        if token not in self.known:
            return None
        return {"token": token, "warnings": True, "sound": "pulse.caf",
                "critical": True, "critical_volume": 0.4}

    async def add_feedback(self, push_id, token, expected):
        if token not in self.known:
            return "unknown device"
        if push_id not in {r["id"] for r in self.rows}:
            return "unknown alert"
        self.feedback[(push_id, token)] = expected
        return "ok"

    async def withdraw_feedback(self, push_id, token):
        if (push_id, token) not in self.feedback:
            return "unknown"
        if (push_id, token) in self.taken:
            return "taken"
        del self.feedback[(push_id, token)]
        return "ok"


class FakePush:
    def __init__(self, ok: bool = True, reason: str | None = None) -> None:
        self.ok = ok
        self.reason = reason
        self.tested: list[dict] = []

    async def token_is_usable(self, token):
        return True

    async def send_test(self, device):
        self.tested.append(device)
        return SendOutcome(device["token"], self.ok, self.reason)


def make_app(
    rows: list[dict], api_key: str | None = None,
    known_tokens: tuple[str, ...] = (), push: FakePush | None = None,
) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.state.ctx = SimpleNamespace(
        config=SimpleNamespace(api_key=api_key),
        db=FakeDB(rows, known_tokens),
        push=push or FakePush(),
    )
    return app


def make_client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    )


def make_rows(count: int = 2) -> list[dict]:
    return [
        {
            "id": count - i,
            "channel": "rocketskyiv" if i % 2 == 0 else "war_monitor",
            "type": "ballistic",
            "severity": "inbound" if i % 2 == 0 else "warning",
            "text": f"Балістика на Київ {i}",
            "ts": T0 - timedelta(minutes=i),
        }
        for i in range(count)
    ]


async def test_the_feed_carries_every_field_the_app_decodes():
    rows = make_rows(2)
    rows[0].update(pushed=False, msg_id=102189, review_verdict="nothing")
    rows[1].update(pushed=True, msg_id=None, review_verdict=None)
    async with make_client(make_app(rows)) as client:
        response = await client.get("/alerts")
    assert response.status_code == 200
    assert response.json() == {"alerts": [
        {
            "id": 2, "channel": "rocketskyiv", "type": "ballistic", "severity": "inbound",
            "text": "Балістика на Київ 0", "ts": "2026-08-01T12:00:00Z",
            "pushed": False, "msg_id": 102189, "review_verdict": "nothing",
        },
        {
            "id": 1, "channel": "war_monitor", "type": "ballistic", "severity": "warning",
            "text": "Балістика на Київ 1", "ts": "2026-08-01T11:59:00Z",
            "pushed": True, "msg_id": None, "review_verdict": None,
        },
    ]}


async def test_alerts_before_cursor_pages_older_rows():
    app = make_app(make_rows(5))
    async with make_client(app) as client:
        response = await client.get("/alerts", params={"limit": 2, "before": 4})
    assert app.state.ctx.db.calls == [(2, 4)]
    assert [a["id"] for a in response.json()["alerts"]] == [3, 2]


async def test_alerts_params_are_validated():
    app = make_app([])
    async with make_client(app) as client:
        assert (await client.get("/alerts", params={"limit": 0})).status_code == 422
        assert (await client.get("/alerts", params={"limit": 201})).status_code == 422
        assert (await client.get("/alerts", params={"limit": "abc"})).status_code == 422
        assert (await client.get("/alerts", params={"before": 0})).status_code == 422
        assert (await client.get("/alerts", params={"before": "abc"})).status_code == 422
    assert app.state.ctx.db.calls == []


async def test_a_prefs_call_stores_the_sent_fields_and_no_others():
    unsent = dict.fromkeys(("warnings", "sound", "la_start_token", "la_update_token",
                            "critical", "critical_volume", "muted"))
    for body, stored in (
        ({"warnings": False, "sound": "opovishchennia.caf"},
         {"warnings": False, "sound": "opovishchennia.caf"}),
        ({"critical": True, "critical_volume": 0.4}, {"critical": True, "critical_volume": 0.4}),
        ({"la_start_token": "Cd" * 40, "la_update_token": "Ef" * 40},
         {"la_start_token": "cd" * 40, "la_update_token": "ef" * 40}),
        ({"muted": True}, {"muted": True}),
        ({"muted": False}, {"muted": False}),
        ({"warnings": False}, {"warnings": False}),
    ):
        app = make_app([], known_tokens=(TOKEN,))
        async with make_client(app) as client:
            response = await client.patch(f"/devices/{'Aa' * 32}", json=body)
        assert response.status_code == 200, body
        assert app.state.ctx.db.prefs == [(TOKEN, {**unsent, **stored})], body


async def test_a_bad_prefs_call_is_422_and_stores_nothing():
    app = make_app([], known_tokens=(TOKEN,))
    async with make_client(app) as client:
        for token, body in (
            (TOKEN, {"critical_volume": 1.5}),
            (TOKEN, {"critical_volume": -0.1}),
            (TOKEN, {"sound": "airhorn.caf"}),
            (TOKEN, {"la_start_token": "zz"}),
            (TOKEN, {"muted": "maybe"}),
            (TOKEN, {}),
            ("zz", {"warnings": True}),
        ):
            response = await client.patch(f"/devices/{token}", json=body)
            assert response.status_code == 422, (token, body)
    assert app.state.ctx.db.prefs == []


async def test_device_prefs_for_unknown_token_is_404():
    app = make_app([])
    async with make_client(app) as client:
        response = await client.patch(
            f"/devices/{'bb' * 32}", json={"warnings": True},
        )
    assert response.status_code == 404


async def test_every_app_route_needs_the_api_key_when_one_is_configured():
    app = make_app(make_rows(1), api_key="secret", known_tokens=(TOKEN,))
    async with make_client(app) as client:
        for method, path, body, status in (
            ("POST", "/devices", {"token": "bb" * 32}, 200),
            ("PATCH", f"/devices/{TOKEN}", {"warnings": False}, 200),
            ("POST", f"/devices/{TOKEN}/test", None, 204),
            ("GET", "/alerts", None, 200),
            ("POST", "/feedback", {"token": TOKEN, "alert_id": 1, "expected": "siren"}, 200),
            ("DELETE", f"/feedback/1/{TOKEN}", None, 200),
        ):
            for headers in ({}, {"X-API-Key": "wrong"}):
                refused = await client.request(method, path, json=body, headers=headers)
                assert refused.status_code == 401, (method, path, headers)
            allowed = await client.request(method, path, json=body, headers={"X-API-Key": "secret"})
            assert allowed.status_code == status, (method, path)
    assert len(app.state.ctx.db.prefs) == 1
    assert len(app.state.ctx.push.tested) == 1


async def test_a_mark_takes_the_apps_four_verdicts_and_nothing_else():
    app = make_app(make_rows(2), known_tokens=(TOKEN,))
    db = app.state.ctx.db
    async with make_client(app) as client:
        for verdict in ("nothing", "warning", "siren", "clear"):
            response = await client.post("/feedback", json={
                "token": "Aa" * 32, "alert_id": 2, "expected": verdict})
            assert response.status_code == 200, verdict
            assert db.feedback == {(2, TOKEN): verdict}, verdict
        db.feedback.clear()
        for body in (
            {"token": TOKEN, "alert_id": 1, "expected": "panic"},
            {"token": TOKEN, "alert_id": 0, "expected": "siren"},
            {"token": "xyz", "alert_id": 1, "expected": "siren"},
            {"token": TOKEN, "alert_id": 1},
        ):
            assert (await client.post("/feedback", json=body)).status_code == 422, body
    assert db.feedback == {}


async def test_feedback_from_an_unknown_device_or_for_an_unknown_alert_is_404():
    token = "ab" * 32
    app = make_app(make_rows(1), known_tokens=(token,))
    async with make_client(app) as client:
        stranger = await client.post("/feedback", json={
            "token": "cd" * 32, "alert_id": 1, "expected": "nothing"})
        missing = await client.post("/feedback", json={
            "token": token, "alert_id": 99, "expected": "nothing"})
    assert stranger.status_code == 404
    assert missing.status_code == 404
    assert app.state.ctx.db.feedback == {}


async def test_a_waiting_mark_can_be_withdrawn_but_not_one_under_review():
    token = "ab" * 32
    app = make_app(make_rows(2), known_tokens=(token,))
    db = app.state.ctx.db
    db.feedback = {(1, token): "siren", (2, token): "nothing"}
    db.taken = {(2, token)}
    async with make_client(app) as client:
        assert (await client.delete(f"/feedback/1/{token.upper()}")).status_code == 200
        assert (await client.delete(f"/feedback/2/{token}")).status_code == 409
        assert (await client.delete(f"/feedback/1/{token}")).status_code == 404
    assert db.feedback == {(2, token): "nothing"}


async def test_a_test_push_goes_to_the_device_that_asked_and_stores_nothing():
    token = "Aa" * 32
    app = make_app(make_rows(), known_tokens=(token.lower(),))
    async with make_client(app) as client:
        response = await client.post(f"/devices/{token}/test")
        feed = (await client.get("/alerts")).json()["alerts"]
    assert (response.status_code, response.content) == (204, b"")
    assert app.state.ctx.push.tested == [{
        "token": token.lower(), "warnings": True, "sound": "pulse.caf",
        "critical": True, "critical_volume": 0.4,
    }]
    assert len(feed) == len(make_rows())


async def test_a_test_push_that_was_not_sent_never_answers_2xx():
    for token, status in (("bb" * 32, 404), ("zz", 422)):
        app = make_app([], known_tokens=(TOKEN,))
        async with make_client(app) as client:
            assert (await client.post(f"/devices/{token}/test")).status_code == status, token
        assert app.state.ctx.push.tested == [], token
    for reason, status, detail in (
        ("Unregistered", 410, "Unregistered"),
        ("BadDeviceToken", 410, "BadDeviceToken"),
        ("DeviceTokenNotForTopic", 410, "DeviceTokenNotForTopic"),
        ("TooManyRequests", 502, "TooManyRequests"),
        ("push disabled", 502, "push disabled"),
        (None, 502, "APNs unreachable"),
    ):
        app = make_app([], known_tokens=(TOKEN,), push=FakePush(ok=False, reason=reason))
        async with make_client(app) as client:
            response = await client.post(f"/devices/{TOKEN}/test")
        assert (response.status_code, response.json()) == (status, {"detail": detail}), reason
