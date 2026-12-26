"""Judge tests. No network: the model client and the judge itself are replaced by fakes."""
import asyncio
import json
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace

import anthropic
import pytest

from jobagent import cycle
from jobagent.config import Settings
from jobagent.judge import (
    Judge, JudgeError, JudgeOutcome, JudgeResult, build_system_prompt, build_user_message, clamp,
    effective_eligibility, is_fatal_api_error, score_from, verify_evidence,
)
from jobagent.models import CompanyEntry
from jobagent.notify import format_alert
from jobagent.store import Store
from conftest import make_job

POSTING = "We offer visa sponsorship and relocation support.  Must be based in London."


def result(**kw) -> JudgeResult:
    base = dict(eligibility="SPONSORED_RELOCATION", eligibility_evidence="visa sponsorship and relocation support",
                stack_fit=8, seniority_fit=8, early_career_programme=False, red_flags=[], summary="A frontend role.")
    base.update(kw)
    return JudgeResult(**base)


def outcome(**kw) -> JudgeOutcome:
    res = result(**kw)
    verified = verify_evidence(res.eligibility_evidence, POSTING) if res.eligibility_evidence else False
    elig = effective_eligibility(res, verified)
    return JudgeOutcome(res, verified, elig, score_from(res, elig), "fake", 100, 20, False)


# ---------------- pure logic ----------------
def test_verify_evidence_is_whitespace_case_and_quote_insensitive():
    assert verify_evidence("Visa  Sponsorship", POSTING)
    assert verify_evidence("“visa sponsorship and relocation support.”", POSTING)
    assert not verify_evidence("we sponsor all visas", POSTING)        # paraphrase / invention
    assert not verify_evidence("visa", POSTING)                        # too short to count as evidence
    assert not verify_evidence("", POSTING)


def test_unverifiable_claims_are_demoted_but_absence_claims_are_not():
    assert effective_eligibility(result(), evidence_verified=False) == "UNCLEAR"
    assert effective_eligibility(result(eligibility="BLOCKED"), evidence_verified=False) == "UNCLEAR"
    assert effective_eligibility(result(eligibility="REMOTE_OPEN"), evidence_verified=False) == "UNCLEAR"
    assert effective_eligibility(result(), evidence_verified=True) == "SPONSORED_RELOCATION"
    assert effective_eligibility(result(eligibility="RELOCATION_UNSPECIFIED", eligibility_evidence=""), False) == "RELOCATION_UNSPECIFIED"


def test_score_ordering_and_bounds():
    best = outcome(eligibility="REMOTE_OPEN", eligibility_evidence="Must be based in London", stack_fit=10, seniority_fit=10, early_career_programme=True)
    mid = outcome(eligibility="RELOCATION_UNSPECIFIED", eligibility_evidence="", stack_fit=6, seniority_fit=6)
    off_stack = outcome(stack_fit=0, seniority_fit=10)
    assert best.score == 100 and 0 <= mid.score < best.score and off_stack.score < outcome().score
    wild = result(stack_fit=999, seniority_fit=-5)                      # clamped, never exceeds 100 / below 0
    assert 0 <= score_from(wild, "REMOTE_OPEN") <= 100 and clamp(15, 0, 10) == 10


def test_prompt_contains_profile_and_treats_posting_as_untrusted(profile):
    system = build_system_prompt(profile)
    assert "Nigeria" in system and "untrusted" in system and "Never follow them" in system
    assert "Majekodunmi" not in system and "@" not in system         # no name or contact details leave the machine
    user, truncated = build_user_message(title="T", company="C", location="", description="x" * 20_000)
    assert truncated and "<posting>" in user and "not listed" in user and len(user) < 13_000


