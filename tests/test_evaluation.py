import asyncio

from jobagent import judge as judge_module
from jobagent.evaluation import (
    Confusion, EvalRow, Label, build_report, collect, format_report, has_filled_labels, judge_view, load_rows,
    pred_pipeline, pred_rules, read_labels, sample_rows, save_rows, sweep_table, write_labels_csv,
)
from jobagent.judge import JudgeOutcome, JudgeResult, effective_eligibility, score_from, verify_evidence
from jobagent.store import Store
from conftest import make_job


def test_confusion_metrics_hand_computed():
    c = Confusion()
    for predicted, actual in [(True, True), (True, True), (True, False), (False, True), (False, False), (False, False)]:
        c.add(predicted, actual)
    assert (c.tp, c.fp, c.fn, c.tn) == (2, 1, 1, 2)
    assert c.precision == 2 / 3 and c.recall == 2 / 3 and c.accuracy == 4 / 6 and c.notified == 3
    assert Confusion().precision is None and Confusion().accuracy is None      # no division by zero


def _store_with_jobs(profile):
    from jobagent.filters import evaluate
    store = Store(":memory:")
    jobs = [
        make_job(title="Frontend Engineer", external_id="a1", company="A", description="React TypeScript Next.js. We offer visa sponsorship."),
        make_job(title="Software Engineer Intern", external_id="a2", company="A", description="React"),
        make_job(title="Full Stack Engineer", external_id="b1", company="B", description="React TypeScript JavaScript Node.js"),
        make_job(title="Software Engineer", external_id="c1", company="C", location="New York, NY"),      # rejected: location
        make_job(title="Senior Software Engineer", external_id="c2", company="C"),                         # rejected: seniority (not plausible)
    ]
    store.upsert_jobs(jobs, lambda j: evaluate(j, profile))
    return store


def test_sampling_mixes_matched_and_plausible_rejections_and_skips_obvious_rejections(profile, tmp_path):
    store = _store_with_jobs(profile)
    rows = store.db.execute("SELECT * FROM jobs").fetchall()
    matched = [r for r in rows if r["status"] == "matched"]
    rejected = [r for r in rows if r["status"] == "rejected"]
    chosen = sample_rows(matched, rejected, n=4)
    titles = {r["title"] for r in chosen}
    assert len(chosen) == 4 and "Software Engineer" in titles                      # the location-rejected one is included
    assert "Senior Software Engineer" not in titles                                  # seniority rejections are not interesting
    assert sample_rows(matched, rejected, n=4) == chosen                              # deterministic for a given seed

    out = tmp_path / "labels.csv"
    assert not has_filled_labels(out)
    write_labels_csv(chosen, out)
    text = out.read_text(encoding="utf-8-sig")
    assert "want_alert" in text and "rejected: location" in text and "matched" in text
    assert not has_filled_labels(out)                                                 # blank template is safe to overwrite


def test_read_labels_ignores_blank_and_invalid_rows_and_detects_filled_files(tmp_path):
    path = tmp_path / "l.csv"
    path.write_text(
        "key,company,title,location,url,rule_decision,want_alert,eligible,notes\n"
        "k1,A,t,l,u,matched,Y,y,\nk2,A,t,l,u,matched,,,\nk3,A,t,l,u,matched,N,U,\nk4,A,t,l,u,matched,maybe,n,\nk5,A,t,l,u,matched,x,,\n",
        encoding="utf-8")
    labels = read_labels(path)
    assert [(lb.key, lb.want, lb.eligible) for lb in labels] == [("k1", "y", "y"), ("k3", "n", "u"), ("k4", "m", "n")]
    assert has_filled_labels(path)                                                    # must never be silently overwritten


def test_job_round_trips_through_the_store_so_rules_can_rerun_offline(profile):
    from jobagent.filters import evaluate
    store = Store(":memory:")
    job = make_job(title="Frontend Engineer", external_id="x", location="Seattle; Canada", workplace_type="remote",
                   extra={"early_career": "1"})
    store.upsert_jobs([job], lambda j: evaluate(j, profile))
    back = Store.job_from_row(store.db.execute("SELECT * FROM jobs").fetchone())
    assert back.workplace_type == "remote" and back.extra == {"early_career": "1"} and back.key == job.key
    assert evaluate(back, profile).bucket == evaluate(job, profile).bucket == "REMOTE_COUNTRY_RESTRICTED"


class ScriptedJudge:
    model = "claude-haiku-5-5"

    def __init__(self, verdicts):
        self.verdicts = verdicts           # title -> (eligibility, evidence, stack, seniority) or an Exception

    async def judge(self, *, title, company, location, description):
        v = self.verdicts[title]
        if isinstance(v, Exception):
            raise v
        elig, evidence, stack, sen = v
        res = JudgeResult(eligibility=elig, eligibility_evidence=evidence, stack_fit=stack, seniority_fit=sen,
                          early_career_programme=False, red_flags=[], summary=f"{title} summary")
        verified = bool(evidence) and verify_evidence(evidence, description, title)
        eff = effective_eligibility(res, verified)
        return JudgeOutcome(res, verified, eff, score_from(res, eff), self.model, 1000, 100, False)


