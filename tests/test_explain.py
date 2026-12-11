import json

from jobagent.config import Settings
from jobagent.explain import explain_job, find_jobs
from jobagent.filters import evaluate, prelim_score, score_breakdown
from jobagent.judge import JudgeOutcome, JudgeResult, effective_eligibility, score_from, score_parts
from jobagent.store import Store
from conftest import make_job


def settings(tmp_path):
    return Settings("", "", tmp_path / "x.db", 75, 40, 7, 30, 4)


def stored(profile, job):
    s = Store(":memory:")
    s.upsert_jobs([job], lambda j: evaluate(j, profile))
    return s, s.db.execute("SELECT * FROM jobs").fetchone()


def test_score_breakdown_always_sums_to_the_score(profile):
    for job in (
        make_job(title="Frontend Engineer", description="React TypeScript. We offer visa sponsorship. 6+ years of experience."),
        make_job(title="Software Engineering Intern", description="No visa sponsorship. React"),
        make_job(title="Software Engineer", location="Remote - Worldwide", workplace_type="remote"),
    ):
        d = evaluate(job, profile)
        parts = score_breakdown(job, d.bucket, d.signals, profile)
        assert max(0, min(100, sum(p for _, p in parts))) == d.score == prelim_score(job, d.bucket, d.signals, profile)


def test_judge_score_parts_sum_to_the_judge_score():
    res = JudgeResult(eligibility="SPONSORED_RELOCATION", eligibility_evidence="visa", stack_fit=7, seniority_fit=9,
                      early_career_programme=True, red_flags=[], summary="s")
    assert sum(p for _, p in score_parts(res, "SPONSORED_RELOCATION")) == score_from(res, "SPONSORED_RELOCATION") == 92   # 50 + 7*2 + 9*2 + 10


def test_explain_walks_every_stage_for_a_kept_job(profile, tmp_path):
    job = make_job(title="Software Engineering Intern", location="London, United Kingdom",
                   description="React and TypeScript. We offer visa sponsorship.")
    _, row = stored(profile, job)
    text = explain_job(row, profile, settings(tmp_path))
    for marker in ("STAGE 1", "STAGE 2", "STAGE 3", "STAGE 4", "STAGE 5", "software engineering", "RELOCATE_CANDIDATE",
                   "early-career role", "not judged", "INSTANT ALERT"):
        assert marker in text, marker
    assert f"= {evaluate(job, profile).score}" in text          # the printed total is the real score


def test_explain_shows_why_a_job_was_rejected(profile, tmp_path):
    _, row = stored(profile, make_job(title="Senior Software Engineer"))
    text = explain_job(row, profile, settings(tmp_path))
    assert "too senior?" in text and "REJECT" in text and "REJECTED: seniority above target" in text
    assert "never notified" in text


def test_explain_flags_a_verdict_that_predates_the_current_guard(profile, tmp_path):
    """The live case that motivated this: a stored 'SPONSORED_RELOCATION' whose quote is only a preference."""
    job = make_job(title="Software Engineer, New Grad", location="Singapore, Singapore",
                   description="Palantir is particularly interested in applicants who have a current right to work in Singapore")
    s, row = stored(profile, job)
    res = JudgeResult(eligibility="SPONSORED_RELOCATION",
                      eligibility_evidence="particularly interested in applicants who have a current right to work in Singapore",
                      stack_fit=5, seniority_fit=10, early_career_programme=True, red_flags=[], summary="New grad role.")
    old = {"result": res.model_dump(), "evidence_verified": True, "model": "m", "usage": {"input": 1, "output": 1}}  # no 'downgrade' key
    s.apply_judgement(row["key"], judge_json=json.dumps(old), model="m", score=score_from(res, "SPONSORED_RELOCATION"))
    row = s.db.execute("SELECT * FROM jobs").fetchone()
    text = explain_job(row, profile, settings(tmp_path))
    assert "stale verdict" in text and "RELOCATION_UNSPECIFIED" in text and "would be downgraded" in text


def test_find_jobs_matches_every_word_across_company_and_title(profile):
    s = Store(":memory:")
    for i, (company, title) in enumerate([("Palantir", "Software Engineer, New Grad"), ("Stripe", "Software Engineer, Intern")]):
        s.upsert_jobs([make_job(title=title, company=company, external_id=str(i))], lambda j: evaluate(j, profile))
    assert [r["company"] for r in find_jobs(s.db, "palantir new grad", 5)] == ["Palantir"]
    assert [r["company"] for r in find_jobs(s.db, "software engineer", 5)] and len(find_jobs(s.db, "software engineer", 5)) == 2
    assert find_jobs(s.db, "singapore", 5) == []                 # location is not searched: documented limit


def test_find_jobs_matches_whole_words_and_can_filter_by_status(profile):
    """Regression: 'senior' must not find 'seniority' (the title rules use whole words, and the tool must agree)."""
    s = Store(":memory:")
    jobs = [make_job(title="Linux Software Engineer (multiple roles and seniority levels)", external_id="1"),
            make_job(title="Senior Software Engineer", external_id="2")]
    s.upsert_jobs(jobs, lambda j: evaluate(j, profile))
    assert [r["title"] for r in find_jobs(s.db, "senior software engineer", 5)] == ["Senior Software Engineer"]
    assert len(find_jobs(s.db, "software engineer", 5)) == 2
    assert [r["status"] for r in find_jobs(s.db, "software engineer", 5, status="rejected")] == ["rejected"]
