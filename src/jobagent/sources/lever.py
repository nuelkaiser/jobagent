from __future__ import annotations

import httpx

from ..models import CompanyEntry, Job
from .base import from_millis, get_json, html_to_text

URL = "https://api.lever.co/v0/postings/{slug}"


def _description(item: dict) -> str:
    parts = [item.get("descriptionPlain") or html_to_text(item.get("description"))]
    for block in item.get("lists") or []:
        parts.append(f"{block.get('text', '')}\n{html_to_text(block.get('content'))}")
    parts.append(item.get("additionalPlain") or html_to_text(item.get("additional")))
    return "\n\n".join(p.strip() for p in parts if p and p.strip())


def parse(payload: list, entry: CompanyEntry) -> list[Job]:
    jobs: list[Job] = []
    for item in payload:
        if not item.get("id") or not item.get("text") or not item.get("hostedUrl"):
            continue
        cats = item.get("categories") or {}
        locations = cats.get("allLocations") or [cats.get("location") or ""]
        jobs.append(
            Job(
                source="lever",
                board=entry.slug,
                external_id=item["id"],
                company=entry.name,
                title=item["text"].strip(),
                url=item["hostedUrl"],
                location_raw="; ".join(loc for loc in locations if loc),
                description_text=_description(item),
                posted_at=from_millis(item.get("createdAt")),
                workplace_type=(item.get("workplaceType") or "").lower(),
            )
        )
    return jobs


async def fetch(client: httpx.AsyncClient, entry: CompanyEntry) -> list[Job]:
    payload = await get_json(client, URL.format(slug=entry.slug), params={"mode": "json"})
    return parse(payload, entry)
