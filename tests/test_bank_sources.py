"""Parser tests for the bank adapters. Fixtures mirror the real response shapes observed on 2026-11-07
(trimmed); they exist so a site redesign shows up as a failing test, not as silently missing jobs."""
import asyncio

from jobagent import cycle
from jobagent.config import Settings
from jobagent.filters import evaluate, passes_precheck
from jobagent.models import CompanyEntry
from jobagent.sources import avature, barclays, goldman, oracle, workday
from jobagent.store import Store
from conftest import make_job


def entry(ats, slug, **params):
    return CompanyEntry(name=slug.title(), ats=ats, slug=slug, params=params)


# ---------------- Workday ----------------
def test_workday_parse_and_multi_location_and_detail():
    e = entry("workday", "ms", host="ms.wd5.myworkdayjobs.com", tenant="ms", site="External")
    postings = [
        {"title": "Full-Stack Software Engineer", "externalPath": "/job/Glasgow-United-Kingdom/Full-Stack_JR1",
         "locationsText": "Glasgow, United Kingdom", "bulletFields": ["JR1"]},
        {"title": "Technology Analyst", "externalPath": "/job/Toronto/Tech-Analyst_JR2",
         "locationsText": "2 Locations", "bulletFields": ["JR2"]},
        {"title": "", "externalPath": "/x"},  # skipped
    ]
    a, b = workday.parse(postings, e)
    assert a.external_id == "JR1" and a.url == "https://ms.wd5.myworkdayjobs.com/External/job/Glasgow-United-Kingdom/Full-Stack_JR1"
    assert b.location_raw == "Multiple locations" and b.extra["multi_location"] == "1"
    b2 = workday.apply_detail(b, {"jobDescription": "<p>Build things</p>", "startDate": "2026-11-06",
                                  "location": "Toronto, Canada", "additionalLocations": ["Calgary, Canada"]})
    assert b2.location_raw == "Toronto, Canada; Calgary, Canada"
    assert b2.description_text == "Build things" and b2.posted_at.year == 2026


def test_workday_country_ids_resolved_case_insensitively():
    facets = [{"facetParameter": "Location_Country", "values": [
        {"descriptor": "United Kingdom", "id": "uk"}, {"descriptor": "India", "id": "in"}, {"descriptor": "canada", "id": "ca"}]}]
    assert workday.resolve_country_ids(facets, "Location_Country", ["Canada", "United Kingdom", "Netherlands"]) == ["uk", "ca"]
    assert workday.resolve_country_ids(facets, "Other_Facet", ["Canada"]) == []


# ---------------- Oracle (JPMorgan) ----------------
def test_oracle_parse_and_url():
    e = entry("oracle", "jpmorgan", host="jpmc.fa.oraclecloud.com", site="CX_1001", location_ids=["1", "2"])
    payload = {"items": [{"TotalJobsCount": 2, "requisitionList": [
        {"Id": "210587260", "Title": "Software Engineer II", "PostedDate": "2026-11-07",
         "PrimaryLocation": "LONDON, LONDON, United Kingdom", "WorkplaceType": "On-site",
         "ShortDescriptionStr": "<p>Java</p>", "secondaryLocations": [{"Name": "GLASGOW, United Kingdom"}]},
        {"Title": "no id"},
    ]}]}
    jobs, total = oracle.parse(payload, e)
    (j,) = jobs
    assert total == 2 and j.workplace_type == "onsite"
    assert j.location_raw == "LONDON, LONDON, United Kingdom; GLASGOW, United Kingdom"
    assert j.url.endswith("/sites/CX_1001/job/210587260")
    assert "selectedLocationsFacet=1%3B2" in oracle._list_url(e.params, 0)   # separator must stay %3B
    full = oracle.apply_detail(j, {"ExternalDescriptionStr": "<p>About</p>", "ExternalQualificationsStr": "<li>React</li>"})
    assert "About" in full.description_text and "React" in full.description_text


