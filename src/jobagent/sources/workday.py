"""Workday career sites (Morgan Stanley and thousands of other employers).

Config (companies.yaml `params`): host, tenant, site, and optionally
`countries` (names; resolved to the site's own facet ids so we only page through those countries)
and `country_facet` (default "Location_Country").
"""
from __future__ import annotations

import asyncio
import logging
import re

import httpx

from ..models import CompanyEntry, Job
from .base import html_to_text, get_json, parse_iso, post_json

log = logging.getLogger("jobagent")

PAGE = 20  # Workday rejects larger pages
MAX_PAGES = 100
_MULTI = re.compile(r"^\d+\s+Locations?$", re.I)


def _base(p: dict) -> str:
    return f"https://{p['host']}/wday/cxs/{p['tenant']}/{p['site']}"


def _body(offset: int, applied: dict) -> dict:
    return {"appliedFacets": applied, "limit": PAGE, "offset": offset, "searchText": ""}


def resolve_country_ids(facets: list[dict], facet_param: str, wanted: list[str]) -> list[str]:
    names = {w.lower() for w in wanted}
    for facet in facets:
        if facet.get("facetParameter") == facet_param:
            return [v["id"] for v in facet.get("values", []) if v.get("descriptor", "").lower() in names]
    return []


def parse(postings: list[dict], entry: CompanyEntry) -> list[Job]:
    p = entry.params
    jobs: list[Job] = []
    for item in postings:
        path, title = item.get("externalPath"), item.get("title")
        if not path or not title:
            continue
        bullets = item.get("bulletFields") or []
        loc = item.get("locationsText") or ""
        multi = bool(_MULTI.match(loc.strip()))
        jobs.append(
            Job(
                source="workday",
                board=entry.slug,
                external_id=bullets[0] if bullets else path.rsplit("_", 1)[-1],
                company=entry.name,
                title=title.strip(),
                url=f"https://{p['host']}/{p['site']}{path}",
                # "2 Locations" says nothing; the detail call has the real list (see apply_detail).
                location_raw="Multiple locations" if multi else loc,
                extra={"path": path, "multi_location": "1" if multi else ""},
            )
        )
    return jobs


async def fetch(client: httpx.AsyncClient, entry: CompanyEntry) -> list[Job]:
    p = entry.params
    url = f"{_base(p)}/jobs"
    applied: dict = {}
    first = await post_json(client, url, _body(0, applied))
    if p.get("countries"):
        facet = p.get("country_facet", "Location_Country")
        ids = resolve_country_ids(first.get("facets", []), facet, p["countries"])
        if not ids:
            return []  # none of the wanted countries has openings right now
        applied = {facet: ids}
        first = await post_json(client, url, _body(0, applied))

    total = first.get("total", 0)  # only present on the first page
    postings = list(first.get("jobPostings", []))
    offset = PAGE
    while offset < total and offset // PAGE < MAX_PAGES:
        await asyncio.sleep(0.2)
        page = await post_json(client, url, _body(offset, applied))
        postings.extend(page.get("jobPostings", []))
        offset += PAGE
    return parse(postings, entry)


def apply_detail(job: Job, info: dict) -> Job:
    update: dict = {"description_text": html_to_text(info.get("jobDescription"))}
    if info.get("startDate"):
        update["posted_at"] = parse_iso(info["startDate"])
    if info.get("externalUrl"):
        update["url"] = info["externalUrl"]
    if job.extra.get("multi_location"):
        locs = [info.get("location") or ""] + list(info.get("additionalLocations") or [])
        update["location_raw"] = "; ".join(loc for loc in locs if loc) or job.location_raw
    return job.model_copy(update=update)


async def hydrate(client: httpx.AsyncClient, entry: CompanyEntry, job: Job) -> Job:
    data = await get_json(client, f"{_base(entry.params)}{job.extra['path']}")
    return apply_detail(job, data.get("jobPostingInfo", {}))
