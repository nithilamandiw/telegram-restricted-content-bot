import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import EditMessageText

from telegram_downloader.transfer import Progress, log_transfer


async def test_slow_progress_does_not_block_chunks_or_queue_unbounded_edits(store):
    job = store.enqueue(101, 101, "https://t.me/channel/1", 5)
    started, cancelled = asyncio.Event(), asyncio.Event()
    shown = []

    async def show(job, *, stage, **kwargs):
        if stage == "downloading":
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        shown.append(stage)

    cards = SimpleNamespace(show=AsyncMock(side_effect=show))
    progress = Progress(cards, job, interval=0)
    try:
        await asyncio.wait_for(progress.update("downloading", 1, 100), timeout=1)
        await asyncio.wait_for(started.wait(), timeout=1)
        for count in range(2, 100):
            await asyncio.wait_for(progress.update("downloading", count, 100), timeout=1)
        assert cards.show.await_count == 1
        await asyncio.wait_for(progress.update("done", force=True), timeout=1)
        assert cancelled.is_set()
        assert shown == ["done"]
    finally:
        await progress.close()


async def test_progress_cleanup_cancels_inflight_edit(store):
    job = store.enqueue(101, 101, "https://t.me/channel/1", 5)
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def show(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    progress = Progress(SimpleNamespace(show=show), job, interval=0)
    await progress.update("uploading", 1, 100)
    await asyncio.wait_for(started.wait(), timeout=1)
    await progress.close()
    assert cancelled.is_set()
    await progress.close()


async def test_progress_flood_wait_defers_updates_without_sleeping_transfer(store, monkeypatch):
    job = store.enqueue(101, 101, "https://t.me/channel/1", 5)
    clock = [100.0]
    monkeypatch.setattr("telegram_downloader.transfer.time.monotonic", lambda: clock[0])
    cards = SimpleNamespace(
        show=AsyncMock(
            side_effect=[
                TelegramRetryAfter(
                    method=EditMessageText(text="status", chat_id=101, message_id=1),
                    message="Rate limited", retry_after=30,
                ),
                None,
            ]
        )
    )
    progress = Progress(cards, job, interval=5)
    try:
        await progress.update("downloading", 1, 100)
        await asyncio.sleep(0)
        clock[0] = 120.0
        await progress.update("downloading", 50, 100)
        assert cards.show.await_count == 1
        clock[0] = 136.0
        await progress.update("downloading", 90, 100)
        await asyncio.sleep(0)
        assert cards.show.await_count == 2
    finally:
        await progress.close()


async def test_progress_failure_is_best_effort_and_does_not_log_raw_error(store, caplog):
    job = store.enqueue(101, 101, "https://t.me/channel/1", 5)
    cards = SimpleNamespace(show=AsyncMock(side_effect=RuntimeError("secret-token-url")))
    progress = Progress(cards, job, interval=0)
    try:
        await progress.update("downloading", 1, 100)
        await asyncio.sleep(0)
        assert "RuntimeError" in caplog.text
        assert "secret-token-url" not in caplog.text
    finally:
        await progress.close()


def test_transfer_log_reports_effective_rate_without_source_metadata(monkeypatch, caplog):
    monkeypatch.setattr("telegram_downloader.transfer.time.monotonic", lambda: 12.0)
    with caplog.at_level("INFO"):
        log_transfer(42, "download", 4 * 1024 * 1024, 10.0)
    assert "Job 42 download completed: 4194304 bytes in 2.00 s (2.00 MiB/s)" in caplog.text
