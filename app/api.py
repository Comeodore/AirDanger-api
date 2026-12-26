import hmac
import ipaddress
import logging
import math
import time
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, Field, field_validator

from .push import SOUND_CHOICES, UNUSABLE_TOKEN_REASONS

logger = logging.getLogger(__name__)

router = APIRouter()


def _ctx(request: Request):
    return request.app.state.ctx

async def check_api_key(request: Request, x_api_key: Annotated[str | None, Header()] = None):
    expected = _ctx(request).config.api_key
    if expected and x_api_key != expected:
        raise HTTPException(status_code=401, detail="invalid api key")

async def check_edge_key(request: Request, x_edge_key: Annotated[str | None, Header()] = None):
    expected = _ctx(request).config.edge_key
    if not expected or not hmac.compare_digest(
        (x_edge_key or "").encode(), expected.encode(),
    ):
        raise HTTPException(status_code=401, detail="invalid edge key")

LA_TOKEN = Field(default=None, min_length=32, max_length=400, pattern=r"^[0-9a-fA-F]+$")

CRITICAL_VOLUME = Field(default=None, ge=0.0, le=1.0)


class DeviceRegistration(BaseModel):
    token: str = Field(min_length=32, max_length=200, pattern=r"^[0-9a-fA-F]+$")
    warnings: bool | None = None
    sound: str | None = None
    critical: bool | None = None
    critical_volume: float | None = CRITICAL_VOLUME
    la_start_token: str | None = LA_TOKEN
    la_update_token: str | None = LA_TOKEN
    muted: bool | None = None
    model: str | None = Field(default=None, max_length=64)
    ios_version: str | None = Field(default=None, max_length=32)

    @field_validator("model", "ios_version")
    @classmethod
    def _printable(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return "".join(ch for ch in value if ch.isprintable()).strip() or None

# App Review / TestFlight review devices register from Apple's own networks (seen:
# 139.178.128.0/17, AS714, on every build sent to Beta App Review).
APPLE_NETS = (ipaddress.ip_network("17.0.0.0/8"), ipaddress.ip_network("139.178.128.0/17"))


def from_apple(request: Request) -> bool:
    """Cloudflare puts the client's address in CF-Connecting-IP (the API is only
    reachable through the tunnel from outside; LAN callers aren't Apple)."""
    raw = request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "")
    try:
        address = ipaddress.ip_address(raw.strip())
    except ValueError:
        return False
    return any(address in net for net in APPLE_NETS)


@router.post("/devices", dependencies=[Depends(check_api_key)])
async def register_device(body: DeviceRegistration, request: Request) -> dict:
    ctx = _ctx(request)
    if body.sound is not None and body.sound not in SOUND_CHOICES:
        raise HTTPException(status_code=422, detail="unknown sound")
    token = body.token.lower()
    if not await ctx.push.token_is_usable(token):
        logger.warning("device registration rejected %s…, APNs does not accept this token",
                       token[:8])
        raise HTTPException(status_code=400, detail="unknown device token")
    reviewer = from_apple(request)
    await ctx.db.upsert_device(
        token, body.warnings, body.sound,
        _lower(body.la_start_token), _lower(body.la_update_token),
        body.critical, body.critical_volume, body.model, body.ios_version,
        reviewer=reviewer, muted=body.muted,
    )
    logger.info("device registered %s… critical=%s muted=%s model=%s ios=%s%s (%d get pushes)",
                token[:8], body.critical, body.muted, body.model, body.ios_version,
                " reviewer (Apple network, no pushes)" if reviewer else "",
                len(await ctx.db.tokens()))
    return {"ok": True}


def _lower(token: str | None) -> str | None:
    return token.lower() if token else None

class DevicePrefs(BaseModel):
    warnings: bool | None = None
    sound: str | None = None
    critical: bool | None = None
    critical_volume: float | None = CRITICAL_VOLUME
    la_start_token: str | None = LA_TOKEN
    la_update_token: str | None = LA_TOKEN
    muted: bool | None = None

@router.patch("/devices/{token}", dependencies=[Depends(check_api_key)])
async def update_device(
    token: Annotated[str, Path(min_length=32, max_length=200, pattern=r"^[0-9a-fA-F]+$")],
    body: DevicePrefs,
    request: Request,
) -> dict:
    ctx = _ctx(request)
    if all(value is None for value in (
        body.warnings, body.sound, body.critical, body.critical_volume,
        body.la_start_token, body.la_update_token, body.muted,
    )):
        raise HTTPException(status_code=422, detail="nothing to update")
    if body.sound is not None and body.sound not in SOUND_CHOICES:
        raise HTTPException(status_code=422, detail="unknown sound")
    token = token.lower()
    updated = await ctx.db.update_device_prefs(
        token, body.warnings, body.sound,
        _lower(body.la_start_token), _lower(body.la_update_token),
        body.critical, body.critical_volume, muted=body.muted,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="unknown device")
    logger.info(
        "device %s… prefs: warnings=%s sound=%s critical=%s volume=%s muted=%s "
        "la_start=%s la_update=%s",
        token[:8], body.warnings, body.sound, body.critical, body.critical_volume,
        body.muted, bool(body.la_start_token), bool(body.la_update_token))
    return {"ok": True}

