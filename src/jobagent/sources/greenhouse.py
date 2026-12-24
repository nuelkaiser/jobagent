from __future__ import annotations

import httpx

from ..models import CompanyEntry, Job
from .base import get_json, html_to_text, parse_iso

URL = "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"


def parse(payload: dict, entry: CompanyEntry) -> list[Job]:
    jobs: list[Job] = []
    for item in payload.get("jobs", []):
        if not item.get("id") or not item.get("title") or not item.get("absolute_url"):
            continue
        jobs.append(
            Job(
                source="greenhouse",
                board=entry.slug,
                external_id=str(item["id"]),
                company=item.get("company_name") or entry.name,
                title=item["title"].strip(),
                url=item["absolute_url"],
                location_raw=(item.get("location") or {}).get("name", "") or "",
                description_text=html_to_text(item.get("content")),
                posted_at=parse_iso(item.get("first_published") or item.get("updated_at")),
            )
        )
    return jobs


async def fetch(client: httpx.AsyncClient, entry: CompanyEntry) -> list[Job]:
    # No `content=true`: descriptions are most of the bytes (Anthropic's board is 11 MB with them) and a board is listed
    # every cycle. They are fetched one by one, only for new jobs that pass the free checks (see `hydrate`).
    payload = await get_json(client, URL.format(slug=entry.slug))
    return parse(payload, entry)


async def hydrate(client: httpx.AsyncClient, entry: CompanyEntry, job: Job) -> Job:
    data = await get_json(client, f"{URL.format(slug=entry.slug)}/{job.external_id}")
    return job.model_copy(update={"description_text": html_to_text(data.get("content"))})