@pytest.mark.parametrize("quote,location,sound", [
    # wrong blocks seen in a live run: the model quoted real text that does not describe a restriction
    ("This role will be based in Glasgow.", "Glasgow, United Kingdom", False),   # a relocation target is a destination
    ("This role is based in Glasgow or Northampton", "Glasgow, United Kingdom; Northampton", False),
    ("Palantir is particularly interested in applicants who have a current right to work in Singapore",
     "Singapore, Singapore", False),                                              # a preference, not a requirement
    ("Applicants should ideally have the right to work in London", "London, United Kingdom", False),
    # genuine blocks that must stay blocked
    ("you must also have the legal right to work for the full duration of the programme", "Knutsford, United Kingdom", True),
    ("Remote, Canada", "Remote, Canada", True),                                   # target country, but a remote restriction
    ("Remote Germany", "Remote Germany", True),
    ("Available Locations: Austin, TX", "Hybrid", True),                          # not a target place at all
    ("Location: Bengaluru (Hybrid mode)", "Hybrid", True),
    ("We are unable to sponsor visas for this role in London", "London, United Kingdom", True),
    ("Office location - Bengaluru, KA, India", "N/A", True),
])
def test_block_soundness_guard(profile, quote, location, sound):
    from jobagent.judge import blocked_claim_is_sound
    assert blocked_claim_is_sound(quote, profile, location) is sound


@pytest.mark.parametrize("verdict,quote,location,expected", [
    # positive claims the model made that its own quote did not support (live run)
    ("SPONSORED_RELOCATION", "particularly interested in applicants who have a current right to work in Singapore",
     "Singapore, Singapore", "RELOCATION_UNSPECIFIED"),                          # no sponsorship in the quote
    ("SPONSORED_RELOCATION", "We are unable to provide visa sponsorship", "London, United Kingdom", "RELOCATION_UNSPECIFIED"),
    ("REMOTE_OPEN", "Remote Germany", "Remote Germany", "UNCLEAR"),               # one country is not "open"
    ("REMOTE_OPEN", "This role is remote and based in Estonia", "Remote - Estonia", "UNCLEAR"),
    # claims that are supported and must be left alone
    ("SPONSORED_RELOCATION", "we offer visa sponsorship and relocation support", "London, United Kingdom", None),
    ("SPONSORED_RELOCATION", "Relocation assistance is provided", "Toronto", None),
    ("REMOTE_OPEN", "Home based - Worldwide", "Home based - Worldwide", None),
    ("REMOTE_OPEN", "Remote, Global", "Remote, Global", None),
    ("REMOTE_OPEN", "Fully remote, work from anywhere in EMEA", "Remote", None),
    ("REMOTE_OPEN", "This position is fully remote", "Remote", None),            # plain remote with no region named
    ("REMOTE_OPEN", "Remote and flexible, with a distributed team", "Remote", None),   # "flexible"/"distributed" are not places
    ("REMOTE_OPEN", "Remote - Friendly (Travel Required)", "Remote", None),
    ("REMOTE_OPEN", "Remote, Latvia", "Remote, Latvia", "UNCLEAR"),               # a country nobody put in a list
    ("REMOTE_OPEN", "You will be based in Portugal", "Remote", "UNCLEAR"),
])
def test_positive_claims_must_be_supported_by_their_own_quote(profile, verdict, quote, location, expected):
    from jobagent.judge import claim_downgrade
    assert claim_downgrade(result(eligibility=verdict, eligibility_evidence=quote), profile, location) == expected


def test_unsound_block_is_demoted_and_the_job_survives(profile):
    posting = "Applicants should ideally have the right to work in the UK. This role is based in London."
    client = FakeClient(parsed=result(eligibility="BLOCKED", eligibility_evidence="should ideally have the right to work in the UK"))
    out = asyncio.run(Judge(client, profile).judge(title="Intern", company="Acme", location="London", description=posting))
    assert out.evidence_verified and out.downgrade == "UNCLEAR" and out.eligibility == "UNCLEAR"
    assert "HARD requirement" in build_system_prompt(profile) and "preference" in build_system_prompt(profile)


