"""The Applied / Not-for-me buttons attached to Telegram messages."""
import asyncio
import json

import httpx

from jobagent import notify
from jobagent.filters import evaluate
from jobagent.notify import TelegramNotifier, build_keyboard, digest_chunks, format_digest
from jobagent.store import Store
from conftest import make_job


def pending_rows(profile, n):
    store = Store(":memory:")
    jobs = [make_job(title="Frontend Engineer", description="React TypeScript", external_id=str(i), company=f"Co{i}")
            for i in range(n)]
    store.upsert_jobs(jobs, lambda j: evaluate(j, profile))
    return store.pending(0)


def test_an_alert_gets_open_posting_then_applied_and_not_for_me():
    kb = build_keyboard("https://example.com/job", [("", 7)])
    assert kb == [
        [{"text": "Open posting", "url": "https://example.com/job"}],
        [{"text": "✅ Applied", "callback_data": "a:7"}, {"text": "🙅 Not for me", "callback_data": "s:7"}],
    ]


def test_a_digest_gets_one_numbered_row_per_job():
    kb = build_keyboard(None, [("1", 7), ("2", 9)])
    assert kb[0] == [{"text": "✅ Applied 1", "callback_data": "a:7:1"}, {"text": "🙅 Not for me 1", "callback_data": "s:7:1"}]
    assert kb[1][0]["callback_data"] == "a:9:2" and len(kb) == 2


def test_no_jobs_and_no_link_means_no_keyboard():
    assert build_keyboard(None, []) == []


def test_every_button_fits_telegrams_64_byte_limit_even_for_big_ids():
    kb = build_keyboard(None, [("25", 123_456_789)])
    assert all(len(b["callback_data"].encode()) <= 64 for row in kb for b in row)


def test_digest_entries_are_numbered_and_each_message_knows_its_jobs(profile):
    rows = pending_rows(profile, 3)
    [(text, jobs)] = digest_chunks(rows, "Daily digest")
    assert "1. " in text and "2. " in text and "3. " in text
    assert [tag for tag, _ in jobs] == ["1", "2", "3"] and [i for _, i in jobs] == [r["id"] for r in rows]


def test_numbering_carries_on_across_messages(profile, monkeypatch):
    rows = pending_rows(profile, 4)
    monkeypatch.setattr(notify, "TG_LIMIT", 330)           # small enough to force a split
    chunks = digest_chunks(rows, "Daily digest")
    assert len(chunks) > 1
    assert [tag for _, jobs in chunks for tag, _ in jobs] == ["1", "2", "3", "4"]
    assert format_digest(rows, "Daily digest") == [text for text, _ in chunks]    # the old text-only entry point agrees


def test_telegram_receives_the_buttons_as_an_inline_keyboard():
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"ok": True})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            await TelegramNotifier("123:TOKEN", "42", c).send_text("hi", button_url="https://example.com/job", jobs=[("", 7)])

    asyncio.run(go())
    rows = sent[0]["reply_markup"]["inline_keyboard"]
    assert rows[0][0]["url"] == "https://example.com/job" and rows[1][0]["callback_data"] == "a:7"


def test_a_plain_message_has_no_keyboard():
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"ok": True})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            await TelegramNotifier("123:TOKEN", "42", c).send_text("Sources failing")

    asyncio.run(go())
    assert "reply_markup" not in sent[0]
