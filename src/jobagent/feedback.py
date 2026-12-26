"""Reading your taps on the Applied / Not for me buttons.

Each cycle asks Telegram for the button presses since the last one (getUpdates), records them as labels on the jobs, and
redraws the message so you can see the tap landed (with an Undo). Nothing here needs a public endpoint: the bot only
ever calls Telegram, never the other way round. The price is that a tap is recorded at the next cycle, within 30 minutes.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

from .notify import button_row, telegram_call
from .store import Store

log = logging.getLogger("jobagent")

OFFSET_KEY = "tg_update_offset"   # meta: the next Telegram update id to ask for (everything older is confirmed)
_ACTIONS: dict[str, str | None] = {"a": "applied", "s": "skipped", "u": None}   # u = undo
_STATE_TEXT = {"applied": "✅ Applied", "skipped": "🙅 Not for me"}


@dataclass
class Reaction:
    """What to tell Telegram after recording one tap."""
    query_id: str
    chat_id: int
    message_id: int
    toast: str                              # the short pop-up shown to you
    keyboard: list[list[dict]] | None       # the message's buttons after this tap (None = leave them alone)


def parse_callback(data: str) -> tuple[str, int, str] | None:
    """'a:12' or 's:12:3' -> (action, job id, digest number or ''). None for anything that is not one of our buttons."""
    parts = data.split(":")
    if len(parts) not in (2, 3) or parts[0] not in _ACTIONS or not parts[1].isdigit():
        return None
    return parts[0], int(parts[1]), parts[2] if len(parts) == 3 else ""


def _job_of(button: dict) -> int | None:
    parsed = parse_callback(button.get("callback_data", ""))
    return parsed[1] if parsed else None


def _redraw(keyboard: list[list[dict]], job_id: int, tag: str, label: str | None) -> list[list[dict]]:
    """The keyboard with this job's row replaced: by a single 'done — undo' button, or (undo) the two original buttons."""
    if label is None:
        row = button_row(job_id, tag)
    else:
        suffix, shown = (f":{tag}", f" {tag}") if tag else ("", "")
        row = [{"text": f"{_STATE_TEXT[label]}{shown} — undo", "callback_data": f"u:{job_id}{suffix}"}]
    return [row if any(_job_of(b) == job_id for b in line) else line for line in keyboard]


def handle_updates(store: Store, updates: list[dict], chat_id: str) -> tuple[list[Reaction], int | None]:
    """Record every tap from your chat and say what to answer. Returns (reactions, next offset to ask Telegram for).
    Taps from any other chat are ignored: anyone can message a bot, only you may change your labels."""
    reactions: list[Reaction] = []
    boards: dict[tuple[int, int], list[list[dict]]] = {}   # per message: the buttons as they will look after the taps so far
    next_offset: int | None = None
    for upd in updates:
        next_offset = max(next_offset or 0, upd["update_id"] + 1)
        query = upd.get("callback_query")
        if not query:
            continue
        message = query.get("message") or {}
        if str((message.get("chat") or {}).get("id")) != str(chat_id):
            continue
        parsed = parse_callback(query.get("data") or "")
        if not parsed:
            continue
        action, job_id, tag = parsed
        where = (int(message["chat"]["id"]), int(message["message_id"]))
        job = store.set_label(job_id, _ACTIONS[action])
        if job is None:
            reactions.append(Reaction(query["id"], *where, "That job is no longer in the database.", None))
            continue
        label = _ACTIONS[action]
        board = boards.get(where) or (message.get("reply_markup") or {}).get("inline_keyboard")
        if board is not None:
            board = boards[where] = _redraw(board, job_id, tag, label)
        verb = {"applied": "Marked applied", "skipped": "Marked not for me", None: "Undone"}[label]
        reactions.append(Reaction(query["id"], *where, f"{verb}: {job['company']} — {job['title']}"[:200], board))
    return reactions, next_offset


async def sync_feedback(store: Store, token: str, chat_id: str, client: httpx.AsyncClient) -> int:
    """Fetch new taps, record them, confirm them to Telegram, and redraw the messages. Returns how many were recorded.

    The labels and the offset are stored first, so a failed redraw can never lose a tap (the button just stays as it
    was). Recording is idempotent, so a tap processed twice after a crash changes nothing."""
    payload: dict = {"allowed_updates": ["callback_query"], "timeout": 0, "limit": 100}
    if offset := store.get_meta(OFFSET_KEY):
        payload["offset"] = int(offset)
    data = await telegram_call(client, token, "getUpdates", payload)
    reactions, next_offset = handle_updates(store, data.get("result", []), chat_id)
    if next_offset is not None:
        store.set_meta(OFFSET_KEY, str(next_offset))
    for r in reactions:
        # Separate attempts: the pop-up answer usually fails because Telegram expires a tap after a short while and we
        # only see it at the next cycle, and that must not stop the redraw. The tap is already saved either way.
        try:
            await telegram_call(client, token, "answerCallbackQuery", {"callback_query_id": r.query_id, "text": r.toast})
        except Exception as exc:  # noqa: BLE001
            log.info("tap answer not delivered (usually expired): %s", exc)
        if r.keyboard is None:
            continue
        try:
            await telegram_call(client, token, "editMessageReplyMarkup", {
                "chat_id": r.chat_id, "message_id": r.message_id, "reply_markup": {"inline_keyboard": r.keyboard}})
        except Exception as exc:  # noqa: BLE001
            log.warning("could not redraw the buttons after a tap: %s", exc)
    return len(reactions)
