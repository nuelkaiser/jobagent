import asyncio

import httpx
import pytest

from jobagent.sources import base
from jobagent.sources.base import MAX_RETRY_AFTER, request, retry_after_seconds


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture
def sleeps(monkeypatch):
    recorded: list[float] = []

    async def fake_sleep(seconds):
        recorded.append(seconds)

    monkeypatch.setattr(base.asyncio, "sleep", fake_sleep)
    return recorded


def test_waits_as_long_as_the_server_asks_then_succeeds(sleeps):
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(429, headers={"retry-after": "7"}) if len(calls) == 1 else httpx.Response(200, json={"ok": 1})

    async def go():
        async with _client(handler) as c:
            return (await request(c, "GET", "https://x.test/a")).json()

    assert asyncio.run(go()) == {"ok": 1}
    assert sleeps == [7.0]                                     # Retry-After beat the default 1.5 s guess


def test_retry_after_is_capped_and_garbage_is_ignored():
    assert retry_after_seconds(httpx.Response(429, headers={"retry-after": "9999"})) == MAX_RETRY_AFTER
    assert retry_after_seconds(httpx.Response(429, headers={"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"})) == 0.0
    assert retry_after_seconds(httpx.Response(429)) == 0.0
    assert retry_after_seconds(httpx.Response(429, headers={"retry-after": "-5"})) == 0.0


def test_gives_up_after_the_last_attempt_without_a_pointless_sleep(sleeps):
    async def go():
        async with _client(lambda req: httpx.Response(503)) as c:
            await request(c, "GET", "https://x.test/a", tries=3)

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(go())
    assert len(sleeps) == 2                                    # between attempts only, not after the last one


def test_client_errors_other_than_429_fail_immediately(sleeps):
    async def go():
        async with _client(lambda req: httpx.Response(404)) as c:
            await request(c, "GET", "https://x.test/a")

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(go())
    assert sleeps == []
