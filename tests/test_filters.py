import pytest

from jobagent.filters import check_title, classify_location, evaluate, extract_signals, has
from conftest import make_job


@pytest.mark.parametrize(
    "title,ok",
    [
        ("Software Engineer", True),
        ("Frontend Engineer, Growth", True),
        ("Full-Stack Developer", True),
        ("Software Engineering Intern", True),
        ("Graduate Software Engineer", True),
        ("Senior Software Engineer", False),
        ("Staff Frontend Engineer", False),
        ("Software Engineer III", False),
        ("Engineering Manager", False),
        ("Sales Engineer", False),
        ("Senior Sr. Backend Engineer", False),
        ("Data Scientist", False),
        ("Account Executive", False),
        ("Product Designer", False),
        ("Developer Advocate", False),
        # regressions found by reviewing real rejected titles
        ("Software Engineer, Security", True),
        ("Security Engineer", False),
        # focus is frontend / full-stack / product on a JS-TS stack: other-language and backend-only roles are out
        ("Python Engineer", False),
        ("Golang Engineer", False),
        ("Platform Engineer", False),
        ("Java Developer", False),
        ("Backend Engineer", False),
        ("Golang System Software Engineer - Containers", False),
        ("Python and Kubernetes Software Engineer - Data", False),
        ("Software Engineer - Cross-platform C++", False),
        ("Full Stack Software Engineer II - Java, React", True),   # names our stack too: kept
        ("Software Engineer (TypeScript / Python)", True),
        ("React Developer", True),
        ("TypeScript Engineer", True),
        ("2027 Technology Developer Summer Internship Programme London", True),
        ("Software Engineer, Design Systems", True),
        ("Solutions Engineer", False),
        ("Applied AI Engineer, Startups", True),
        ("Senior Applied AI Engineer", False),
    ],
)
def test_title(profile, title, ok):
    assert check_title(title, profile)[0] is ok


def test_word_boundaries():
    assert not has("International Business", ["intern"])
    assert has("Summer Intern 2027", ["intern"])
    assert not has("Indiana", ["india"])
    assert has("Remote - U.S.", ["u.s."])


@pytest.mark.parametrize(
    "location,workplace,bucket",
    [
        ("London, United Kingdom", "", "RELOCATE_CANDIDATE"),
        ("Toronto, Canada", "", "RELOCATE_CANDIDATE"),
        ("Singapore", "", "RELOCATE_CANDIDATE"),
        ("Remote - Canada", "remote", "REMOTE_COUNTRY_RESTRICTED"),   # residents of Canada, not "from anywhere"
        ("Seattle; Canada; New York", "remote", "REMOTE_COUNTRY_RESTRICTED"),
        ("Hybrid - San Francisco, CA", "", "ONSITE_BLOCKED"),        # a named US city beats the word "hybrid"
        ("Hybrid - San Francisco, New York City", "", "ONSITE_BLOCKED"),
        ("Hybrid - London", "", "RELOCATE_CANDIDATE"),
        ("Hybrid", "", "UNCLEAR"),
        ("San Francisco, CA; London, UK", "", "RELOCATE_CANDIDATE"),
        ("Remote - EMEA", "remote", "REMOTE_GLOBAL"),
        ("Worldwide", "", "REMOTE_GLOBAL"),
        ("Remote - Africa", "remote", "REMOTE_REGION_OK"),
        ("Remote", "remote", "REMOTE_UNSPECIFIED"),
        ("", "", "UNCLEAR"),
        ("Multiple Locations", "", "UNCLEAR"),
        ("N/A", "", "UNCLEAR"),                 # Goldman lists some roles this way: unknown is kept, not dropped
        ("Remote - US", "remote", "REMOTE_REGION_BLOCKED"),
        ("United States", "remote", "REMOTE_REGION_BLOCKED"),
        ("Remote - France", "remote", "REMOTE_REGION_BLOCKED"),
        ("New York, NY", "", "ONSITE_BLOCKED"),
        ("Bengaluru, India", "", "ONSITE_BLOCKED"),
        ("Seattle, WA", "hybrid", "ONSITE_BLOCKED"),
    ],
)
def test_location(profile, location, workplace, bucket):
    job = make_job(location=location, workplace_type=workplace)
    assert classify_location(job, profile)[0] == bucket