# ---------------- Goldman ----------------
def test_goldman_parse_skips_notices_and_marks_early_career():
    e = entry("goldman", "goldmansachs")
    items = [
        {"roleId": "1_GS_EARLY_CAREER", "jobTitle": "Engineering Analyst", "status": "POSTED", "descriptionHtml": "<p>Code</p>",
         "lastPostedDate": "2026-11-05T10:00:00Z", "locations": [{"city": "London", "state": "Greater London", "country": "United Kingdom"}]},
        {"roleId": "2_GS_NOTICE_OF_FILING_LCA", "jobTitle": "Associate", "status": "POSTED", "locations": []},   # legal notice, not a job
        {"roleId": "3_GS_MID_CAREER", "jobTitle": "Closed role", "status": "CLOSED", "locations": []},
    ]
    (j,) = goldman.parse(items, e)
    assert j.extra["early_career"] == "1" and j.url == "https://higher.gs.com/roles/1"
    assert j.location_raw == "London, Greater London, United Kingdom" and j.description_text == "Code"


def test_goldman_early_career_tag_feeds_signals(profile):
    e = entry("goldman", "goldmansachs")
    (j,) = goldman.parse([{"roleId": "1_GS_EARLY_CAREER", "jobTitle": "Software Engineering Analyst", "status": "POSTED",
                           "locations": [{"city": "London", "country": "United Kingdom"}]}], e)
    assert evaluate(j, profile).signals.early_career


# ---------------- Barclays ----------------
BARCLAYS_FRAGMENT = """
<div id="search-results" data-total-results="637" data-total-pages="7">
<div class="list-item"><a href="/job/london/technology-analyst/13015/111" class="headline-3 job-title--link" data-job-id="111"><strong>2027 Technology Analyst Summer Internship Programme London</strong></a>
 <div class="job-location"> London, United Kingdom</div><div class="job-date"><span>05 Nov</span></div></div>
<div class="list-item"><a href="/job/pune/software-engineer/13015/222" class="x" data-job-id="222"><strong>Software Engineer &amp; Co</strong></a>
 <div class="job-location">
   Pune, India</div></div></div>"""


def test_barclays_parse_listing_and_detail():
    e = entry("barclays", "barclays", host="search.jobs.barclays")
    jobs, total = barclays.parse(BARCLAYS_FRAGMENT, e)
    assert total == 637 and [j.external_id for j in jobs] == ["111", "222"]
    assert jobs[0].location_raw == "London, United Kingdom" and jobs[1].title == "Software Engineer & Co"
    assert jobs[0].url == "https://search.jobs.barclays/job/london/technology-analyst/13015/111"
    page = ('<html><script type="application/ld+json">{"@type":"JobPosting","description":"&lt;p&gt;Python and React&lt;/p&gt;",'
            '"datePosted":"2026-10-02"}</script></html>')
    full = barclays.apply_detail(jobs[0], page)
    assert full.description_text == "Python and React" and full.posted_at.month == 10
    assert barclays.apply_detail(jobs[0], "<html>no json-ld</html>") == jobs[0]   # degrade, don't crash


# ---------------- Bloomberg (Avature) ----------------
AVATURE_LIST = """
<article class="article article--result" id="article--1"><div class="article__header"><div class="article__header__text">
<h3 class="article__header__text__title title title--04"><a class="link" href="https://bloomberg.avature.net/careers/JobDetail/Software-Engineer-Core/46044">
 Software Engineer, Core </a></h3><div class="article__header__text__subtitle"><span class="list-item-location">London, United Kingdom</span></div></div></div></article>
<article class="article article--result" id="article--2"><h3><a class="link" href="https://bloomberg.avature.net/careers/JobDetail/Analyst/46045">Analyst</a></h3></article>
<article class="article article--result" id="article--3">no link here</article>"""

AVATURE_DETAIL = """
<article class="article article--details"><div class="article__content"><div class="article__content__view">
<div class="article__content__view__field "><div class="article__content__view__field__label"> Location </div>
<div class="article__content__view__field__value"> London </div></div></div></div></article>
<article class="article article--details"><div class="article__header"><h2>Description &amp; Requirements</h2></div>
<div class="article__content__view__field tf_replaceFieldVideoTokens field--rich-text">
<div class="article__content__view__field__value"><div>Build &amp; ship C++ and TypeScript.</div><ul><li>React</li></ul></div></div></article>"""


