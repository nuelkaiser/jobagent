import asyncio

import httpx

from conftest import make_job
from jobagent.models import CompanyEntry
from jobagent.sources import HYDRATORS, ashby, greenhouse, lever
from jobagent.sources.base import html_to_text


def entry(ats, slug, name="Acme"):
    return CompanyEntry(name=name, ats=ats, slug=slug)


def test_html_to_text_handles_escaped_greenhouse_html():
    raw = "&lt;p&gt;Build &amp;amp; ship&lt;/p&gt;&lt;ul&gt;&lt;li&gt;React&lt;/li&gt;&lt;li&gt;TS&lt;/li&gt;&lt;/ul&gt;"
    text = html_to_text(raw)
    assert "Build & ship" in text and "• React" in text and "<" not in text


def test_greenhouse_parse():
    payload = {"jobs": [
        {"id": 1, "title": " Software Engineer ", "absolute_url": "https://x/1", "company_name": "Monzo",
         "location": {"name": "London"}, "content": "&lt;p&gt;Hi&lt;/p&gt;", "first_published": "2026-10-21T08:12:57-04:00"},
        {"id": 2, "title": "", "absolute_url": "https://x/2"},  # no title: skipped
    ]}
    jobs = greenhouse.parse(payload, entry("greenhouse", "monzo"))
    assert len(jobs) == 1
    j = jobs[0]
    assert (j.company, j.title, j.location_raw, j.description_text) == ("Monzo", "Software Engineer", "London", "Hi")
    assert j.posted_at is not None and j.key == "greenhouse:monzo:1"


def _greenhouse_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_greenhouse_listing_does_not_ask_for_descriptions():
    """A board is listed every 30 minutes; the descriptions (the bulk of the bytes) are fetched only for new jobs."""
    seen = []

    def handler(req):
        seen.append(req.url)
        return httpx.Response(200, json={"jobs": [
            {"id": 7, "title": "Software Engineer", "absolute_url": "https://x/7", "location": {"name": "London"}},
        ]})

    async def go():
        async with _greenhouse_client(handler) as c:
            return await greenhouse.fetch(c, entry("greenhouse", "monzo"))

    jobs = asyncio.run(go())
    assert [j.external_id for j in jobs] == ["7"] and jobs[0].description_text == ""
    assert len(seen) == 1 and "content" not in seen[0].params


def test_greenhouse_hydrate_loads_one_jobs_description():
    seen = []

    def handler(req):
        seen.append(req.url.path)
        return httpx.Response(200, json={"id": 7, "content": "&lt;p&gt;Build &amp;amp; ship React&lt;/p&gt;"})

    job = make_job(source="greenhouse", board="monzo", external_id="7")

    async def go():
        async with _greenhouse_client(handler) as c:
            return await greenhouse.hydrate(c, entry("greenhouse", "monzo"), job)

    out = asyncio.run(go())
    assert seen == ["/v1/boards/monzo/jobs/7"]
    assert out.description_text == "Build & ship React" and out.title == job.title


def test_greenhouse_is_a_hydrating_source():
    assert "greenhouse" in HYDRATORS


def test_lever_parse():
    payload = [{
        "id": "abc", "text": "Frontend Engineer", "hostedUrl": "https://l/abc", "createdAt": 1792767640768,
        "categories": {"location": "Stockholm", "allLocations": ["Stockholm", "London"]},
        "workplaceType": "Hybrid", "descriptionPlain": "About", "additionalPlain": "Perks",
        "lists": [{"text": "You will", "content": "<li>Ship</li>"}],
    }]
    (j,) = lever.parse(payload, entry("lever", "spotify", "Spotify"))
    assert j.location_raw == "Stockholm; London" and j.workplace_type == "hybrid"
    assert "You will" in j.description_text and "Perks" in j.description_text and j.posted_at is not None


def test_ashby_parse_skips_unlisted_and_merges_locations():
    payload = {"jobs": [
        {"id": "1", "title": "Full-Stack Engineer", "jobUrl": "https://a/1", "location": "Toronto",
         "secondaryLocations": [{"location": "Canada"}, {"location": "Toronto"}], "isRemote": True,
         "descriptionPlain": "Text", "publishedAt": "2026-09-15T18:21:37.401+00:00", "isListed": True},
        {"id": "2", "title": "Hidden", "jobUrl": "https://a/2", "isListed": False},
    ]}
    jobs = ashby.parse(payload, entry("ashby", "cohere", "Cohere"))
    assert len(jobs) == 1
    assert jobs[0].location_raw == "Toronto; Canada" and jobs[0].workplace_type == "remote"


def test_fingerprint_matches_across_boards():
    a = make_job(source="greenhouse", external_id="1")
    b = make_job(source="lever", external_id="zzz")
    assert a.fingerprint == b.fingerprint and a.key != b.key
