"""Delivery: Telegram when configured, console otherwise. Both raise on failure so the caller
never marks a job as notified when the message did not actually go out."""
from __future__ import annotations

import html
import json
import sqlite3
from typing import Protocol

import httpx

from .sources.base import request

TG_LIMIT = 3800  # Telegram caps messages at 4096 characters; leave headroom for markup

_BUCKET_LABEL = {
    "REMOTE_GLOBAL": "Remote (worldwide)",
    "REMOTE_REGION_OK": "Remote (region fits)",
    "REMOTE_COUNTRY_RESTRICTED": "Remote (one country only)",
    "REMOTE_UNSPECIFIED": "Remote (region unclear)",
    "RELOCATE_CANDIDATE": "Relocation",
    "UNCLEAR": "Location unclear",
}


JobTag = tuple[str, int]   # (number shown next to the job in a digest, or "" for a single alert; the job's row id)


class Notifier(Protocol):
    async def send_text(self, text: str, *, button_url: str | None = None, jobs: list[JobTag] | None = None) -> None: ...


def button_row(job_id: int, tag: str) -> list[dict]:
    """Applied / Not for me for one job. The callback data is what Telegram sends back when it is tapped:
    action, row id, and (in a digest) the entry number so the row can be redrawn later. Well under 64 bytes."""
    suffix, shown = (f":{tag}", f" {tag}") if tag else ("", "")
    return [
        {"text": f"✅ Applied{shown}", "callback_data": f"a:{job_id}{suffix}"},
        {"text": f"🙅 Not for me{shown}", "callback_data": f"s:{job_id}{suffix}"},
    ]


def build_keyboard(button_url: str | None, jobs: list[JobTag]) -> list[list[dict]]:
    rows: list[list[dict]] = []
    if button_url:
        rows.append([{"text": "Open posting", "url": button_url}])
    rows.extend(button_row(job_id, tag) for tag, job_id in jobs)
    return rows


_ELIGIBILITY_LABEL = {
    "REMOTE_OPEN": "🌍 remote, open to you",
    "SPONSORED_RELOCATION": "✈️ relocation, sponsorship offered",
    "RELOCATION_UNSPECIFIED": "✈️ relocation, sponsorship not mentioned",
    "UNCLEAR": "❓ eligibility unclear",
}


def _judgement(row: sqlite3.Row) -> dict | None:
    """The stored judge verdict, or None if the job was not judged (or the judge failed for it)."""
    raw = row["judge_json"] if "judge_json" in row.keys() else None
    if not raw:
        return None
    data = json.loads(raw)
    return data if "result" in data else None


def _flags(row: sqlite3.Row) -> str:
    sig = json.loads(row["signals_json"])
    flags = []
    if sig.get("sponsorship"):
        flags.append("✅ sponsorship mentioned")
    if sig.get("requires_work_auth"):
        flags.append("⚠️ work authorization required")
    if sig.get("early_career"):
        flags.append("🎓 early career")
    if (sig.get("min_years") or 0) >= 5:
        flags.append(f"📅 asks {sig['min_years']}+ yrs")
    return " · ".join(flags)


def format_alert(row: sqlite3.Row) -> str:
    e = html.escape
    lines = [
        f"<b>{e(row['title'])}</b>",
        f"{e(row['company'])} — {e(row['location_raw'] or 'location not listed')}",
        f"{_BUCKET_LABEL.get(row['bucket'], row['bucket'])} · score {row['score']}",
    ]
    flags = _flags(row)
    if flags:
        lines.append(flags)
    j = _judgement(row)
    if j:
        res = j["result"]
        lines.append(e(res["summary"]))
        lines.append(_ELIGIBILITY_LABEL.get(j["effective_eligibility"], j["effective_eligibility"]))
        if j["evidence_verified"] and res["eligibility_evidence"]:
            lines.append(f"“{e(res['eligibility_evidence'][:160])}”")
        if res["red_flags"]:
            lines.append("⚠️ " + e("; ".join(res["red_flags"][:3])))
    return "\n".join(lines)