def test_avature_parse_and_detail():
    e = entry("avature", "bloomberg", host="bloomberg.avature.net")
    jobs = avature.parse(AVATURE_LIST, e)
    assert [j.external_id for j in jobs] == ["46044", "46045"]
    assert jobs[0].title == "Software Engineer, Core" and jobs[0].location_raw == "London, United Kingdom"
    assert jobs[1].location_raw == ""
    full = avature.apply_detail(jobs[1], AVATURE_DETAIL)
    assert "Build & ship C++ and TypeScript." in full.description_text and "• React" in full.description_text
    assert full.location_raw == "London"                       # filled from the detail only when the listing had none
    assert avature.apply_detail(jobs[0], AVATURE_DETAIL).location_raw == "London, United Kingdom"   # not overwritten


# ---------------- hydration in the cycle ----------------
def test_hydrate_new_only_touches_new_candidates_that_pass_prechecks(profile, monkeypatch):
    e = entry("barclays", "barclays", host="search.jobs.barclays")
    store = Store(":memory:")
    candidate = make_job(source="barclays", board="barclays", external_id="1", title="Technology Analyst Intern", location="London, United Kingdom")
    wrong_place = make_job(source="barclays", board="barclays", external_id="2", title="Software Engineer", location="Pune, India")
    senior = make_job(source="barclays", board="barclays", external_id="3", title="Senior Software Engineer", location="London, United Kingdom")
    already = make_job(source="barclays", board="barclays", external_id="4", title="Software Engineer", location="London, United Kingdom")
    store.upsert_jobs([already], lambda j: evaluate(j, profile))   # known: must not be re-hydrated

    calls: list[str] = []

    async def fake_hydrate(client, entry, job):
        calls.append(job.external_id)
        if job.external_id == "boom":
            raise RuntimeError("x")
        return job.model_copy(update={"description_text": "loaded"})

    monkeypatch.setitem(cycle.HYDRATORS, "barclays", fake_hydrate)
    out = asyncio.run(cycle.hydrate_new(None, e, [candidate, wrong_place, senior, already], store, profile, 4))
    assert calls == ["1"]
    assert {j.external_id: j.description_text for j in out} == {"1": "loaded", "2": "", "3": "", "4": ""}


def test_hydrate_failure_keeps_the_job(profile, monkeypatch):
    e = entry("barclays", "barclays")
    job = make_job(source="barclays", board="barclays", external_id="1", title="Technology Analyst Intern", location="London, United Kingdom")

    async def broken(client, entry, job):
        raise RuntimeError("detail page down")

    monkeypatch.setitem(cycle.HYDRATORS, "barclays", broken)
    out = asyncio.run(cycle.hydrate_new(None, e, [job], Store(":memory:"), profile, 4))
    assert out == [job]


def test_bank_associate_grade_is_not_early_career(profile):
    senior_ish = make_job(title="Software Engineer - Associate - London", location="London, United Kingdom")
    assert not evaluate(senior_ish, profile).signals.early_career
    assert evaluate(make_job(title="Software Engineering Analyst", location="London, United Kingdom"), profile).signals.early_career


def test_java_python_role_stays_out_of_the_digest(profile):
    """Generalist (non-JS) roles are out of scope: a generic-titled SWE role whose stack is Java/Python
    must not reach the digest on stack alone."""
    d = evaluate(make_job(title="Software Engineer II", location="London, United Kingdom",
                          description="Java, Spring, Python, SQL and AWS in a Kubernetes environment."), profile)
    assert d.score < 55
    js = evaluate(make_job(title="Software Engineer II", location="London, United Kingdom",
                           description="React, TypeScript, Next.js and Node.js."), profile)
    assert js.score >= 55


def test_bank_style_titles_pass_the_title_gate(profile):
    for title in ("2027 Technology Analyst Summer Internship Programme London", "Software Engineer Program - Analyst"):
        job = make_job(title=title, location="London, United Kingdom")
        assert passes_precheck(job, profile), title
        assert evaluate(job, profile).signals.early_career
    assert not passes_precheck(make_job(title="2027 Operations Analyst Summer Internship Programme London"), profile)
