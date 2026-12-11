"""Barclays careers (Radancy "TalentBrew" site).

The listing endpoint returns an HTML fragment inside JSON, so we parse it with regexes anchored on the
attributes TalentBrew sets (`data-job-id`, `job-location`). Each detail page embeds a schema.org
JobPosting as JSON-LD, which is the reliable source for the description and posted date.

Config (`params`): host (default search.jobs.barclays).
"""
from __future__ import annotations

import asyncio
import html
import math
import re

import httpx

from ..models import CompanyEntry, Job
from .base import ld_json_job_posting, html_to_text, parse_iso, request

PAGE = 100
MAX_PAGES = 30

_ITEM = re.compile(
    r'<a href="(?P<href>/job/[^"]+)"[^>]*data-job-id="(?P<id>\d+)"[^>]*>\s*<strong>(?P<title>.*?)</strong>\s*</a>'
    r'\s*<div class="job-location">\s*(?P<loc>.*?)\s*</div>',
    re.S,
)
_TOTAL = re.compile(r'data-total-results="(\d+)"')


def _list_url(host: str, page: int) -> str:
    return (
        f"https://{host}/search-jobs/results?ActiveFacetID=0&CurrentPage={page}&RecordsPerPage={PAGE}"
        "&TotalContentResults=&Distance=50&RadiusUnitType=0&Keywords=&Location=&ShowRadius=False"
        "&IsPagination=False&CustomFacetName=&FacetTerm=&FacetType=0"
        "&SearchResultsModuleName=Search+Results&SearchFiltersModuleName=Search+Filters"
        "&SortCriteria=1&SortDirection=1&SearchType=5&PostalCode=&ResultsType=0"
        "&fc=&fl=&fcf=&afc=&afl=&afcf=&TotalContentPages=NaN"
    )


def parse(fragment: str, entry: CompanyEntry) -> tuple[list[Job], int]:
    host = entry.params.get("host", "search.jobs.barclays")
    jobs = [
        Job(
            source="barclays",
            board=entry.slug,
            external_id=m["id"],
            company=entry.name,
            title=html.unescape(m["title"]).strip(),
            url=f"https://{host}{m['href']}",
            location_raw=html.unescape(re.sub(r"\s+", " ", m["loc"])).strip(),
        )
        for m in _ITEM.finditer(fragment)
    ]
    total = _TOTAL.search(fragment)
    return jobs, int(total.group(1)) if total else len(jobs)


async def fetch(client: httpx.AsyncClient, entry: CompanyEntry) -> list[Job]:
    host = entry.params.get("host", "search.jobs.barclays")
    jobs: list[Job] = []
    page, pages = 1, 1
    while page <= min(pages, MAX_PAGES):
        resp = await request(client, "GET", _list_url(host, page), headers={"X-Requested-With": "XMLHttpRequest"})
        batch, total = parse(resp.json().get("results", ""), entry)
        jobs.extend(batch)
        pages = math.ceil(total / PAGE)
        if not batch:
            break
        page += 1
        await asyncio.sleep(0.2)
    return list({j.key: j for j in jobs}.values())


def apply_detail(job: Job, page_html: str) -> Job:
    posting = ld_json_job_posting(page_html)
    if not posting:
        return job
    update: dict = {"description_text": html_to_text(posting.get("description")) or job.description_text}
    if posting.get("datePosted"):
        update["posted_at"] = parse_iso(posting["datePosted"])
    return job.model_copy(update=update)


async def hydrate(client: httpx.AsyncClient, entry: CompanyEntry, job: Job) -> Job:
    resp = await request(client, "GET", job.url)
    return apply_detail(job, resp.text)
