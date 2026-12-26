from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import time

import httpx
from fastapi import FastAPI

from app.api import TEST_PUSH_EVERY_SEC, router
from app.push import SendOutcome

T0 = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)


class FakeDB:
    def __init__(self, rows: list[dict], known_tokens: tuple[str, ...] = ()) -> None:
        self.rows = rows
        self.calls: list[tuple] = []
        self.prefs: list[tuple] = []
        self.muted: list[bool | None] = []
        self.known = set(known_tokens)
        self.feedback: dict[tuple, str] = {}
        self.taken: set[tuple] = set()

    async def recent_pushes(self, limit: int, before: int | None = None) -> list[dict]:
        self.calls.append((limit, before))
        rows = self.rows
        if before is not None:
            rows = [r for r in rows if r["id"] < before]
        return rows[:limit]

    async def update_device_prefs(self, token, warnings=None, sound=None,
                                  la_start_token=None, la_update_token=None,
                                  critical=None, critical_volume=None, muted=None):
        self.prefs.append((token, warnings, sound, la_start_token, la_update_token,
                           critical, critical_volume))
        self.muted.append(muted)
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
    """Answers a test push the way APNs would: accepted, or refused with a reason."""

    def __init__(self, ok: bool = True, reason: str | None = None) -> None:
        self.ok = ok
        self.reason = reason
        self.tested: list[dict] = []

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


async def test_alerts_returns_recent_pushes():
    app = make_app(make_rows(2))
    async with make_client(app) as client:
        response = await client.get("/alerts")
    assert response.status_code == 200
    alerts = response.json()["alerts"]
    assert len(alerts) == 2
    assert alerts[0] == {
        "id": 2,
        "channel": "rocketskyiv",
        "type": "ballistic",
        "severity": "inbound",
        "text": "Балістика на Київ 0",
        "ts": "2026-08-01T12:00:00Z",
    }
    assert alerts[1]["severity"] == "warning"
    assert alerts[1]["channel"] == "war_monitor"

async def test_alerts_empty():
    app = make_app([])
    async with make_client(app) as client:
        response = await client.get("/alerts")
    assert response.status_code == 200
    assert response.json() == {"alerts": []}

async def test_alerts_default_limit_is_50():
    app = make_app([])
    async with make_client(app) as client:
        await client.get("/alerts")
    assert app.state.ctx.db.calls == [(50, None)]

async def test_alerts_limit_param_is_passed_through():
    app = make_app(make_rows(5))
    async with make_client(app) as client:
        response = await client.get("/alerts", params={"limit": 3})
    assert app.state.ctx.db.calls == [(3, None)]
    assert len(response.json()["alerts"]) == 3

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

async def test_device_prefs_are_updated():
    token = "Aa" * 32
    app = make_app([], known_tokens=(token.lower(),))
    async with make_client(app) as client:
        response = await client.patch(
            f"/devices/{token}", json={"warnings": False, "sound": "opovishchennia.caf"},
        )
    assert response.status_code == 200
    assert app.state.ctx.db.prefs == [
        (token.lower(), False, "opovishchennia.caf", None, None, None, None)
    ]


async def test_device_critical_prefs_are_updated():
    token = "aa" * 32
    app = make_app([], known_tokens=(token,))
    async with make_client(app) as client:
        response = await client.patch(
            f"/devices/{token}", json={"critical": True, "critical_volume": 0.4},
        )
    assert response.status_code == 200
    assert app.state.ctx.db.prefs == [
        (token, None, None, None, None, True, 0.4)
    ]


async def test_device_critical_volume_out_of_range_is_rejected():
    token = "aa" * 32
    app = make_app([], known_tokens=(token,))
    async with make_client(app) as client:
        assert (await client.patch(
            f"/devices/{token}", json={"critical_volume": 1.5},
        )).status_code == 422
        assert (await client.patch(
            f"/devices/{token}", json={"critical_volume": -0.1},
        )).status_code == 422
    assert app.state.ctx.db.prefs == []

async def test_device_prefs_reject_unknown_sound_and_empty_body():
    token = "aa" * 32
    app = make_app([], known_tokens=(token,))
    async with make_client(app) as client:
        assert (await client.patch(
            f"/devices/{token}", json={"sound": "airhorn.caf"},
        )).status_code == 422
        assert (await client.patch(f"/devices/{token}", json={})).status_code == 422
        assert (await client.patch(
            "/devices/zz", json={"warnings": True},
        )).status_code == 422
    assert app.state.ctx.db.prefs == []

async def test_device_prefs_for_unknown_token_is_404():
    app = make_app([])
    async with make_client(app) as client:
        response = await client.patch(
            f"/devices/{'bb' * 32}", json={"warnings": True},
        )
    assert response.status_code == 404

async def test_device_prefs_require_api_key_when_configured():
    token = "aa" * 32
    app = make_app([], api_key="secret", known_tokens=(token,))
    async with make_client(app) as client:
        assert (await client.patch(
            f"/devices/{token}", json={"warnings": False},
        )).status_code == 401
        good = await client.patch(
            f"/devices/{token}", json={"warnings": False},
            headers={"X-API-Key": "secret"},
        )
    assert good.status_code == 200

async def test_alerts_requires_api_key_when_configured():
    app = make_app([], api_key="secret")
    async with make_client(app) as client:
        assert (await client.get("/alerts")).status_code == 401
        good = await client.get("/alerts", headers={"X-API-Key": "secret"})
    assert good.status_code == 200


