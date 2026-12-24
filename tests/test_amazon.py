"""Amazon (amazon.jobs/en/search.json): parsing, paging per country, and how its real titles fare against the rules."""
import asyncio
import json

import httpx
import pytest
from conftest import make_job  # noqa: F401  (kept for symmetry with the other source tests)
from jobagent.filters import evaluate
from jobagent.models import CompanyEntry
from jobagent.sources import FETCHERS, amazon


def entry(**params):
    return CompanyEntry(name="Amazon", ats="amazon", slug="amazon",
                        params={"countries": ["GBR", "CAN"], "category": "software-development", **params})


def _loc(city, state, country, iso3):
    return json.dumps({"normalizedCityName": city, "normalizedStateName": state, "normalizedCountryName": country,
                       "normalizedCountryCode": iso3, "type": "ONSITE"})


def item(**over):
    base = {
        "id_icims": "3001", "title": "2027 Software Dev Engineer Intern - Edinburgh",
        "job_path": "/en/jobs/3001/2027-software-dev-engineer-intern-edinburgh",
        "normalized_location": "Edinburgh, Scotland, GBR", "location": "GB, MLN, Edinburgh",
        "locations": [_loc("Edinburgh", "Scotland", "United Kingdom", "GBR")],
        "posted_date": "December  8, 2026", "is_intern": None, "university_job": None,
        "description": "Build services.<br/><br/>Work with <b>Java</b> and TypeScript.",
        "basic_qualifications": "- Currently working towards a degree",
        "preferred_qualifications": "- Experience with React",
    }
    base.update(over)
    return base


# ---------------- parse ----------------
def test_parse_builds_a_job_with_a_readable_location_and_the_qualifications():
    (j,) = amazon.parse([item()], entry())
    assert j.key == "amazon:amazon:3001" and j.company == "Amazon" and j.source == "amazon"
    assert j.url == "https://www.amazon.jobs/en/jobs/3001/2027-software-dev-engineer-intern-edinburgh"
    # "GBR" alone means nothing to the location rules; the country name comes from the structured locations
    assert j.location_raw == "Edinburgh, Scotland, United Kingdom"
    assert "Build services." in j.description_text and "Java" in j.description_text and "<" not in j.description_text
    # the "N years" ask lives in the qualifications, so they must reach the signals
    assert "Currently working towards a degree" in j.description_text and "Experience with React" in j.description_text
    assert (j.posted_at.year, j.posted_at.month, j.posted_at.day) == (2026, 12, 8)   # note the double space in the date


def test_parse_joins_several_locations_without_repeating_one():
    locs = [_loc("London", "England", "United Kingdom", "GBR"), _loc("Cardiff", "Wales", "United Kingdom", "GBR"),
            _loc("London", "England", "United Kingdom", "GBR")]
    (j,) = amazon.parse([item(locations=locs)], entry())
    assert j.location_raw == "London, England, United Kingdom; Cardiff, Wales, United Kingdom"


def test_parse_falls_back_to_the_normalized_location_and_survives_bad_data():
    (j,) = amazon.parse([item(locations=["not json", None], posted_date="soon")], entry())
    assert j.location_raw == "Edinburgh, Scotland, GBR" and j.posted_at is None


def test_parse_skips_rows_without_id_title_or_path_and_repeated_ids():
    rows = [item(), item(), item(id_icims="3002", title=""), item(id_icims="", title="x"), item(id_icims="3003", job_path="")]
    assert [j.external_id for j in amazon.parse(rows, entry())] == ["3001"]


def test_flags_mark_early_career_when_amazon_sets_them():
    (a,) = amazon.parse([item(is_intern="1")], entry())
    (b,) = amazon.parse([item(university_job="1")], entry())
    (c,) = amazon.parse([item()], entry())
    assert a.extra["early_career"] == "1" and b.extra["early_career"] == "1" and "early_career" not in c.extra


# ---------------- fetch ----------------
def test_fetch_pages_each_country_separately_and_is_polite(monkeypatch):
    sleeps, calls = [], []

    async def fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr(amazon.asyncio, "sleep", fake_sleep)

    def handler(req):
        p = dict(req.url.params)
        calls.append(p)
        country, offset = p["country"], int(p["offset"])
        total = {"GBR": 150, "CAN": 1}[country]
        n = min(100, total - offset)
        rows = [item(id_icims=f"{country}{offset + i}", job_path=f"/en/jobs/{country}{offset + i}/x") for i in range(n)]
        return httpx.Response(200, json={"hits": total, "jobs": rows})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await amazon.fetch(c, entry())

    jobs = asyncio.run(go())
    assert len(jobs) == 151
    assert [(c["country"], c["offset"]) for c in calls] == [("GBR", "0"), ("GBR", "100"), ("CAN", "0")]
    assert all(c["category[]"] == "software-development" and c["result_limit"] == "100" for c in calls)
    assert all("country[]" not in c for c in calls)        # that spelling is silently ignored by amazon.jobs
    assert len(sleeps) >= 2                                  # a pause between requests


def test_fetch_stops_on_an_empty_page_even_if_hits_is_larger(monkeypatch):
    async def no_sleep(s):
        return None

    monkeypatch.setattr(amazon.asyncio, "sleep", no_sleep)
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(200, json={"hits": 500, "jobs": []})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await amazon.fetch(c, entry(countries=["GBR"]))

    assert asyncio.run(go()) == [] and len(calls) == 1


def test_amazon_is_registered_and_needs_no_detail_call():
    from jobagent.sources import HYDRATORS
    assert FETCHERS["amazon"] is amazon.fetch and "amazon" not in HYDRATORS


# ---------------- real titles through the rules ----------------
@pytest.mark.parametrize(
    "title,location,keep",
    [
        ("2027 Software Dev Engineer Intern - Edinburgh", "Edinburgh, Scotland, United Kingdom", True),
        ("Software Development Engineer, Early Career - 2027 (CAN)", "Toronto, Ontario, Canada", True),
        ("Software Development Engineer II, Alexa", "London, England, United Kingdom", True),
        ("Sr. Software Dev Engineer, AI Security", "London, England, United Kingdom", False),
        ("Software Development Manager, Malvertising", "London, England, United Kingdom", False),
        ("Senior Delivery Consultant, Professional Services, UK NatSec, WWPS", "London, England, United Kingdom", False),
    ],
)
def test_amazon_titles_against_the_profile(profile, title, location, keep):
    job = make_job(title=title, location=location, source="amazon", board="amazon", company="Amazon")
    assert evaluate(job, profile).keep is keep


def test_an_amazon_internship_counts_as_early_career(profile):
    (j,) = amazon.parse([item()], entry())
    assert evaluate(j, profile).signals.early_career
