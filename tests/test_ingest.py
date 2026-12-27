import asyncio
import time
from datetime import UTC, datetime, timedelta

import pytest

from app.config import Config
from app.ingest import Ingest

CHANNEL, OTHER = "rocketskyiv", "war_monitor"


def make_config(**overrides) -> Config:
    values = dict(
        channels=[CHANNEL],
        database_url="postgresql://unused",
        apns_key_p8_b64="", apns_key_id="", apns_team_id="",
        apns_topic="t", apns_sandbox=True, api_key=None,
        critical_alerts=False, push_cooldown_sec=120, push_escalation=True, push_warnings=False,
        push_types=frozenset({"ballistic", "irbm"}),
        poll_sec=0.02, max_age_sec=300.0, health_window_sec=0.2,
        context_ttl_min=20,
    )
    values.update(overrides)
    return Config(**values)


def page(rows: list[tuple[int, str]], fresh: bool = True) -> str:
    when = datetime.now(UTC) if fresh else datetime.now(UTC) - timedelta(hours=1)
    return "".join(
        f'<div class="tgme_widget_message" data-post="rocketskyiv/{msg_id}">'
        f'<div class="tgme_widget_message_text js-message_text">{text}</div>'
        f'<time datetime="{when.isoformat()}"></time></div>'
        for msg_id, text in rows
    )


class FakeResponse:
    def __init__(self, body: str, status: int = 200, url: str = "") -> None:
        self.text = body
        self.status = status
        self.url = url

    def raise_for_status(self) -> None:
        if self.status != 200:
            raise RuntimeError(f"HTTP {self.status}")


class FakeHTTP:
    body = ""
    status = 200
    hits = 0
    urls: list[str] = []
    broken: dict[str, dict] = {}

    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self) -> "FakeHTTP":
        return self

    async def __aexit__(self, *exc) -> None:
        pass

    async def get(self, url: str) -> FakeResponse:
        FakeHTTP.hits += 1
        FakeHTTP.urls.append(url)
        answer = {"body": FakeHTTP.body, "status": FakeHTTP.status, "url": url}
        return FakeResponse(**{**answer, **FakeHTTP.broken.get(url.split("/")[-1], {})})


async def until(predicate, what: str = "the condition") -> None:
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError(f"{what} never came true")


class Harness:
    def __init__(self, config: Config) -> None:
        self.received: list[tuple[str, str, datetime]] = []
        self.ingest = Ingest(config, self._on_message)
        self._task: asyncio.Task | None = None

    async def _on_message(self, source: str, text: str, ts: datetime) -> None:
        self.received.append((source, text, ts))

    async def __aenter__(self) -> "Harness":
        self._task = asyncio.create_task(self.ingest.run())
        await until(lambda: CHANNEL in self.ingest._seen)
        return self

    async def __aexit__(self, *exc) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)


@pytest.fixture
def http(monkeypatch):
    FakeHTTP.body = page([(98, "старе 98"), (99, "старе 99"), (100, "старе 100")])
    FakeHTTP.status = 200
    FakeHTTP.hits = 0
    FakeHTTP.urls = []
    FakeHTTP.broken = {}
    monkeypatch.setattr("app.ingest.httpx.AsyncClient", FakeHTTP)
    return FakeHTTP


async def test_cold_start_does_not_replay_what_is_already_on_the_page(http):
    async with Harness(make_config()) as h:
        hits = http.hits
        await until(lambda: http.hits >= hits + 3)
        assert h.received == []


async def test_a_message_is_delivered_only_once(http):
    async with Harness(make_config()) as h:
        http.body = page([(101, "Балістика на Київ")])
        await until(lambda: len(h.received) == 1)
        hits = http.hits
        await until(lambda: http.hits >= hits + 3)
        assert len(h.received) == 1


async def test_messages_are_delivered_in_order(http):
    async with Harness(make_config()) as h:
        http.body = page([(102, "друге"), (101, "перше")])
        await until(lambda: len(h.received) == 2)
        assert [m[1] for m in h.received] == ["перше", "друге"]


async def test_a_stale_message_is_skipped(http):
    async with Harness(make_config()) as h:
        http.body = page([(101, "Балістика")], fresh=False)
        hits = http.hits
        await until(lambda: http.hits >= hits + 3)
        assert h.received == []


async def test_a_message_the_pipeline_choked_on_is_retried(http):
    async with Harness(make_config()) as h:
        failures = []
        original = h.ingest._on_message

        async def flaky(source, text, ts):
            if not failures:
                failures.append(text)
                raise ConnectionError("database is down")
            await original(source, text, ts)

        h.ingest._on_message = flaky
        http.body = page([(101, "Балістика на Київ")])
        await until(lambda: len(h.received) == 1)


async def test_a_broken_channel_shows_in_its_state_and_in_health_until_it_recovers(http, monkeypatch):
    monkeypatch.setattr("app.ingest.OUTAGE_WARN_SEC", 0.05)
    monkeypatch.setattr("app.ingest.BLIND_WARN_SEC", 0.05)
    for state, answer in (
        ("unreachable", {"status": 503}),
        ("blind", {"body": "<html><body>markup changed</body></html>"}),
        ("no_preview", {"url": "https://t.me/war_monitor"}),
    ):
        async with Harness(make_config(channels=[CHANNEL, OTHER])) as h:
            def healthy():
                return h.ingest.connected and all(
                    h.ingest.channel_state(channel) == "ok" for channel in (CHANNEL, OTHER))

            await until(lambda: OTHER in h.ingest._seen, f"{state}: the first page")
            assert healthy(), state
            http.broken = {OTHER: answer}
            await until(lambda: h.ingest.channel_state(OTHER) == state, state)
            assert h.ingest.channel_state(CHANNEL) == "ok", state
            assert h.ingest.connected, state
            http.broken = {CHANNEL: answer, OTHER: answer}
            await until(lambda: not h.ingest.connected, f"{state}: red health")
            http.broken = {}
            await until(healthy, f"{state}: recovery")


async def test_polling_keeps_to_its_interval(http):
    async with Harness(make_config(poll_sec=0.3)) as h:
        http.hits = 0
        await asyncio.sleep(1.2)
        assert 3 <= http.hits <= 6


async def test_failing_polls_fall_back_to_the_mirror_host(http):
    async with Harness(make_config()) as h:
        http.urls.clear()
        http.status = 503
        await until(lambda: any("telegram.me" in u for u in http.urls))
        http.status = 200
        hits = http.hits
        await until(lambda: http.hits >= hits + 2)
        assert any("//t.me/" in u for u in http.urls)