def _collected(profile):
    store = _store_with_jobs(profile)
    by_key = {r["title"]: r for r in store.db.execute("SELECT * FROM jobs")}
    rows_by_key = {r["key"]: r for r in by_key.values()}
    k = lambda t: by_key[t]["key"]  # noqa: E731
    labels = [
        Label(k("Frontend Engineer"), "y", "y"),            # judge agrees
        Label(k("Software Engineer Intern"), "n", "n"),     # judge wrongly lets it through (false alert)
        Label(k("Full Stack Engineer"), "y", "y"),          # judge wrongly BLOCKS a role the user could apply to
        Label(k("Software Engineer"), "m", ""),             # 'maybe' is skipped
    ]
    judge = ScriptedJudge({
        "Frontend Engineer": ("SPONSORED_RELOCATION", "visa sponsorship", 9, 9),
        "Software Engineer Intern": ("REMOTE_OPEN", "", 9, 9),   # empty evidence -> demoted to UNCLEAR
        "Full Stack Engineer": ("BLOCKED", "React TypeScript JavaScript", 9, 9),   # real quote, wrong call
    })
    return asyncio.run(collect(rows_by_key, labels, judge, profile))


def test_collect_reruns_rules_with_current_code_and_skips_maybe(profile):
    rows = _collected(profile)
    assert [r.title for r in sorted(rows, key=lambda r: r.title)] == ["Frontend Engineer", "Full Stack Engineer", "Software Engineer Intern"]
    assert all(r.rule_keep for r in rows) and all(r.judge is not None for r in rows)


def test_report_compares_rules_judge_and_pipeline(profile):
    rows = _collected(profile)
    rep = build_report(rows, rule_min=40, judge_min=40)
    assert rep.n_labeled == 3
    assert (rep.pipeline.tp, rep.pipeline.fp, rep.pipeline.fn) == (1, 1, 1)
    assert len(rep.false_blocks) == 1 and "Full Stack Engineer" in rep.false_blocks[0]
    assert rep.input_tokens == 3000 and rep.est_cost_usd is not None and rep.est_cost_usd < 0.01
    # All three verdicts make an eligibility claim; two quotes occur in the posting, the intern's empty quote does not.
    assert (rep.claims_needing_evidence, rep.claims_verified) == (3, 2)
    text = format_report(rep, rule_min=40, judge_min=40)
    assert "rules -> judge" in text and "false blocks" in text and "MISSED" in text and "FALSE ALERT" in text


def test_saved_facts_can_be_rescored_with_new_weights_without_the_api(profile, tmp_path, monkeypatch):
    rows = _collected(profile)
    path = tmp_path / "run.json"
    save_rows(rows, path)
    loaded = load_rows(path)
    assert [r.judge for r in loaded] == [r.judge for r in rows]                  # facts survive the round trip

    intern = next(r for r in loaded if r.title == "Software Engineer Intern")
    before = judge_view(intern)[1]
    old_points = judge_module._ELIGIBILITY_POINTS["UNCLEAR"]
    monkeypatch.setitem(judge_module._ELIGIBILITY_POINTS, "UNCLEAR", 0)           # change a weight, no new model call
    after = judge_view(intern)[1]
    assert old_points > 0 and after == before - old_points

    table = sweep_table(loaded, rule_min=40, thresholds=range(20, 81, 20))
    assert "Cutoff sweep" in table and table.count("\n") == 5


def test_judge_failure_falls_back_to_rules_in_the_pipeline_column(profile):
    row = EvalRow("k", "A", "Frontend Engineer", actual=True, eligible_label="", rule_keep=True, rule_score=60,
                  early_bypass=False, judge=None, judge_error="RuntimeError: timeout")
    assert pred_pipeline(row, rule_t=40, judge_t=90) is True and pred_rules(row, 40)
    rep = build_report([row], rule_min=40, judge_min=40)
    assert rep.judge_errors == 1 and rep.pipeline.tp == 1 and rep.judge_only.notified == 0


def test_early_career_bypass_survives_a_low_judge_score():
    res = JudgeResult(eligibility="UNCLEAR", eligibility_evidence="", stack_fit=0, seniority_fit=0,
                      early_career_programme=False, red_flags=[], summary="s")
    row = EvalRow("k", "A", "Intern", actual=True, eligible_label="y", rule_keep=True, rule_score=30, early_bypass=True,
                  judge={"result": res.model_dump(), "evidence_verified": False, "usage": {"input": 1, "output": 1}, "model": "m"})
    assert judge_view(row)[1] < 40 and pred_pipeline(row, 40, 40)                 # still alerts, as the live router does
