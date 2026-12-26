"""Taps on the Applied / Not-for-me buttons: reading them from Telegram and recording them."""
import asyncio
import json

import httpx

from jobagent import feedback
from jobagent.filters import evaluate
from jobagent.notify import build_keyboard
from jobagent.store import Store
from conftest import make_job

CHAT = "42"
TOKEN = "123456:SECRET-TOKEN-VALUE"


def stored(store, profile, **kw):
    job = make_job(title="Frontend Engineer", description="React TypeScript", **kw)
    store.upsert_jobs([job], lambda j: evaluate(j, profile))
    return next(r for r in store.pending(0) if r["key"] == job.key)


def tap(update_id, data, *, chat=42, message_id=100, markup=None, query_id=None):
    """A Telegram update for a button press (what getUpdates returns for allowed_updates=callback_query)."""
    return {
        "update_id": update_id,
        "callback_query": {
            "id": query_id or f"q{update_id}", "data": data, "from": {"id": chat},
            "message": {"message_id": message_id, "chat": {"id": chat},
                        "reply_markup": {"inline_keyboard": markup or []}},
        },
    }


def label_of(store, key):
    return store.db.execute("SELECT label FROM jobs WHERE key = ?", (key,)).fetchone()["label"]


# ---- turning taps into labels (no network) ---------------------------------------------------------------------

def test_tapping_applied_records_it_and_swaps_the_buttons_for_an_undo(profile):
    store = Store(":memory:")
    row = stored(store, profile, company="Acme", external_id="1")
    markup = build_keyboard("https://example.com/job", [("", row["id"])])
    reactions, nxt = feedback.handle_updates(store, [tap(10, f"a:{row['id']}", markup=markup)], CHAT)
    assert label_of(store, row["key"]) == "applied" and nxt == 11
    [r] = reactions
    assert "Acme" in r.toast and "Frontend Engineer" in r.toast and (r.chat_id, r.message_id) == (42, 100)
    assert r.keyboard[0] == markup[0]                                       # the Open posting link stays
    assert r.keyboard[1] == [{"text": "✅ Applied — undo", "callback_data": f"u:{row['id']}"}]


def test_tapping_not_for_me_records_skipped(profile):
    store = Store(":memory:")
    row = stored(store, profile, external_id="1")
    markup = build_keyboard(None, [("3", row["id"])])
    [r], _ = feedback.handle_updates(store, [tap(10, f"s:{row['id']}:3", markup=markup)], CHAT)
    assert label_of(store, row["key"]) == "skipped"
    assert r.keyboard == [[{"text": "🙅 Not for me 3 — undo", "callback_data": f"u:{row['id']}:3"}]]


def test_undo_clears_the_label_and_brings_the_two_buttons_back(profile):
    store = Store(":memory:")
    row = stored(store, profile, external_id="1")
    store.set_label(row["id"], "applied")
    markup = [[{"text": "✅ Applied 3 — undo", "callback_data": f"u:{row['id']}:3"}]]
    [r], _ = feedback.handle_updates(store, [tap(10, f"u:{row['id']}:3", markup=markup)], CHAT)
    assert label_of(store, row["key"]) is None
    assert r.keyboard == build_keyboard(None, [("3", row["id"])])


def test_two_taps_on_one_digest_message_both_show_on_the_last_redraw(profile):
    store = Store(":memory:")
    a = stored(store, profile, external_id="1")
    b = stored(store, profile, external_id="2")
    markup = build_keyboard(None, [("1", a["id"]), ("2", b["id"])])
    reactions, _ = feedback.handle_updates(
        store, [tap(10, f"a:{a['id']}:1", markup=markup), tap(11, f"s:{b['id']}:2", markup=markup)], CHAT)
    last = reactions[-1].keyboard                      # Telegram keeps only the last edit, so it must contain both
    assert last[0][0]["callback_data"] == f"u:{a['id']}:1" and last[1][0]["callback_data"] == f"u:{b['id']}:2"


def test_taps_from_another_chat_are_ignored_but_still_consumed(profile):
    store = Store(":memory:")
    row = stored(store, profile, external_id="1")
    reactions, nxt = feedback.handle_updates(store, [tap(10, f"a:{row['id']}", chat=999)], CHAT)
    assert reactions == [] and label_of(store, row["key"]) is None and nxt == 11