def test_signals_sponsorship_vs_no_sponsorship(profile):
    yes = make_job(description="We offer visa sponsorship and relocation assistance.")
    no = make_job(description="Unable to provide visa sponsorship. Must have the right to work in the UK.")
    no2 = make_job(description="No visa sponsorship is available.")
    assert extract_signals(yes, profile).sponsorship and not extract_signals(yes, profile).requires_work_auth
    s = extract_signals(no, profile)
    assert s.requires_work_auth and not s.sponsorship
    s2 = extract_signals(no2, profile)
    assert s2.requires_work_auth and not s2.sponsorship  # "visa sponsorship" inside a negation must not count


def test_score_ordering(profile):
    sponsored = evaluate(make_job(description="React TypeScript. We offer visa sponsorship."), profile)
    blocked_auth = evaluate(make_job(description="React TypeScript. No visa sponsorship."), profile)
    remote = evaluate(make_job(location="Remote - Worldwide", workplace_type="remote", description="React"), profile)
    intern = evaluate(make_job(title="Software Engineering Intern", description="React"), profile)
    assert sponsored.score > blocked_auth.score
    assert remote.keep and intern.signals.early_career
    assert all(0 <= d.score <= 100 for d in (sponsored, blocked_auth, remote, intern))


def test_experience_floor_is_parsed_and_penalised(profile):
    assert extract_signals(make_job(description="5+ years of experience"), profile).min_years == 5
    assert extract_signals(make_job(description="3-5 years of experience"), profile).min_years == 3
    assert extract_signals(make_job(description="no number here"), profile).min_years is None
    base = "React TypeScript JavaScript Node.js. "
    junior = evaluate(make_job(description=base + "2+ years experience"), profile)
    senior = evaluate(make_job(description=base + "8+ years experience"), profile)
    assert junior.score > senior.score


@pytest.mark.parametrize(
    "title,ok",
    [
        # a number 3-5 right after the role noun is a seniority level ("Software Engineer 3" is a mid/senior grade)
        ("Software Engineer 3, Identity", False),
        ("Software Engineer 3 , Cloud Payments", False),
        ("Site Reliability Engineer 4", False),
        ("Software Development Engineer 5", False),
        ("Frontend Developer 3", False),
        ("Software Engineer III", False),
        # levels 1-2 are fine
        ("Software Engineer 2", True),
        # a digit that is not a level must not reject the job (regressions: the old bare "3"/"4"/"5" rule hit all of these)
        ("Web3 Frontend Engineer", True),
        ("Software Engineer, Web 3", True),
        ("Web 3 Frontend Engineer", True),
        ("Software Engineer Intern (3 month placement)", True),
        ("Software Engineer, Platform 3.0", True),
        ("Software Engineer, Team 4", True),
        # company-specific "L" grades are NOT decided here: at Google L3 is the entry level we want. The judge decides.
        ("Software Engineer (L3)", True),
    ],
)
def test_numbered_levels(profile, title, ok):
    assert check_title(title, profile)[0] is ok


@pytest.mark.parametrize(
    "text,years",
    [
        # an age requirement is not an experience requirement (Amazon's boilerplate: it cost its early-career roles -20)
        ("Basic qualifications: - Are 18 years of age or older - Bachelor's degree", None),
        ("You must be at least 18 years old", None),
        ("Applicants must be 18+ years of age", None),
        ("Candidates should be 18 years or older", None),
        # real experience asks still count, including next to an age line
        ("Are 18 years of age or older. 3+ years of experience building web apps", 3),
        ("5 years of professional experience", 5),
        ("2 years' experience with React", 2),
    ],
)
def test_an_age_requirement_is_not_years_of_experience(profile, text, years):
    assert extract_signals(make_job(description=text), profile).min_years == years


@pytest.mark.parametrize(
    "title,ok",
    [
        # Salesforce writes its levels as letters: AMTS < MTS < SMTS (senior) < LMTS (lead) < PMTS (principal)
        ("Software Engineering LMTS", False),
        ("Software Engineering SMTS - Platform", False),
        ("Software Engineering PMTS", False),
        ("Software Engineering AMTS", True),
        ("Software Engineering MTS", True),
        ("Software Engineer, Database Systems - Database.com", True),
    ],
)
def test_vendor_level_codes(profile, title, ok):
    assert check_title(title, profile)[0] is ok


def test_us_onsite_is_dropped_with_reason(profile):
    d = evaluate(make_job(location="New York, NY"), profile)
    assert not d.keep and d.bucket == "ONSITE_BLOCKED" and "New York" in d.reason
