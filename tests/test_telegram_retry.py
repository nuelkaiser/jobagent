import asyncio

import httpx
import pytest

from jobagent.notify import TelegramNotifier
from jobagent.sources import base

TOKEN = "123456:SECRET-TOKEN-VALUE"


@pytest.fixture(autouse=True)
def no_real_sleep(monkeypatch):
    async def instant(_):
        return None

    monkeypatch.setattr(base.asyncio, "sleep", instant)


def send(handler, text="hello"):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            await TelegramNotifier(TOKEN, "42", c).send_text(text, button_url="https://example.com/job")

    asyncio.run(go())


def test_a_flaky_link_is_retried_and_the_message_still_goes_out():
    calls = []

    def handler(req):
        calls.append(req)
        if len(calls) < 3:
            raise httpx.ConnectTimeout("timed out")          # what the user's connection did
        return httpx.Response(200, json={"ok": True})

    send(handler)
    assert len(calls) == 3
    body = calls[-1].content.decode()
    assert '"chat_id":"42"' in body.replace(" ", "") and "Open posting" in body


def test_gives_up_after_three_attempts_with_the_transport_error():
    calls = []

    def handler(req):
        calls.append(1)
        raise httpx.ConnectError("all connection attempts failed")

    with pytest.raises(httpx.ConnectError):
        send(handler)
    assert len(calls) == 3


def test_auth_failure_is_not_retried_and_never_reveals_the_token():
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(401, json={"ok": False, "description": "Unauthorized"})

    with pytest.raises(RuntimeError) as info:
        send(handler)
    assert len(calls) == 1                                   # a bad token will not get better by retrying
    shown = "".join(str(info.value) + repr(info.value) + repr(info.value.__cause__) + repr(info.value.__context__))
    assert "SECRET-TOKEN-VALUE" not in shown and "401" in shown
    assert info.value.__cause__ is None and info.value.__context__ is None   # the URL-bearing original is not attached


def test_telegram_returning_ok_false_is_an_error():
    with pytest.raises(RuntimeError, match="sendMessage failed"):
        send(lambda req: httpx.Response(200, json={"ok": False, "description": "chat not found"}))
