import asyncio
from unittest.mock import AsyncMock

import aiohttp
import pytest
from aiogram import Bot, Dispatcher
from test_access import RecordingSession, message

from telegram_downloader import speedtest
from telegram_downloader.handlers import make_router
from telegram_downloader.speedtest import NetworkSpeedTest, SpeedResult, SpeedTestUnavailable
from telegram_downloader.transfer import TransferService


class FakeContent:
    def __init__(self, chunks):
        self.chunks = chunks

    async def read(self, size):
        return b"".join(self.chunks)[:size]

    async def iter_chunked(self, size):
        for chunk in self.chunks:
            yield chunk


class Response:
    def __init__(self, chunks=(), status=200):
        self.status = status
        self.content = FakeContent(chunks)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


class Session:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def get(self, url, **kwargs):
        self.requests.append(("GET", url, kwargs))
        return next(self.responses)

    def post(self, url, **kwargs):
        self.requests.append(("POST", url, kwargs))
        return next(self.responses)


def fake_http(monkeypatch, *, download=None, upload=None):
    monkeypatch.setattr(speedtest, "DOWNLOAD_BYTES", 16)
    monkeypatch.setattr(speedtest, "UPLOAD_BYTES", 4)
    session = Session(
        [Response() for _ in range(4)]
        + [download or Response([b"x" * 8, b"y" * 8]), upload or Response()]
    )
    monkeypatch.setattr(speedtest.aiohttp, "ClientSession", lambda **kwargs: session)
    return session


async def test_fixed_endpoints_bounded_samples_and_units(monkeypatch):
    session = fake_http(monkeypatch)
    ticks = iter(range(12))
    monkeypatch.setattr(speedtest.time, "perf_counter", lambda: next(ticks))
    result = await speedtest.measure_speed()
    assert result.latency_ms == 1000
    assert result.download_mbps == 16 * 8 / 1_000_000
    assert result.upload_mbps == 4 * 8 / 1_000_000
    assert len(session.requests) == 6
    assert all(call[2]["allow_redirects"] is False for call in session.requests)
    assert {call[1] for call in session.requests} == {
        "https://speed.cloudflare.com/__down",
        "https://speed.cloudflare.com/__up",
    }
    assert session.requests[-2][2]["params"] == {"bytes": "16"}
    assert len(session.requests[-1][2]["data"]) == 4
    assert session.requests[-1][2]["params"] == {"bytes": "4"}
    text = SpeedResult(12, 80, 40).text()
    assert "80.00 Mbps" in text and "10.00 MB/s" in text
    assert "HTTP latency" in text and "Telegram file speeds may differ" in text


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (Response([b"x" * 15]), "incomplete"),
        (Response([b"x" * 17]), "exceeded"),
        (Response(status=302), "unavailable"),
        (Response(status=403), "unavailable"),
        (Response(status=429), "unavailable"),
    ],
)
async def test_download_rejects_incomplete_oversized_and_error_responses(
    monkeypatch, response, error
):
    session = fake_http(monkeypatch, download=response)
    with pytest.raises(SpeedTestUnavailable, match=error):
        await speedtest.measure_speed()
    assert all(call[0] != "POST" for call in session.requests)


async def test_upload_rejects_oversized_response(monkeypatch):
    fake_http(monkeypatch, upload=Response([b"x" * 1024, b"y"]))
    with pytest.raises(SpeedTestUnavailable, match="invalid response"):
        await speedtest.measure_speed()


async def test_busy_test_and_cooldown_do_not_start_network_requests(monkeypatch):
    lock = asyncio.Lock()
    runner = NetworkSpeedTest(lock)
    measure = AsyncMock(return_value=SpeedResult(12, 80, 40))
    monkeypatch.setattr(speedtest, "measure_speed", measure)
    started, release = asyncio.Event(), asyncio.Event()

    async def on_start():
        started.set()
        await release.wait()

    task = asyncio.create_task(runner.run(on_start))
    await asyncio.wait_for(started.wait(), timeout=1)
    try:
        with pytest.raises(SpeedTestUnavailable, match="running"):
            await runner.run(AsyncMock())
        measure.assert_not_awaited()
        release.set()
        assert await task == SpeedResult(12, 80, 40)
        with pytest.raises(SpeedTestUnavailable, match="wait"):
            await runner.run(AsyncMock())
        measure.assert_awaited_once()
        assert not lock.locked()
    finally:
        await runner.stop()


