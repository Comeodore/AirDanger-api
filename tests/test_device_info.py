from types import SimpleNamespace

import httpx
from fastapi import FastAPI

from app.api import router

TOKEN = "ab" * 32


class RecordingDB:
    def __init__(self) -> None:
        self.upserts: list[dict] = []

    async def upsert_device(self, token, warnings=None, sound=None, la_start_token=None,
                            la_update_token=None, critical=None, critical_volume=None,
                            model=None, ios_version=None, reviewer=False, muted=None):
        self.upserts.append({
            "token": token, "warnings": warnings, "sound": sound,
            "la_start_token": la_start_token, "la_update_token": la_update_token,
            "critical": critical, "critical_volume": critical_volume,
            "model": model, "ios_version": ios_version, "reviewer": reviewer, "muted": muted,
        })

    async def tokens(self):
        return [{"token": TOKEN}]


class AcceptingPush:
    async def token_is_usable(self, token):
        return True


def make_app() -> tuple[FastAPI, RecordingDB]:
    db = RecordingDB()
    app = FastAPI()
    app.include_router(router)
    app.state.ctx = SimpleNamespace(config=SimpleNamespace(api_key=None), db=db, push=AcceptingPush())
    return app, db


async def post(app: FastAPI, body: dict, headers: dict | None = None) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post("/devices", json=body, headers=headers)


async def test_a_registration_stores_every_field_of_its_body_and_only_those():
    full = {
        "token": TOKEN, "warnings": False, "sound": "pulse.caf",
        "critical": True, "critical_volume": 0.4, "muted": True,
        "la_start_token": "c1" * 40, "la_update_token": "c2" * 40,
        "model": "iPhone17,1", "ios_version": "26.0.1",
    }
    for body in (full, {"token": TOKEN}, {"token": TOKEN, "muted": True},
                 {"token": TOKEN, "muted": False}):
        app, db = make_app()
        assert (await post(app, body)).status_code == 200, body
        assert db.upserts == [{**dict.fromkeys(full), "reviewer": False, **body}], body


async def test_control_characters_never_reach_the_log_or_the_table():
    app, db = make_app()
    response = await post(app, {"token": TOKEN, "model": "iPhone17,1\nfake line",
                                "ios_version": "\x1b[31m"})
    assert response.status_code == 200
    [stored] = db.upserts
    assert (stored["model"], stored["ios_version"]) == ("iPhone17,1fake line", "[31m")


async def test_a_registration_from_apple_networks_is_a_reviewer():
    app, db = make_app()
    for ip in ("139.178.131.20", "17.58.1.1", "2a01:4f8::1", "91.200.1.1", "not-an-ip"):
        assert (await post(app, {"token": TOKEN}, {"cf-connecting-ip": ip})).status_code == 200
    assert [stored["reviewer"] for stored in db.upserts] == [True, True, False, False, False]
