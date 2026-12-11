from __future__ import annotations

import httpx

from ..models import CompanyEntry, Job
from .base import get_json, html_to_text, parse_iso

URL = "https://api.ashbyhq.com/posting-api/job-board/{slug}"


def parse(payload: dict, entry: CompanyEntry) -> list[Job]:
    jobs: list[Job] = []
    for item in payload.get("jobs", []):
        if item.get("isListed") is False:
            continue
        if not item.get("id") or not item.get("title") or not item.get("jobUrl"):
            continue
        locations = [item.get("location") or ""]
        locations += [s.get("location", "") for s in item.get("secondaryLocations") or []]
        workplace = (item.get("workplaceType") or "").lower()
        if not workplace and item.get("isRemote"):
            workplace = "remote"
        jobs.append(
            Job(
                source="ashby",
                board=entry.slug,
                external_id=item["id"],
                company=entry.name,
                title=item["title"].strip(),
                url=item["jobUrl"],
                location_raw="; ".join(dict.fromkeys(loc for loc in locations if loc)),
                description_text=item.get("descriptionPlain") or html_to_text(item.get("descriptionHtml")),
                posted_at=parse_iso(item.get("publishedAt")),
                workplace_type=workplace,
            )
        )
    return jobs


async def fetch(client: httpx.AsyncClient, entry: CompanyEntry) -> list[Job]:
    payload = await get_json(client, URL.format(slug=entry.slug))
    return parse(payload, entry)
