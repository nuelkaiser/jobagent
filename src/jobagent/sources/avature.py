"""Avature career portals (Bloomberg).

careers.bloomberg.com itself sits behind a bot-challenge wall that we deliberately do not try to get
past. Bloomberg's Avature portal is openly served and its robots.txt allows /careers (it only
disallows URLs containing `qtvc=`, which we never request). We page politely at 12 jobs per page.

Config (`params`): host, portal (default "careers").
"""
from __future__ import annotations

import asyncio
import html
import re

import httpx

from ..models import CompanyEntry, Job
from .base import html_to_text, request

PAGE = 12            # Avature ignores larger page sizes
MAX_PAGES = 80
POLITE_DELAY = 0.4   # seconds between listing pages

_ARTICLE = re.compile(r'<article class="article article--result".*?</article>', re.S)
_LINK = re.compile(r'<h3[^>]*>\s*<a class="link" href="(?P<href>[^"]+/JobDetail/[^"]+/(?P<id>\d+))"[^>]*>\s*(?P<title>.*?)\s*</a>', re.S)
_LOC = re.compile(r'class="list-item-location">(.*?)</span>', re.S)
_FIELD = re.compile(
    r'article__content__view__field__label">\s*(?P<label>.*?)\s*</div>\s*'
    r'<div class="article__content__view__field__value">\s*(?P<value>.*?)\s*</div>',
    re.S,
)


def _clean(text: str) -> str:
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text))).strip()


def parse(page_html: str, entry: CompanyEntry) -> list[Job]:
    jobs: list[Job] = []
    for art in _ARTICLE.findall(page_html):
        link = _LINK.search(art)
        if not link:
            continue
        loc = _LOC.search(art)
        jobs.append(
            Job(
                source="avature",
                board=entry.slug,
                external_id=link["id"],
                company=entry.name,
                title=_clean(link["title"]),
                url=link["href"],
                location_raw=_clean(loc.group(1)) if loc else "",
            )
        )
    return jobs


async def fetch(client: httpx.AsyncClient, entry: CompanyEntry) -> list[Job]:
    p = entry.params
    base = f"https://{p['host']}/{p.get('portal', 'careers')}/SearchJobs"
    seen: dict[str, Job] = {}
    for page_no in range(MAX_PAGES):
        resp = await request(client, "GET", base, params={"jobRecordsPerPage": PAGE, "jobOffset": page_no * PAGE})
        batch = [j for j in parse(resp.text, entry) if j.key not in seen]
        if not batch:   # past the last page Avature repeats or empties the list
            break
        seen.update({j.key: j for j in batch})
        await asyncio.sleep(POLITE_DELAY)
    return list(seen.values())


def apply_detail(job: Job, page_html: str) -> Job:
    # Rich-text sections (Description & Requirements) are the description; label/value pairs hold metadata.
    sections = [s for s in re.split(r"(?=<article )", page_html) if "field--rich-text" in s]
    description = "\n\n".join(html_to_text(s) for s in sections)
    fields = {_clean(m["label"]).lower(): _clean(m["value"]) for m in _FIELD.finditer(page_html)}
    update: dict = {"description_text": description or job.description_text}
    if not job.location_raw and fields.get("location"):
        update["location_raw"] = fields["location"]
    return job.model_copy(update=update)


async def hydrate(client: httpx.AsyncClient, entry: CompanyEntry, job: Job) -> Job:
    resp = await request(client, "GET", job.url)
    return apply_detail(job, resp.text)
