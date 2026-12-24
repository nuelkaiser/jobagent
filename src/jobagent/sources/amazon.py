"""Amazon: the JSON feed behind amazon.jobs (robots.txt only disallows /internal).

Config (companies.yaml `params`): `countries` (ISO-3 codes, one request series each: repeating the `country`
parameter does not combine them, and the `country[]` spelling is silently ignored), `category` (default
"software-development"; without it the feed is ~10,000 jobs worldwide).

The listing already carries each description and its qualifications, so no per-job call is needed. Amazon's
`is_intern` / `university_job` flags were empty on every job when measured; early-career roles are recognised from
the title ("... Intern", "Early Career - 2027") by the normal rules, and the flags are honoured if they ever appear.
"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone

import httpx

from ..models import CompanyEntry, Job
from .base import get_json, html_to_text

URL = "https://www.amazon.jobs/en/search.json"
SITE = "https://www.amazon.jobs"
PAGE = 100
MAX_PAGES = 30          # per country; 3,000 jobs, far above what one country has
PAUSE = 1.0             # seconds between requests


def _place(raw: str | dict | None) -> str:
    """'Edinburgh, Scotland, United Kingdom' from one entry of the `locations` list (JSON text)."""
    try:
        loc = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return ""
    if not isinstance(loc, dict):
        return ""
    parts = (loc.get("normalizedCityName"), loc.get("normalizedStateName"), loc.get("normalizedCountryName"))
    return ", ".join(p for p in parts if p)


def _location(it: dict) -> str:
    places = list(dict.fromkeys(p for p in map(_place, it.get("locations") or []) if p))
    # "GBR" alone means nothing to the location rules, so the structured list wins; the code form is the fallback
    return "; ".join(places) or it.get("normalized_location") or it.get("location") or ""


def _posted(value: str | None) -> datetime | None:
    try:
        return datetime.strptime(re.sub(r"\s+", " ", value or "").strip(), "%B %d, %Y").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _description(it: dict) -> str:
    sections = [
        html_to_text(it.get("description")),
        # the "N years of experience" ask is written here, and the signals look for it
        "Basic qualifications:\n" + html_to_text(it.get("basic_qualifications")) if it.get("basic_qualifications") else "",
        "Preferred qualifications:\n" + html_to_text(it.get("preferred_qualifications")) if it.get("preferred_qualifications") else "",
    ]
    return "\n\n".join(s for s in sections if s)


def parse(items: list[dict], entry: CompanyEntry) -> list[Job]:
    jobs: dict[str, Job] = {}
    for it in items:
        job_id, title, path = str(it.get("id_icims") or ""), (it.get("title") or "").strip(), it.get("job_path") or ""
        if not job_id or not title or not path or job_id in jobs:
            continue
        extra = {"early_career": "1"} if it.get("is_intern") or it.get("university_job") else {}
        jobs[job_id] = Job(
            source="amazon",
            board=entry.slug,
            external_id=job_id,
            company=entry.name,
            title=title,
            url=SITE + path,
            location_raw=_location(it),
            description_text=_description(it),
            posted_at=_posted(it.get("posted_date")),
            extra=extra,
        )
    return list(jobs.values())


async def fetch(client: httpx.AsyncClient, entry: CompanyEntry) -> list[Job]:
    p = entry.params
    category = p.get("category", "software-development")
    items: list[dict] = []
    first = True
    for country in p.get("countries", ["GBR", "CAN", "SGP", "DEU", "NLD"]):
        for page_no in range(MAX_PAGES):
            if not first:
                await asyncio.sleep(PAUSE)
            first = False
            offset = page_no * PAGE
            data = await get_json(client, URL, params={
                "country": country, "category[]": category, "result_limit": PAGE, "offset": offset,
            })
            rows = data.get("jobs") or []
            items.extend(rows)
            if not rows or offset + PAGE >= int(data.get("hits") or 0):
                break
    return parse(items, entry)
