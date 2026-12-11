"""Goldman Sachs: the GraphQL API behind higher.gs.com (no per-job detail call needed).

Config (`params`, all optional): experiences (default EARLY_CAREER + PROFESSIONAL).
Their feed also contains "NOTICE_OF_FILING_LCA" entries: legally required US visa-filing notices,
not real openings; they are skipped.
"""
from __future__ import annotations

import asyncio

import httpx

from ..models import CompanyEntry, Job
from .base import html_to_text, parse_iso, post_json

GQL = "https://api-higher.gs.com/gateway/api/v1/graphql"
PAGE = 100
MAX_PAGES = 30

QUERY = """query GetRoles($searchQueryInput: RoleSearchQueryInput!) {
  roleSearch(searchQueryInput: $searchQueryInput) {
    totalCount
    items {
      roleId jobTitle division jobFunction corporateTitle status lastPostedDate shortDescription descriptionHtml
      locations { primary state country city }
    }
  }
}"""


def _location(loc: dict) -> str:
    return ", ".join(x for x in (loc.get("city"), loc.get("state"), loc.get("country")) if x)


def parse(items: list[dict], entry: CompanyEntry) -> list[Job]:
    jobs: list[Job] = []
    for it in items:
        role_id, title = it.get("roleId") or "", it.get("jobTitle")
        if not role_id or not title or "NOTICE_OF_FILING" in role_id or it.get("status") != "POSTED":
            continue
        locations = "; ".join(dict.fromkeys(_location(l) for l in it.get("locations") or [] if _location(l)))
        extra = {"division": it.get("division") or "", "function": it.get("jobFunction") or "",
                 "level": it.get("corporateTitle") or ""}
        if role_id.endswith("_EARLY_CAREER"):
            extra["early_career"] = "1"
        jobs.append(
            Job(
                source="goldman",
                board=entry.slug,
                external_id=role_id,
                company=entry.name,
                title=title.strip(),
                # Unverified: higher.gs.com serves its app shell (200) for any id, so this format
                # is the numeric prefix as the site links it, not something we could test.
                url=f"https://higher.gs.com/roles/{role_id.split('_', 1)[0]}",
                location_raw=locations,
                description_text=html_to_text(it.get("descriptionHtml")) or (it.get("shortDescription") or ""),
                posted_at=parse_iso(it.get("lastPostedDate")),
                extra=extra,
            )
        )
    return jobs


async def fetch(client: httpx.AsyncClient, entry: CompanyEntry) -> list[Job]:
    experiences = entry.params.get("experiences", ["EARLY_CAREER", "PROFESSIONAL"])
    items: list[dict] = []
    for page_no in range(MAX_PAGES):
        data = await post_json(client, GQL, {
            "operationName": "GetRoles",
            "query": QUERY,
            "variables": {"searchQueryInput": {
                "page": {"pageSize": PAGE, "pageNumber": page_no},
                "sort": {"sortStrategy": "POSTED_DATE", "sortOrder": "DESC"},
                "filters": [], "experiences": experiences, "searchTerm": "",
            }},
        })
        if data.get("errors"):
            raise RuntimeError(f"Goldman GraphQL error: {str(data['errors'])[:200]}")
        search = data["data"]["roleSearch"]
        batch = search.get("items") or []
        items.extend(batch)
        if not batch or len(items) >= search.get("totalCount", 0):
            break
        await asyncio.sleep(0.2)
    return parse(items, entry)