def test_anything_that_is_not_one_of_our_buttons_is_ignored(profile):
    store = Store(":memory:")
    stored(store, profile, external_id="1")
    updates = [{"update_id": 5, "message": {"text": "hello"}}, tap(6, "x:1"), tap(7, "a:notanumber"), tap(8, "")]
    reactions, nxt = feedback.handle_updates(store, updates, CHAT)
    assert reactions == [] and nxt == 9


def test_a_job_that_no_longer_exists_gets_a_polite_answer_and_no_label():
    store = Store(":memory:")
    [r], _ = feedback.handle_updates(store, [tap(10, "a:4242")], CHAT)
    assert "no longer" in r.toast and r.keyboard is None


def test_nothing_to_read_leaves_the_offset_alone():
    assert feedback.handle_updates(Store(":memory:"), [], CHAT) == ([], None)


# ---- the Telegram calls ----------------------------------------------------------------------------------------

def sync(store, handler):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await feedback.sync_feedback(store, TOKEN, CHAT, c)
    return asyncio.run(go())


def telegram(updates, fail_on=()):
    calls = []

    def handler(req):
        method = req.url.path.rsplit("/", 1)[-1]
        calls.append((method, json.loads(req.content)))
        if method in fail_on:
            return httpx.Response(400, json={"ok": False, "description": "message is not modified"})
        return httpx.Response(200, json={"ok": True, "result": updates if method == "getUpdates" else True})

    return handler, calls


def test_a_cycle_reads_taps_records_them_and_redraws_the_message(profile):
    store = Store(":memory:")
    row = stored(store, profile, external_id="1")
    handler, calls = telegram([tap(10, f"a:{row['id']}", markup=build_keyboard("https://x", [("", row["id"])]))])
    assert sync(store, handler) == 1
    assert [m for m, _ in calls] == ["getUpdates", "answerCallbackQuery", "editMessageReplyMarkup"]
    assert calls[0][1]["allowed_updates"] == ["callback_query"] and "offset" not in calls[0][1]
    assert label_of(store, row["key"]) == "applied" and store.get_meta("tg_update_offset") == "11"
    assert calls[1][1]["callback_query_id"] == "q10" and calls[2][1]["message_id"] == 100


def test_the_next_cycle_asks_only_for_taps_it_has_not_seen():
    store = Store(":memory:")
    store.set_meta("tg_update_offset", "11")
    handler, calls = telegram([])
    assert sync(store, handler) == 0
    assert calls == [("getUpdates", {"allowed_updates": ["callback_query"], "timeout": 0, "limit": 100, "offset": 11})]


def test_failing_to_redraw_a_message_does_not_lose_the_label(profile):
    store = Store(":memory:")
    row = stored(store, profile, external_id="1")
    handler, _ = telegram([tap(10, f"a:{row['id']}", markup=build_keyboard(None, [("", row["id"])]))],
                          fail_on=("answerCallbackQuery", "editMessageReplyMarkup"))
    assert sync(store, handler) == 1
    assert label_of(store, row["key"]) == "applied" and store.get_meta("tg_update_offset") == "11"


def test_an_expired_tap_answer_does_not_stop_the_message_being_redrawn(profile):
    store = Store(":memory:")
    row = stored(store, profile, external_id="1")
    handler, calls = telegram([tap(10, f"a:{row['id']}", markup=build_keyboard(None, [("", row["id"])]))],
                              fail_on=("answerCallbackQuery",))     # Telegram refuses answers to old taps
    assert sync(store, handler) == 1
    assert [m for m, _ in calls] == ["getUpdates", "answerCallbackQuery", "editMessageReplyMarkup"]


def test_a_telegram_error_never_reveals_the_bot_token():
    handler = lambda req: httpx.Response(401, json={"ok": False, "description": "Unauthorized"})  # noqa: E731
    try:
        sync(Store(":memory:"), handler)
    except RuntimeError as exc:
        assert "getUpdates failed" in str(exc) and "SECRET-TOKEN-VALUE" not in repr(exc) + str(exc.__cause__)
    else:
        raise AssertionError("a rejected token must be reported")
