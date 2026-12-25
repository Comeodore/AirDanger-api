from types import SimpleNamespace

import httpx
from fastapi import FastAPI

from app.api import router

TOKEN = "ab" * 32


class RecordingDB:
    def __init__(self) -> None:
        self.upserts: list[tuple] = []
        self.reviewers: list[bool] = []
        self.muted: list[bool | None] = []

    async def upsert_device(self, token, warnings=None, sound=None, la_start_token=None,
                            la_update_token=None, critical=None, critical_volume=None,
                            model=None, ios_version=None, reviewer=False, muted=None):
        self.upserts.append((token, model, ios_version))
        self.reviewers.append(reviewer)
        self.muted.append(muted)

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


async def test_registration_stores_the_model_and_ios_version():
    app, db = make_app()
    response = await post(app, {"token": TOKEN, "model": "iPhone17,1", "ios_version": "26.0.1"})
    assert response.status_code == 200
    assert db.upserts == [(TOKEN, "iPhone17,1", "26.0.1")]


async def test_older_builds_without_device_info_still_register():
    app, db = make_app()
    response = await post(app, {"token": TOKEN})
    assert response.status_code == 200
    assert db.upserts == [(TOKEN, None, None)]


async def test_registration_carries_the_mute_switch_and_older_builds_leave_it_alone():
    app, db = make_app()
    for body in ({"token": TOKEN, "muted": True}, {"token": TOKEN, "muted": False},
                 {"token": TOKEN}):
        assert (await post(app, body)).status_code == 200
    assert db.muted == [True, False, None]


async def test_an_oversized_model_is_rejected():
    app, _ = make_app()
    response = await post(app, {"token": TOKEN, "model": "x" * 65})
    assert response.status_code == 422


async def test_control_characters_never_reach_the_log_or_the_table():
    app, db = make_app()
    response = await post(app, {"token": TOKEN, "model": "iPhone17,1\nfake line",
                                "ios_version": "\x1b[31m"})
    assert response.status_code == 200
    assert db.upserts == [(TOKEN, "iPhone17,1fake line", "[31m")]


async def test_a_registration_from_apple_networks_is_a_reviewer():
    app, db = make_app()
    for ip in ("139.178.131.20", "17.58.1.1", "2a01:4f8::1", "91.200.1.1", "not-an-ip"):
        assert (await post(app, {"token": TOKEN}, {"cf-connecting-ip": ip})).status_code == 200
    assert db.reviewers == [True, True, False, False, False]