async def test_live_activity_tokens_are_stored_via_patch():
    token = "aa" * 32
    la_token = "Cd" * 40
    app = make_app([], known_tokens=(token,))
    async with make_client(app) as client:
        response = await client.patch(
            f"/devices/{token}",
            json={"la_start_token": la_token, "la_update_token": la_token},
        )
        assert response.status_code == 200
        assert (await client.patch(
            f"/devices/{token}", json={"la_start_token": "zz"},
        )).status_code == 422
    assert app.state.ctx.db.prefs == [
        (token, None, None, la_token.lower(), la_token.lower(), None, None),
    ]


async def test_a_device_is_muted_and_unmuted_through_its_prefs():
    token = "aa" * 32
    app = make_app([], known_tokens=(token,))
    async with make_client(app) as client:
        for body in ({"muted": True}, {"muted": False}):
            assert (await client.patch(f"/devices/{token}", json=body)).status_code == 200
        assert (await client.patch(
            f"/devices/{token}", json={"muted": "maybe"},
        )).status_code == 422
    assert app.state.ctx.db.muted == [True, False]


async def test_prefs_without_the_mute_switch_leave_it_alone():
    token = "aa" * 32
    app = make_app([], known_tokens=(token,))
    async with make_client(app) as client:
        assert (await client.patch(
            f"/devices/{token}", json={"warnings": False},
        )).status_code == 200
    assert app.state.ctx.db.muted == [None]


async def test_alerts_pass_through_pushed_message_id_and_review():
    row = {**make_rows(1)[0], "pushed": False, "msg_id": 102189, "review_verdict": "nothing"}
    app = make_app([row])
    async with make_client(app) as client:
        alert = (await client.get("/alerts")).json()["alerts"][0]
    assert alert["pushed"] is False
    assert alert["msg_id"] == 102189
    assert alert["review_verdict"] == "nothing"


async def test_feedback_is_stored_per_device_and_alert():
    token = "Ab" * 32
    app = make_app(make_rows(2), known_tokens=(token.lower(),))
    async with make_client(app) as client:
        response = await client.post("/feedback", json={
            "token": token, "alert_id": 2, "expected": "siren"})
    assert response.status_code == 200
    assert app.state.ctx.db.feedback == {(2, token.lower()): "siren"}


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


async def test_feedback_body_is_validated():
    token = "ab" * 32
    app = make_app(make_rows(1), known_tokens=(token,))
    async with make_client(app) as client:
        for body in (
            {"token": token, "alert_id": 1, "expected": "panic"},
            {"token": token, "alert_id": 0, "expected": "siren"},
            {"token": "xyz", "alert_id": 1, "expected": "siren"},
            {"token": token, "alert_id": 1},
        ):
            assert (await client.post("/feedback", json=body)).status_code == 422
    assert app.state.ctx.db.feedback == {}


async def test_feedback_requires_api_key_when_configured():
    token = "ab" * 32
    app = make_app(make_rows(1), api_key="secret", known_tokens=(token,))
    body = {"token": token, "alert_id": 1, "expected": "siren"}
    async with make_client(app) as client:
        assert (await client.post("/feedback", json=body)).status_code == 401
        ok = await client.post("/feedback", json=body, headers={"x-api-key": "secret"})
    assert ok.status_code == 200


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


async def test_a_test_push_for_an_unregistered_token_is_404_and_sends_nothing():
    app = make_app([])
    async with make_client(app) as client:
        assert (await client.post(f"/devices/{'bb' * 32}/test")).status_code == 404
        assert (await client.post("/devices/zz/test")).status_code == 422
    assert app.state.ctx.push.tested == []


async def test_a_second_test_push_within_twenty_seconds_is_429_with_the_wait():
    token, other = "aa" * 32, "bb" * 32
    app = make_app([], known_tokens=(token, other))
    async with make_client(app) as client:
        assert (await client.post(f"/devices/{token}/test")).status_code == 204
        again = await client.post(f"/devices/{token}/test")
        assert again.status_code == 429
        assert 1 <= int(again.headers["retry-after"]) <= TEST_PUSH_EVERY_SEC
        assert (await client.post(f"/devices/{other}/test")).status_code == 204

        app.state.test_push_at[token] = time.monotonic() - TEST_PUSH_EVERY_SEC + 3.5
        soon = await client.post(f"/devices/{token}/test")
        assert (soon.status_code, soon.headers["retry-after"]) == (429, "4")

        app.state.test_push_at[token] = time.monotonic() - TEST_PUSH_EVERY_SEC
        assert (await client.post(f"/devices/{token}/test")).status_code == 204
    assert [d["token"] for d in app.state.ctx.push.tested] == [token, other, token]


async def test_a_refused_test_push_is_502_with_the_reason():
    token = "aa" * 32
    for reason, detail in (("TooManyRequests", "TooManyRequests"),
                           ("push disabled", "push disabled"), (None, "APNs unreachable")):
        app = make_app([], known_tokens=(token,), push=FakePush(ok=False, reason=reason))
        async with make_client(app) as client:
            response = await client.post(f"/devices/{token}/test")
        assert (response.status_code, response.json()) == (502, {"detail": detail})


async def test_a_test_push_to_a_token_apns_calls_dead_is_410():
    token = "aa" * 32
    for reason in ("Unregistered", "BadDeviceToken", "DeviceTokenNotForTopic"):
        app = make_app([], known_tokens=(token,), push=FakePush(ok=False, reason=reason))
        async with make_client(app) as client:
            response = await client.post(f"/devices/{token}/test")
        assert (response.status_code, response.json()) == (410, {"detail": reason})


async def test_a_test_push_requires_the_api_key_when_configured():
    token = "aa" * 32
    app = make_app([], api_key="secret", known_tokens=(token,))
    async with make_client(app) as client:
        assert (await client.post(f"/devices/{token}/test")).status_code == 401
        good = await client.post(f"/devices/{token}/test", headers={"X-API-Key": "secret"})
    assert good.status_code == 204
    assert len(app.state.ctx.push.tested) == 1