TEST_PUSH_EVERY_SEC = 20


def wait_for_test_push(request: Request, token: str, now: float) -> int:
    """Seconds this device still has to wait for its next test push; 0 notes this one.

    Kept in memory: one process serves the API, and a restart only forgets a short wait."""
    state = request.app.state
    sent: dict[str, float] | None = getattr(state, "test_push_at", None)
    if sent is None:
        sent = state.test_push_at = {}
    for other in [t for t, at in sent.items() if now - at >= TEST_PUSH_EVERY_SEC]:
        del sent[other]
    if token in sent:
        return math.ceil(TEST_PUSH_EVERY_SEC - (now - sent[token]))
    sent[token] = now
    return 0


@router.post("/devices/{token}/test", status_code=204, response_class=Response,
             dependencies=[Depends(check_api_key)])
async def send_test_push(
    token: Annotated[str, Path(min_length=32, max_length=200, pattern=r"^[0-9a-fA-F]+$")],
    request: Request,
) -> None:
    """A real push to this one device, built like a confirmed launch: the app's "send a
    test notification" button. It goes out to a muted device and to a review device too,
    and is no alert: nothing reaches the feed, the Live Activity or the detector."""
    ctx = _ctx(request)
    token = token.lower()
    device = await ctx.db.device(token)
    if device is None:
        raise HTTPException(status_code=404, detail="unknown device")
    wait = wait_for_test_push(request, token, time.monotonic())
    if wait:
        raise HTTPException(status_code=429, detail="too many test pushes",
                            headers={"Retry-After": str(wait)})
    outcome = await ctx.push.send_test(device)
    if outcome.ok:
        logger.info("test push to %s… accepted by APNs", token[:8])
        return
    logger.warning("test push to %s… not sent: %s", token[:8], outcome.reason or "no answer")
    if outcome.reason in UNUSABLE_TOKEN_REASONS:
        raise HTTPException(status_code=410, detail=outcome.reason)
    raise HTTPException(status_code=502, detail=outcome.reason or "APNs unreachable")


@router.get("/alerts", dependencies=[Depends(check_api_key)])
async def alerts(
    request: Request,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before: Annotated[int | None, Query(ge=1)] = None,
) -> dict:
    return {"alerts": await _ctx(request).db.recent_pushes(limit, before)}

DEVICE_TOKEN = Field(min_length=32, max_length=200, pattern=r"^[0-9a-fA-F]+$")

VERDICTS = ("nothing", "warning", "siren", "clear")


class Feedback(BaseModel):
    token: str = DEVICE_TOKEN
    alert_id: int = Field(ge=1)
    expected: Literal[VERDICTS]


@router.post("/feedback", dependencies=[Depends(check_api_key)])
async def add_feedback(body: Feedback, request: Request) -> dict:
    """A "wrong" mark on a feed entry. It only queues the entry for review: nothing
    about detection changes until a reviewed fix is deployed."""
    token = body.token.lower()
    result = await _ctx(request).db.add_feedback(body.alert_id, token, body.expected)
    if result != "ok":
        raise HTTPException(status_code=404, detail=result)
    logger.info("feedback: alert %d should be %s, from %s…",
                body.alert_id, body.expected, token[:8])
    return {"ok": True}


@router.delete("/feedback/{alert_id}/{token}", dependencies=[Depends(check_api_key)])
async def withdraw_feedback(
    alert_id: Annotated[int, Path(ge=1)],
    token: Annotated[str, Path(min_length=32, max_length=200, pattern=r"^[0-9a-fA-F]+$")],
    request: Request,
) -> dict:
    result = await _ctx(request).db.withdraw_feedback(alert_id, token.lower())
    if result == "unknown":
        raise HTTPException(status_code=404, detail="no such mark")
    if result == "taken":
        raise HTTPException(status_code=409, detail="already under review")
    return {"ok": True}


class EdgeDecision(BaseModel):
    channel: str = Field(min_length=1, max_length=64)
    type: Literal["ballistic", "irbm", "all_clear"]
    severity: Literal["inbound", "warning", "clear"]
    text: str = Field(max_length=8192)
    push_text: str = Field(default="", max_length=8192)
    ts: datetime
    pushed: bool
    msg_id: int | None = Field(default=None, ge=1)


