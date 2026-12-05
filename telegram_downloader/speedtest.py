"""Bounded HTTP network measurements using Cloudflare's public test endpoints."""

from __future__ import annotations

import asyncio
import math
import os
import statistics
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import aiohttp

DOWNLOAD_URL = "https://speed.cloudflare.com/__down"
UPLOAD_URL = "https://speed.cloudflare.com/__up"
# Keep the public endpoint's download sample at its accepted 10 MB size.
DOWNLOAD_BYTES = 10_000_000
UPLOAD_BYTES = 4_000_000
COOLDOWN_SECONDS = 300


class SpeedTestUnavailable(Exception):
    """A safe, user-facing diagnostic failure; never contains HTTP response data."""


@dataclass(frozen=True)
class SpeedResult:
    latency_ms: float
    download_mbps: float
    upload_mbps: float

    def text(self) -> str:
        return (
            "🌐 <b>Server network speed</b>\n\n"
            f"⬇️ Download: <b>{self.download_mbps:.2f} Mbps</b> "
            f"({self.download_mbps / 8:.2f} MB/s)\n"
            f"⬆️ Upload: <b>{self.upload_mbps:.2f} Mbps</b> "
            f"({self.upload_mbps / 8:.2f} MB/s)\n"
            f"⏱ HTTP latency: <b>{self.latency_ms:.0f} ms</b>\n\n"
            "Server ↔ Cloudflare · 10 MB down / 4 MB up\n"
            "A short HTTP sample; Telegram file speeds may differ."
        )


def require_ok(response) -> None:
    # Do not follow redirects or interpret a block/login page as a speed result.
    if response.status != 200:
        raise SpeedTestUnavailable(
            "The speed-test server is unavailable or rate limiting requests. Try again later."
        )


async def measure_speed() -> SpeedResult:
    # The server may send no response until the entire upload arrives. A short
    # read timeout would misclassify a slower uplink as a failed connection.
    timeout = aiohttp.ClientTimeout(total=30, connect=5, sock_read=30)
    async with aiohttp.ClientSession(
        timeout=timeout,
        auto_decompress=False,
        headers={"Accept-Encoding": "identity", "Cache-Control": "no-cache"},
    ) as session:
        latency = []
        # Discard the first sample to warm DNS/TLS and the persistent connection.
        for index in range(4):
            started = time.perf_counter()
            async with session.get(
                DOWNLOAD_URL, params={"bytes": "0"}, allow_redirects=False
            ) as response:
                require_ok(response)
                if await response.content.read(1):
                    raise SpeedTestUnavailable(
                        "The speed-test server returned an invalid response."
                    )
            if index:
                latency.append((time.perf_counter() - started) * 1000)

        received = 0
        started = time.perf_counter()
        async with session.get(
            DOWNLOAD_URL, params={"bytes": str(DOWNLOAD_BYTES)}, allow_redirects=False
        ) as response:
            require_ok(response)
            async for chunk in response.content.iter_chunked(64 * 1024):
                received += len(chunk)
                if received > DOWNLOAD_BYTES:
                    raise SpeedTestUnavailable("The speed-test download exceeded its sample limit.")
        if received != DOWNLOAD_BYTES:
            raise SpeedTestUnavailable("The speed-test download was incomplete. Try again later.")
        download_mbps = received * 8 / max(time.perf_counter() - started, 0.000001) / 1_000_000

        # Only synthetic data leaves the host; no files, credentials or Telegram media.
        payload = os.urandom(UPLOAD_BYTES)
        started = time.perf_counter()
        async with session.post(
            UPLOAD_URL,
            params={"bytes": str(UPLOAD_BYTES)},
            data=payload,
            allow_redirects=False,
            headers={"Content-Type": "application/octet-stream"},
        ) as response:
            require_ok(response)
            # Wait for the server's completion response, not just a local socket write.
            reply_size = 0
            async for chunk in response.content.iter_chunked(1024):
                reply_size += len(chunk)
                if reply_size > 1024:
                    raise SpeedTestUnavailable(
                        "The speed-test server returned an invalid response."
                    )
        upload_mbps = UPLOAD_BYTES * 8 / max(time.perf_counter() - started, 0.000001) / 1_000_000
        return SpeedResult(statistics.median(latency), download_mbps, upload_mbps)


class NetworkSpeedTest:
    def __init__(self, network_lock: asyncio.Lock):
        self.network_lock = network_lock
        self.next_allowed = 0.0
        self.task: asyncio.Task | None = None

    async def run(self, on_start: Callable[[], Awaitable[None]]) -> SpeedResult:
        if self.network_lock.locked():
            raise SpeedTestUnavailable(
                "A file transfer or speed test is running. Try /speedtest when the bot is idle."
            )
        remaining = math.ceil(self.next_allowed - time.monotonic())
        if remaining > 0:
            raise SpeedTestUnavailable(
                f"Please wait {remaining} seconds before another speed test."
            )
        # Check and immediate acquisition run without yielding to another handler.
        async with self.network_lock:
            self.task = asyncio.current_task()
            try:
                async with asyncio.timeout(45):
                    await on_start()
                    return await measure_speed()
            except (aiohttp.ClientError, TimeoutError, OSError):
                raise SpeedTestUnavailable(
                    "The network test could not finish within its limits. "
                    "Check the server's internet connection and try again later."
                ) from None
            finally:
                self.next_allowed = time.monotonic() + COOLDOWN_SECONDS
                self.task = None

    async def stop(self) -> None:
        task = self.task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