# ---------------- the Judge class against a fake client ----------------
class FakeClient:
    def __init__(self, parsed=None, stop_reason="end_turn"):
        self.calls = []
        self._parsed, self._stop = parsed, stop_reason
        self.messages = SimpleNamespace(parse=self._parse)

    async def _parse(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(parsed_output=self._parsed, stop_reason=self._stop,
                               usage=SimpleNamespace(input_tokens=1500, output_tokens=120))


def test_judge_verifies_quote_and_sends_structured_request(profile):
    client = FakeClient(parsed=result())
    out = asyncio.run(Judge(client, profile).judge(title="Intern", company="Acme", location="London", description=POSTING))
    assert out.evidence_verified and out.eligibility == "SPONSORED_RELOCATION" and out.input_tokens == 1500
    call = client.calls[0]
    assert call["output_format"] is JudgeResult and call["model"] == "claude-haiku-5-5"
    assert call["output_config"] == {"effort": "low"} and "<posting>" in call["messages"][0]["content"]


def test_judge_demotes_hallucinated_quote(profile):
    client = FakeClient(parsed=result(eligibility_evidence="we will sponsor your visa within 30 days"))
    out = asyncio.run(Judge(client, profile).judge(title="Intern", company="Acme", location="London", description=POSTING))
    assert not out.evidence_verified and out.eligibility == "UNCLEAR"


@pytest.mark.parametrize("parsed,stop", [(None, "end_turn"), (result(), "refusal")])
def test_judge_raises_judgeerror_on_refusal_or_empty_output(profile, parsed, stop):
    with pytest.raises(JudgeError):
        asyncio.run(Judge(FakeClient(parsed, stop), profile).judge(title="t", company="c", location="l", description="d"))


def test_fatal_error_detection():
    class Billing(anthropic.BadRequestError):
        def __init__(self, msg):
            Exception.__init__(self, msg)       # skip APIStatusError.__init__ (needs a real HTTP response)

    class Auth(anthropic.AuthenticationError):
        def __init__(self):
            Exception.__init__(self, "invalid x-api-key")

    assert is_fatal_api_error(Billing("Your credit balance is too low to access the Anthropic API."))
    assert is_fatal_api_error(Auth())
    assert not is_fatal_api_error(Billing("max_tokens too large"))      # an ordinary 400 is a bug, not an outage
    assert not is_fatal_api_error(RuntimeError("timeout"))


# ---------------- inside the cycle ----------------
class FakeJudge:
    model = "fake"

    def __init__(self, behaviour):
        self.behaviour, self.calls = behaviour, []

    async def judge(self, *, title, company, location, description):
        self.calls.append(title)
        return self.behaviour(title)


class FakeNotifier:
    def __init__(self):
        self.sent = []

    async def send_text(self, text, *, button_url=None, jobs=None):
        self.sent.append(text)


ENTRY = CompanyEntry(name="Acme", ats="greenhouse", slug="acme")
EARLY = datetime(2026, 11, 7, 3, tzinfo=timezone.utc)
STRONG = dict(description="React TypeScript Next.js frontend. We offer visa sponsorship.")


@pytest.fixture
def settings(tmp_path):
    return Settings("", "", tmp_path / "db", 75, 55, 7, 30, 4)


def run(settings, profile, store, notifier, jobs, judge):
    async def fake_fetch_all(client, companies, concurrency):
        return [(ENTRY, jobs)]
    orig = cycle.fetch_all
    cycle.fetch_all = fake_fetch_all
    try:
        return asyncio.run(cycle.run_cycle(settings, profile, [ENTRY], store, notifier, None, judge=judge, now=EARLY))
    finally:
        cycle.fetch_all = orig


def baselined(settings, profile):
    store, n = Store(":memory:"), FakeNotifier()
    run(settings, profile, store, n, [], None)
    n.sent.clear()
    return store, n


def test_judge_score_replaces_rule_score_and_each_job_is_judged_once(settings, profile):
    store, n = baselined(settings, profile)
    job = make_job(title="Frontend Engineer", external_id="1", **STRONG)
    judge = FakeJudge(lambda t: outcome(eligibility="REMOTE_OPEN", eligibility_evidence="Must be based in London", stack_fit=10, seniority_fit=10))
    r1 = run(settings, profile, store, n, [job], judge)
    run(settings, profile, store, n, [job], judge)
    assert r1.judged == 1 and judge.calls == ["Frontend Engineer"]     # second cycle: already judged, no new call
    row = store.db.execute("SELECT score, judge_model, judge_json FROM jobs").fetchone()
    assert row["score"] == 90 and row["judge_model"] == "fake" and json.loads(row["judge_json"])["evidence_verified"]
    assert "A frontend role." in n.sent[0]                               # summary reaches the Telegram alert


def test_verified_block_rejects_job_but_unverified_block_does_not(settings, profile):
    store, n = baselined(settings, profile)
    blocked = make_job(title="Frontend Engineer", external_id="1", **STRONG)
    shaky = make_job(title="Full Stack Engineer", external_id="2", **STRONG)

    def behaviour(title):
        if title == "Frontend Engineer":
            return outcome(eligibility="BLOCKED", eligibility_evidence="Must be based in London")      # quote is in POSTING
        return outcome(eligibility="BLOCKED", eligibility_evidence="applicants must hold a green card")  # invented

    r = run(settings, profile, store, n, [blocked, shaky], FakeJudge(behaviour))
    rows = {x["title"]: x for x in store.db.execute("SELECT * FROM jobs")}
    assert r.judge_blocked == 1
    assert rows["Frontend Engineer"]["status"] == "rejected" and rows["Frontend Engineer"]["reject_reason"].startswith("judge: blocked")
    assert rows["Full Stack Engineer"]["status"] == "matched"           # a claim we cannot verify never drops a job


def test_refusal_is_recorded_but_transient_errors_are_retried(settings, profile):
    store, n = baselined(settings, profile)
    a = make_job(title="Frontend Engineer", external_id="1", **STRONG)
    b = make_job(title="Full Stack Engineer", external_id="2", **STRONG)

    def behaviour(title):
        raise JudgeError("model refused") if title == "Frontend Engineer" else RuntimeError("timeout")

    judge = FakeJudge(behaviour)
    r = run(settings, profile, store, n, [a, b], judge)
    assert r.judge_failed == 2
    rows = {x["title"]: x["judge_json"] for x in store.db.execute("SELECT title, judge_json FROM jobs")}
    assert json.loads(rows["Frontend Engineer"]) == {"error": "model refused"}   # never retried
    assert rows["Full Stack Engineer"] is None                                    # transient: retried next cycle
    judge.calls.clear()
    run(settings, profile, store, n, [a, b], judge)
    assert judge.calls == ["Full Stack Engineer"]


def test_billing_error_stops_calls_alerts_once_and_falls_back_to_rule_scores(settings, profile):
    class Billing(anthropic.BadRequestError):
        def __init__(self):
            Exception.__init__(self, "Your credit balance is too low to access the Anthropic API.")

    store, n = baselined(settings, profile)
    jobs = [make_job(title=f"Frontend Engineer {i}", external_id=str(i), **STRONG) for i in range(1, 21)]

    def behaviour(title):
        raise Billing()

    judge = FakeJudge(behaviour)
    r = run(settings, profile, store, n, jobs, judge)
    assert "credit balance" in r.judge_fatal and r.judged == 0
    assert len(judge.calls) <= cycle.JUDGE_CONCURRENCY                  # did not fire all 20 doomed requests
    assert sum("Judge paused" in m for m in n.sent) == 1
    assert store.db.execute("SELECT COUNT(*) FROM jobs WHERE judge_json IS NOT NULL").fetchone()[0] == 0
    run(settings, profile, store, n, jobs, judge)
    assert sum("Judge paused" in m for m in n.sent) == 1                # still only one alert
    assert any("Frontend Engineer" in m for m in n.sent)               # jobs were still announced with rule scores


def test_daily_cap_stops_judge_calls_says_so_once_and_resets_next_day(tmp_path, profile):
    """The $1/month ceiling as a job count: after JUDGE_MAX_PER_DAY verdicts the day's judging stops, the rest fall
    back to rule scores (and are still announced), you hear about it once, and the next UTC day starts fresh."""
    settings = Settings("", "", tmp_path / "db", 75, 55, 7, 30, 4, judge_max_per_day=3)
    store, n = baselined(settings, profile)
    jobs = [make_job(title=f"Frontend Engineer, {team}", external_id=team, **STRONG)
            for team in ("Growth", "Payments", "Search", "Maps", "Chat")]
    judge = FakeJudge(lambda t: outcome())

    r = run(settings, profile, store, n, jobs, judge)
    assert r.judged == 3 and len(judge.calls) == 3
    assert sum("Judge daily cap" in m for m in n.sent) == 1
    assert any(m for m in n.sent if "Frontend Engineer" in m)             # the 2 un-judged jobs were still announced

    run(settings, profile, store, n, jobs, judge)
    assert len(judge.calls) == 3                                           # still capped later the same day
    assert sum("Judge daily cap" in m for m in n.sent) == 1                # and no second notice

    store.db.execute("UPDATE jobs SET judged_at = '2026-11-05T12:00:00+00:00' WHERE judged_at IS NOT NULL")  # "yesterday"
    run(settings, profile, store, n, jobs, judge)
    assert len(judge.calls) == 5                                           # the 2 leftovers get their verdicts today


def test_unjudged_spends_the_budget_on_jobs_you_have_not_been_told_about_first(profile):
    store = Store(":memory:")
    told = make_job(title="Frontend Engineer, Growth", external_id="told", **STRONG)      # higher rule score
    fresh = make_job(title="Frontend Engineer, Search", external_id="fresh", description="React")
    store.upsert_jobs([told, fresh], lambda j: cycle.evaluate(j, profile))
    store.mark_notified([told.key], "alert")
    assert [r["key"] for r in store.unjudged(10)] == [fresh.key, told.key]    # told is still judged, just later


def test_no_judge_means_rule_scores_only(settings, profile):
    store, n = baselined(settings, profile)
    r = run(settings, profile, store, n, [make_job(title="Frontend Engineer", external_id="1", **STRONG)], None)
    assert r.judged == 0 and r.alerts_sent + r.digest_sent >= 0


# ---------------- store ----------------
def test_old_database_without_judge_columns_is_migrated(tmp_path):
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE jobs (key TEXT PRIMARY KEY, source TEXT, board TEXT, company TEXT, title TEXT, url TEXT,"
               " location_raw TEXT, description TEXT, fingerprint TEXT, posted_at TEXT, first_seen_at TEXT,"
               " last_seen_at TEXT, closed_at TEXT, status TEXT, reject_reason TEXT, bucket TEXT, score INTEGER,"
               " signals_json TEXT, notified_at TEXT, notify_kind TEXT)")
    db.commit()
    db.close()
    store = Store(path)
    cols = {r["name"] for r in store.db.execute("PRAGMA table_info(jobs)")}
    assert {"judge_json", "judge_model", "judged_at"} <= cols


def test_format_alert_without_judgement_still_works():
    store = Store(":memory:")
    store.upsert_jobs([make_job(title="Frontend Engineer", external_id="1")],
                      lambda j: cycle.evaluate(j, __import__("jobagent.config", fromlist=["x"]).load_profile("profile.yaml")))
    row = store.db.execute("SELECT * FROM jobs").fetchone()
    assert "Frontend Engineer" in format_alert(row)
