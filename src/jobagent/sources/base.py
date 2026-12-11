"""Shared helpers for ATS fetchers."""
from __future__ import annotations

import asyncio
import html
import re
from datetime import datetime, timezone
from typing import Any

import httpx

_BLOCK_END = re.compile(r"(?i)<br\s*/?>|</p>|</li>|</h[1-6]>|</div>|</tr>")
_LI_START = re.compile(r"(?i)<li[^>]*>")
_TAG = re.compile(r"<[^>]+>")


def html_to_text(raw: str | None) -> str:
    """Greenhouse returns HTML that is itself entity-escaped, so unescape first."""
    if not raw:
        return ""
    text = html.unescape(raw)
    text = _BLOCK_END.sub("\n", text)
    text = _LI_START.sub("• ", text)
    text = _TAG.sub(" ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t\r\f\v\xa0]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def from_millis(value: Any) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


_RETRYABLE = (429, 500, 502, 503, 504)


async def request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    params: dict | None = None,
    json: Any = None,
    headers: dict | None = None,
    tries: int = 4,
) -> httpx.Response:
    """HTTP with a small retry on timeouts / 5xx / 429. 404 and other 4xx raise immediately.

    When the server says how long to wait (Retry-After), we wait that long (capped) instead of guessing: hammering a
    server that is rate-limiting us is both rude and ineffective."""
    last: Exception | None = None
    for attempt in range(tries):
        delay = 1.5 * (attempt + 1)
        try:
            resp = await client.request(method, url, params=params, json=json, headers=headers)
            if resp.status_code in _RETRYABLE:
                raise httpx.HTTPStatusError(f"HTTP {resp.status_code}", request=resp.request, response=resp)
            resp.raise_for_status()
            return resp
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last = exc
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in _RETRYABLE:
                raise
            last = exc
            delay = max(delay, retry_after_seconds(exc.response))
        if attempt < tries - 1:   # no pointless sleep after the final attempt
            await asyncio.sleep(delay)
    assert last is not None
    raise last


MAX_RETRY_AFTER = 30.0


def retry_after_seconds(resp: httpx.Response) -> float:
    """Seconds the server asked us to wait (numeric Retry-After only), capped; 0 if absent or unparseable."""
    try:
        return min(max(float(resp.headers.get("retry-after", "0")), 0.0), MAX_RETRY_AFTER)
    except ValueError:
        return 0.0


async def get_json(client: httpx.AsyncClient, url: str, *, params: dict | None = None, tries: int = 3) -> Any:
    return (await request(client, "GET", url, params=params, tries=tries)).json()


async def post_json(client: httpx.AsyncClient, url: str, body: Any, *, tries: int = 3) -> Any:
    return (await request(client, "POST", url, json=body, tries=tries)).json()


def ld_json_job_posting(page_html: str) -> dict | None:
    """The schema.org JobPosting object many career sites embed as JSON-LD."""
    import json as _json

    for block in re.findall(r'<script type="application/ld\+json">(.*?)</script>', page_html, flags=re.S):
        try:
            data = _json.loads(block)
        except ValueError:
            continue
        for obj in data if isinstance(data, list) else [data]:
            if isinstance(obj, dict) and obj.get("@type") == "JobPosting":
                return obj
    return None