class EdgeReport(BaseModel):
    decisions: list[EdgeDecision] = Field(default_factory=list, max_length=500)
    dead_tokens: list[Annotated[str, DEVICE_TOKEN]] = Field(default_factory=list, max_length=500)


@router.get("/edge/devices", dependencies=[Depends(check_edge_key)])
async def edge_devices(request: Request) -> dict:
    ctx = _ctx(request)
    ctx.edge_seen_at = time.time()
    return {"devices": await ctx.db.tokens()}


@router.post("/edge/report", dependencies=[Depends(check_edge_key)])
async def edge_report(body: EdgeReport, request: Request) -> dict:
    ctx = _ctx(request)
    ctx.edge_seen_at = time.time()
    stored = 0
    for d in body.decisions:
        if await ctx.record_edge_decision(
            d.channel, d.type, d.severity, d.text, d.push_text, d.ts, d.pushed,
            msg_id=d.msg_id,
        ):
            stored += 1
    for token in body.dead_tokens:
        await ctx.db.delete_device(token.lower())
        logger.info("device %s… removed by edge: Unregistered", token[:8])
    return {"stored": stored, "removed": len(body.dead_tokens)}


SOURCE_STATE = Field(max_length=16, pattern=r"^[a-z_]+$")


class EdgeChannelHealth(BaseModel):
    tme: str = SOURCE_STATE
    mtproto: str = SOURCE_STATE


class EdgeHealth(BaseModel):
    mtproto: str = SOURCE_STATE
    channels: dict[Annotated[str, Field(max_length=64)], EdgeChannelHealth] = Field(
        default_factory=dict, max_length=20,
    )


@router.post("/edge/health", dependencies=[Depends(check_edge_key)])
async def edge_health(body: EdgeHealth, request: Request) -> dict:
    ctx = _ctx(request)
    now = time.time()
    ctx.edge_seen_at = now
    ctx.edge_health = body.model_dump()
    ctx.edge_health_at = now
    return {"ok": True}


EDGE_SILENT_SEC = 300
GOOD_STATES = {"ok", "starting", "waiting"}


def edge_state(ctx, now: float) -> tuple[str, int | None]:
    seen = ctx.edge_seen_at
    if seen is not None:
        ago = now - seen
        return ("ok" if ago <= EDGE_SILENT_SEC else "silent"), round(ago)
    if now - ctx.started_at <= EDGE_SILENT_SEC:
        return "waiting", None
    return "silent", None


def edge_sources(ctx, now: float) -> tuple[str, str, dict]:
    report = ctx.edge_health
    if report is None or now - ctx.edge_health_at > EDGE_SILENT_SEC:
        waiting = report is None and now - ctx.started_at <= EDGE_SILENT_SEC
        state = "waiting" if waiting else "unknown"
        return state, state, {}
    channels = report["channels"]
    tme_states = [c["tme"] for c in channels.values()]
    if all(state == "ok" for state in tme_states):
        tme = "ok"
    elif all(state in ("ok", "starting") for state in tme_states):
        tme = "starting"
    else:
        tme = "down"
    mtproto = report["mtproto"]
    if mtproto == "ok" and any(c["mtproto"] != "ok" for c in channels.values()):
        mtproto = "failing"
    return mtproto, tme, channels


@router.get("/health")
async def health(request: Request) -> dict:
    ctx = _ctx(request)
    ingest = ctx.ingest
    now = time.time()
    ingest_on = ctx.config.ingest_enabled
    connected = bool(ingest and ingest.connected)
    degraded = ingest_on and not connected
    channels = {}
    for channel in ctx.config.channels if ingest_on else []:
        state = ingest.channel_state(channel) if ingest else "starting"
        if state != "ok":
            degraded = True
        last = ingest.last_message_at.get(channel) if ingest else None
        channels[channel] = {
            "state": state,
            "last_message_sec": round(now - last) if last is not None else None,
        }
    mtproto = "off"
    if ctx.mtproto is not None:
        mtproto = "ok" if ctx.mtproto.connected else "down"
        if mtproto != "ok":
            degraded = True
    tme_ok = connected and all(c["state"] == "ok" for c in channels.values())
    tme = "ok" if ingest_on and tme_ok else "down"
    edge, edge_ago = edge_state(ctx, now)
    if not ingest_on:
        mtproto, tme, channels = edge_sources(ctx, now)
        if edge == "silent" or mtproto not in GOOD_STATES or tme not in GOOD_STATES:
            degraded = True
    return {
        "status": "degraded" if degraded else "ok",
        "mtproto": mtproto,
        "tme": tme,
        "edge": edge,
        "edge_last_seen_sec": edge_ago,
        "ingest": "on" if ingest_on else "off",
        "connected": connected,
        "channels": channels,
    }
