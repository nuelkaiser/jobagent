"""Oracle HCM "Candidate Experience" career sites (JPMorgan and many others).

Config (`params`): host, site (e.g. CX_1001), optional `location_ids` (Oracle location-facet ids,
as strings; without them you page through the whole world).
"""
from __future__ import annotations

import asyncio

import httpx

from ..models import CompanyEntry, Job
from .base import get_json, html_to_text, parse_iso

PAGE = 50
MAX_PAGES = 100

_WORKPLACE = {"on-site": "onsite", "onsite": "onsite", "hybrid": "hybrid", "remote": "remote"}


def _api(p: dict) -> str:
    return f"https://{p['host']}/hcmRestApi/resources/latest"


def _list_url(p: dict, offset: int) -> str:
    finder = f"findReqs;siteNumber={p['site']},limit={PAGE},offset={offset},sortBy=POSTING_DATES_DESC"
    if p.get("location_ids"):
        # %3B is Oracle's list separator; built by hand because httpx would double-encode it.
        finder += ",selectedLocationsFacet=" + "%3B".join(str(i) for i in p["location_ids"])
    return f"{_api(p)}/recruitingCEJobRequisitions?onlyData=true&expand=requisitionList.secondaryLocations&finder={finder}"


def _locations(req: dict) -> str:
    names = [req.get("PrimaryLocation") or ""]
    for sec in req.get("secondaryLocations") or []:
        names.append(sec.get("Name") or sec.get("LocationName") or "")
    return "; ".join(dict.fromkeys(n for n in names if n))


def parse(payload: dict, entry: CompanyEntry) -> tuple[list[Job], int]:
    """Returns (jobs, total_matching)."""
    p = entry.params
    item = (payload.get("items") or [{}])[0]
    jobs: list[Job] = []
    for req in item.get("requisitionList") or []:
        if not req.get("Id") or not req.get("Title"):
            continue
        jobs.append(
            Job(
                source="oracle",
                board=entry.slug,
                external_id=str(req["Id"]),
                company=entry.name,
                title=req["Title"].strip(),
                url=f"https://{p['host']}/hcmUI/CandidateExperience/en/sites/{p['site']}/job/{req['Id']}",
                location_raw=_locations(req),
                description_text=html_to_text(req.get("ShortDescriptionStr")),
                posted_at=parse_iso(req.get("PostedDate")),
                workplace_type=_WORKPLACE.get((req.get("WorkplaceType") or "").lower(), ""),
            )
        )
    return jobs, int(item.get("TotalJobsCount") or 0)


async def fetch(client: httpx.AsyncClient, entry: CompanyEntry) -> list[Job]:
    jobs: list[Job] = []
    offset = 0
    while offset // PAGE < MAX_PAGES:
        page, total = parse(await get_json(client, _list_url(entry.params, offset)), entry)
        jobs.extend(page)
        offset += PAGE
        if not page or offset >= total:
            break
        await asyncio.sleep(0.2)
    return jobs


def apply_detail(job: Job, detail: dict) -> Job:
    parts = [detail.get(k) for k in ("ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr")]
    text = "\n\n".join(html_to_text(p) for p in parts if p)
    return job.model_copy(update={"description_text": text or job.description_text})


async def hydrate(client: httpx.AsyncClient, entry: CompanyEntry, job: Job) -> Job:
    p = entry.params
    url = (
        f"{_api(p)}/recruitingCEJobRequisitionDetails?expand=all&onlyData=true"
        f"&finder=ById;Id=%22{job.external_id}%22,siteNumber={p['site']}"
    )
    data = await get_json(client, url)
    return apply_detail(job, (data.get("items") or [{}])[0])