@pytest.mark.parametrize("error", [TimeoutError(), aiohttp.ClientError("secret response")])
async def test_network_errors_release_lock_and_start_cooldown(monkeypatch, error):
    lock = asyncio.Lock()
    runner = NetworkSpeedTest(lock)
    monkeypatch.setattr(speedtest, "measure_speed", AsyncMock(side_effect=error))
    with pytest.raises(SpeedTestUnavailable, match="could not finish") as caught:
        await runner.run(AsyncMock())
    assert "secret" not in str(caught.value)
    assert not lock.locked()
    assert runner.task is None
    with pytest.raises(SpeedTestUnavailable, match="wait"):
        await runner.run(AsyncMock())


async def test_shutdown_cancels_measurement_and_releases_lock(monkeypatch):
    lock = asyncio.Lock()
    runner = NetworkSpeedTest(lock)
    started, cleaned = asyncio.Event(), asyncio.Event()

    async def measure():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    monkeypatch.setattr(speedtest, "measure_speed", measure)
    task = asyncio.create_task(runner.run(AsyncMock()))
    await asyncio.wait_for(started.wait(), timeout=1)
    await runner.stop()
    assert task.cancelled() and cleaned.is_set()
    assert not lock.locked()


async def test_file_worker_waits_for_speedtest(settings, store, client, bot):
    service = TransferService(settings, store, client, bot)
    service.enqueue(101, 101, "https://t.me/channel/1")
    entered = asyncio.Event()

    async def execute(job):
        entered.set()

    service.execute = AsyncMock(side_effect=execute)
    await service.network_lock.acquire()
    worker = asyncio.create_task(service.run())
    try:
        await asyncio.sleep(0)
        service.execute.assert_not_awaited()
        service.network_lock.release()
        await asyncio.wait_for(entered.wait(), timeout=1)
        await service.stop()
        await asyncio.wait_for(worker, timeout=1)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.parametrize("command", ["/speedtest", "/speed"])
async def test_command_returns_results_and_never_enqueues_media(
    settings, store, client, monkeypatch, command
):
    session = RecordingSession()
    bot = Bot(settings.bot_token, session=session)
    service = TransferService(settings, store, client, bot)
    measure = AsyncMock(return_value=SpeedResult(12, 80, 40))
    monkeypatch.setattr(speedtest, "measure_speed", measure)
    dispatcher = Dispatcher()
    dispatcher.include_router(make_router(settings, store, service))
    try:
        await dispatcher.feed_update(bot, message_update(command))
        assert "Testing server network" in session.requests[0].text
        assert "80.00 Mbps" in session.requests[-1].text
        assert store.list_for_user(101) == []
        measure.assert_awaited_once()
    finally:
        await bot.session.close()


def message_update(text, *, user=101, chat_type="private"):
    from aiogram.types import Update

    return Update(update_id=1, message=message(user, text, chat_type))


@pytest.mark.parametrize(
    ("text", "user", "chat_type"),
    [
        ("/speedtest https://example.com", 101, "private"),
        ("/speedtest", 999, "private"),
        ("/speedtest", 101, "group"),
    ],
)
async def test_invalid_or_unauthorized_commands_never_run_test(
    settings, store, client, monkeypatch, text, user, chat_type
):
    session = RecordingSession()
    bot = Bot(settings.bot_token, session=session)
    service = TransferService(settings, store, client, bot)
    measure = AsyncMock()
    monkeypatch.setattr(speedtest, "measure_speed", measure)
    dispatcher = Dispatcher()
    dispatcher.include_router(make_router(settings, store, service))
    try:
        await dispatcher.feed_update(bot, message_update(text, user=user, chat_type=chat_type))
        measure.assert_not_awaited()
    finally:
        await bot.session.close()