def digest_chunks(rows: list[sqlite3.Row], heading: str) -> list[tuple[str, list[JobTag]]]:
    """One or more messages (split to stay under Telegram's limit), each with the numbered jobs it contains.
    Entries are numbered across the whole digest, so the buttons under a message match the numbers in its text."""
    e = html.escape
    chunks: list[tuple[str, list[JobTag]]] = []
    current, tags = f"<b>{e(heading)}</b> ({len(rows)})\n", []
    for n, row in enumerate(rows, start=1):
        flags = _flags(row)
        j = _judgement(row)
        entry = (
            f"\n{n}. <a href=\"{e(row['url'], quote=True)}\">{e(row['title'])}</a>\n"
            f"{e(row['company'])} — {e(row['location_raw'] or 'n/a')} · {row['score']}"
            + (f"\n{flags}" if flags else "")
            + (f"\n{_ELIGIBILITY_LABEL.get(j['effective_eligibility'], '')}" if j else "")
            + "\n"
        )
        if len(current) + len(entry) > TG_LIMIT:
            chunks.append((current, tags))
            current, tags = "", []
        current += entry
        if "id" in row.keys():
            tags.append((str(n), row["id"]))
    if current.strip():
        chunks.append((current, tags))
    return chunks


def format_digest(rows: list[sqlite3.Row], heading: str) -> list[str]:
    """The digest messages without their buttons."""
    return [text for text, _ in digest_chunks(rows, heading)]


class ConsoleNotifier:
    async def send_text(self, text: str, *, button_url: str | None = None, jobs: list[JobTag] | None = None) -> None:
        plain = html.unescape(text).replace("<b>", "").replace("</b>", "")
        print("-" * 60)
        print(plain)
        if button_url:
            print(f"→ {button_url}")


async def telegram_call(client: httpx.AsyncClient, token: str, method: str, payload: dict) -> dict:
    """Call one Telegram Bot API method and return its JSON. Raises on any failure, with an error that never contains
    the bot token (it is part of the request URL, and httpx's own messages quote the URL)."""
    url = f"https://api.telegram.org/bot{token}/{method}"
    failure: RuntimeError | None = None
    try:
        # Retries timeouts/connection errors/429/5xx: a flaky link to Telegram should not delay an alert by a whole cycle.
        resp = await request(client, "POST", url, json=payload, tries=3)
    except httpx.HTTPStatusError as exc:
        # Build the replacement error here but raise it AFTER this block: raising inside would keep the original
        # (and its URL) attached as __context__.
        failure = RuntimeError(f"Telegram {method} failed: HTTP {exc.response.status_code} {exc.response.text[:200]}")
    if failure is not None:
        raise failure
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {method} failed: {resp.text[:200]}")
    return data


class TelegramNotifier:
    def __init__(self, token: str, chat_id: str, client: httpx.AsyncClient):
        self._token = token
        self._chat_id = chat_id
        self._client = client

    async def send_text(self, text: str, *, button_url: str | None = None, jobs: list[JobTag] | None = None) -> None:
        payload: dict = {
            "chat_id": self._chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if keyboard := build_keyboard(button_url, jobs or []):
            payload["reply_markup"] = {"inline_keyboard": keyboard}
        await telegram_call(self._client, self._token, "sendMessage", payload)


async def telegram_chat_id(token: str, client: httpx.AsyncClient) -> list[tuple[str, str]]:
    """Chats that have messaged the bot: [(chat_id, label)]. Used once during setup."""
    resp = await client.get(f"https://api.telegram.org/bot{token}/getUpdates")
    if resp.status_code != 200:
        raise RuntimeError(f"Telegram getUpdates failed: HTTP {resp.status_code} {resp.text[:200]}")
    seen: dict[str, str] = {}
    for upd in resp.json().get("result", []):
        msg = upd.get("message") or upd.get("channel_post") or {}
        chat = msg.get("chat") or {}
        if "id" in chat:
            seen[str(chat["id"])] = chat.get("username") or chat.get("first_name") or chat.get("title") or "?"
    return list(seen.items())
