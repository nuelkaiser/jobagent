"""Evaluation: how good are the rules and the judge, measured against labels the candidate wrote by hand.

Workflow: `jobagent eval-sample` writes a CSV of real postings -> the candidate fills `want_alert` (y/n/m) and
`eligible` (y/n/u) -> `jobagent eval` replays the judge on those postings, SAVES the model's raw facts, and reports
agreement at every score cutoff.

Two phases on purpose:
  1. collect  (paid)  - run the rules with the CURRENT code on the stored jobs and ask the judge for facts.
  2. report   (free)  - turn saved facts into scores with the CURRENT weights and compare against the labels.
Because the model returns facts and not a score (DESIGN.md D14), phase 2 can be repeated with different weights or
cutoffs without any new API calls (`jobagent eval --reuse`).

Three predictors are compared on the same labels - rules only, judge only, and rules -> judge (what runs live) - to
answer "does the LLM stage earn its cost?".
"""
from __future__ import annotations

import csv
import json
import random
import re
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .config import Profile
from .filters import EARLY_CAREER_ALERT_BUCKETS, evaluate
from .judge import Judge, JudgeResult, effective_eligibility, score_from
from .store import Store

# $ per 1M tokens (input, output), cached 2026-10-06 from the provider's price list; for the cost *estimate* only.
PRICES: dict[str, tuple[float, float]] = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}

CSV_COLUMNS = ["key", "company", "title", "location", "url", "rule_decision", "want_alert", "eligible", "notes"]
_PLAUSIBLE_TITLE = re.compile(r"(?i)engineer|developer|intern|graduate|analyst|programme|program")


# ---------------- sampling and label files ----------------
def sample_rows(db_rows_matched: list, db_rows_rejected: list, n: int, seed: int = 7) -> list:
    """~75% rule-survivors (spread across companies), ~25% plausible-looking jobs the rules rejected, so the
    labels can also reveal what the rules wrongly drop (recall), not just what they wrongly let through."""
    rng = random.Random(seed)
    n_rejected = max(1, n // 4) if db_rows_rejected else 0
    n_matched = n - n_rejected

    by_company: dict[str, list] = defaultdict(list)
    for r in db_rows_matched:
        by_company[r["company"]].append(r)
    for rows in by_company.values():
        rng.shuffle(rows)
    chosen: list = []
    companies = sorted(by_company)
    while len(chosen) < n_matched and any(by_company.values()):
        for c in companies:
            if by_company[c] and len(chosen) < n_matched:
                chosen.append(by_company[c].pop())

    pool = [
        r for r in db_rows_rejected
        if _PLAUSIBLE_TITLE.search(r["title"]) and r["reject_reason"] not in ("seniority above target", "non-SWE title")
    ]
    rng.shuffle(pool)
    chosen.extend(pool[:n_rejected])
    rng.shuffle(chosen)
    return chosen


def write_labels_csv(rows: list, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:   # BOM so Excel shows accents correctly
        w = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
        w.writeheader()
        for r in rows:
            decision = "matched" if r["status"] == "matched" else f"rejected: {r['reject_reason']}"
            w.writerow({"key": r["key"], "company": r["company"], "title": r["title"],
                        "location": r["location_raw"], "url": r["url"], "rule_decision": decision,
                        "want_alert": "", "eligible": "", "notes": ""})


def has_filled_labels(path: Path) -> bool:
    """True if the file already contains at least one answer; used to refuse overwriting hand-made labels."""
    return path.exists() and bool(read_labels(path))


@dataclass
class Label:
    key: str
    want: str        # y | n | m(aybe)
    eligible: str    # y | n | u(nsure) | "" (not answered)


def read_labels(path: Path) -> list[Label]:
    out: list[Label] = []
    with open(path, newline="", encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            want = (row.get("want_alert") or "").strip().lower()[:1]
            if want in ("y", "n", "m"):
                out.append(Label(row["key"], want, (row.get("eligible") or "").strip().lower()[:1]))
    return out


# ---------------- phase 1: collect ----------------
@dataclass
class EvalRow:
    key: str
    company: str
    title: str
    actual: bool                 # label: want_alert == y
    eligible_label: str          # y | n | u | ""
    rule_keep: bool              # survived the rule filters (current code)
    rule_score: int
    early_bypass: bool           # live rule: early-career role in a place we can work from alerts regardless of score
    judge: dict | None = None    # raw facts: {"result": {...}, "evidence_verified": bool, "usage": {...}, "model": str}
    judge_error: str = ""


async def collect(
    rows_by_key: dict, labels: list[Label], judge: Judge, profile: Profile | None = None
) -> list[EvalRow]:
    """Run the rules (current code, when a profile is given) and the judge on every labeled posting."""
    import asyncio

    sem = asyncio.Semaphore(4)

    async def one(label: Label) -> EvalRow | None:  # noqa: C901
        row = rows_by_key.get(label.key)
        if row is None or label.want == "m":
            return None
        if profile is not None:
            d = evaluate(Store.job_from_row(row), profile)
            keep, score = d.keep, d.score
            bypass = d.keep and d.signals.early_career and d.bucket in EARLY_CAREER_ALERT_BUCKETS
        else:   # fall back to the decision stored at ingestion time
            sig = json.loads(row["signals_json"] or "{}")
            keep, score = row["status"] == "matched", row["score"]
            bypass = keep and bool(sig.get("early_career")) and row["bucket"] in EARLY_CAREER_ALERT_BUCKETS
        er = EvalRow(row["key"], row["company"], row["title"], label.want == "y", label.eligible, keep, score, bypass)
        async with sem:
            try:
                out = await judge.judge(title=row["title"], company=row["company"],
                                        location=row["location_raw"], description=row["description"])
                er.judge = {"result": out.result.model_dump(), "evidence_verified": out.evidence_verified,
                            "downgrade": out.downgrade,
                            "usage": {"input": out.input_tokens, "output": out.output_tokens}, "model": out.model}
            except Exception as exc:  # noqa: BLE001
                er.judge_error = f"{type(exc).__name__}: {exc}"[:200]
        return er

    results = await asyncio.gather(*(one(lb) for lb in labels))
    return [r for r in results if r is not None]


def save_rows(rows: list[EvalRow], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([asdict(r) for r in rows], ensure_ascii=False, indent=1), encoding="utf-8")


def load_rows(path: Path) -> list[EvalRow]:
    return [EvalRow(**d) for d in json.loads(path.read_text(encoding="utf-8"))]


# ---------------- phase 2: score and report (free, repeatable) ----------------
def judge_view(row: EvalRow) -> tuple[str, int, JudgeResult] | None:
    """(effective eligibility, score, raw facts) recomputed with the CURRENT weights, or None if the judge failed."""
    if row.judge is None:
        return None
    res = JudgeResult(**row.judge["result"])
    downgrade = row.judge.get("downgrade")
    if downgrade is None and row.judge.get("block_sound") is False and res.eligibility == "BLOCKED":
        downgrade = "UNCLEAR"          # results saved before `downgrade` existed
    eligibility = effective_eligibility(res, row.judge["evidence_verified"], downgrade)
    return eligibility, score_from(res, eligibility), res


def pred_rules(row: EvalRow, t: int) -> bool:
    return row.rule_keep and (row.rule_score >= t or row.early_bypass)


def pred_judge_only(row: EvalRow, t: int) -> bool | None:
    v = judge_view(row)
    return None if v is None else (v[0] != "BLOCKED" and v[1] >= t)


def pred_pipeline(row: EvalRow, rule_t: int, judge_t: int) -> bool:
    """What runs live: rules gate, the judge re-ranks and can veto; a judge failure falls back to the rules."""
    v = judge_view(row)
    if v is None:
        return pred_rules(row, rule_t)
    return row.rule_keep and v[0] != "BLOCKED" and (v[1] >= judge_t or row.early_bypass)


@dataclass
class Confusion:
    tp: int = 0
    fp: int = 0
    fn: int = 0
    tn: int = 0

    def add(self, predicted: bool, actual: bool) -> None:
        if predicted and actual:
            self.tp += 1
        elif predicted:
            self.fp += 1
        elif actual:
            self.fn += 1
        else:
            self.tn += 1

    @property
    def precision(self) -> float | None:
        return self.tp / (self.tp + self.fp) if self.tp + self.fp else None

    @property
    def recall(self) -> float | None:
        return self.tp / (self.tp + self.fn) if self.tp + self.fn else None

    @property
    def accuracy(self) -> float | None:
        total = self.tp + self.fp + self.fn + self.tn
        return (self.tp + self.tn) / total if total else None

    @property
    def notified(self) -> int:
        return self.tp + self.fp


@dataclass
class EvalReport:
    model: str
    n_labeled: int = 0
    judge_errors: int = 0
    rules: Confusion = field(default_factory=Confusion)
    judge_only: Confusion = field(default_factory=Confusion)
    pipeline: Confusion = field(default_factory=Confusion)
    elig_answered: int = 0
    elig_abstained: int = 0
    elig_correct: int = 0
    false_blocks: list[str] = field(default_factory=list)       # judge BLOCKED, user says they could apply
    claims_needing_evidence: int = 0
    claims_verified: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    disagreements: list[str] = field(default_factory=list)

    @property
    def est_cost_usd(self) -> float | None:
        price = PRICES.get(self.model)
        return None if not price else (self.input_tokens * price[0] + self.output_tokens * price[1]) / 1_000_000


def build_report(rows: list[EvalRow], *, rule_min: int, judge_min: int) -> EvalReport:
    model = next((r.judge["model"] for r in rows if r.judge), "n/a")
    rep = EvalReport(model=model, n_labeled=len(rows))
    for row in rows:
        rep.rules.add(pred_rules(row, rule_min), row.actual)
        rep.pipeline.add(pred_pipeline(row, rule_min, judge_min), row.actual)
        v = judge_view(row)
        if v is None:
            rep.judge_errors += 1
            continue
        eligibility, score, res = v
        rep.judge_only.add(pred_judge_only(row, judge_min), row.actual)
        rep.input_tokens += row.judge["usage"]["input"]
        rep.output_tokens += row.judge["usage"]["output"]
        if res.eligibility in ("REMOTE_OPEN", "SPONSORED_RELOCATION", "BLOCKED"):
            rep.claims_needing_evidence += 1
            rep.claims_verified += int(row.judge["evidence_verified"])
        if row.eligible_label in ("y", "n"):
            rep.elig_answered += 1
            verdict = None if eligibility in ("UNCLEAR",) else eligibility != "BLOCKED"
            if verdict is None:
                rep.elig_abstained += 1
            else:
                rep.elig_correct += int(verdict == (row.eligible_label == "y"))
                if verdict is False and row.eligible_label == "y":
                    rep.false_blocks.append(f"{row.company} | {row.title[:55]} | {res.eligibility_evidence[:90]!r}")
        if pred_pipeline(row, rule_min, judge_min) != row.actual:
            kind = "MISSED (wanted, not alerted)" if row.actual else "FALSE ALERT (alerted, not wanted)"
            rep.disagreements.append(f"{kind}: {row.company} | {row.title[:50]} | {eligibility} s={score} | {res.summary[:80]}")
    return rep


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x * 100:.0f}%"


def format_report(rep: EvalReport, *, rule_min: int, judge_min: int) -> str:
    lines = [
        f"Model: {rep.model}   labeled: {rep.n_labeled}   judge errors: {rep.judge_errors}   "
        f"cutoffs: rules>={rule_min}, judge>={judge_min}",
        "",
        f"{'predictor':<22}{'precision':>10}{'recall':>8}{'accuracy':>10}{'notified':>9}   (tp/fp/fn/tn)",
    ]
    for name, c in (("rules only", rep.rules), ("judge only", rep.judge_only), ("rules -> judge (live)", rep.pipeline)):
        lines.append(f"{name:<22}{_pct(c.precision):>10}{_pct(c.recall):>8}{_pct(c.accuracy):>10}{c.notified:>9}   ({c.tp}/{c.fp}/{c.fn}/{c.tn})")
    lines.append("")
    if rep.elig_answered:
        decided = rep.elig_answered - rep.elig_abstained
        lines.append(f"Eligibility: judge abstained on {rep.elig_abstained}/{rep.elig_answered}; correct on {rep.elig_correct}/{decided} "
                     f"decided; false blocks (said BLOCKED, you could apply): {len(rep.false_blocks)}")
        lines += [f"   ! {x}" for x in rep.false_blocks[:10]]
    if rep.claims_needing_evidence:
        lines.append(f"Evidence quotes verified in the posting: {rep.claims_verified}/{rep.claims_needing_evidence}")
    cost = rep.est_cost_usd
    if rep.input_tokens:
        lines.append(f"Tokens: {rep.input_tokens:,} in / {rep.output_tokens:,} out"
                     + (f"  ~ ${cost:.4f} for {rep.n_labeled} jobs (${cost / max(rep.n_labeled, 1) * 1000:.2f} per 1,000 jobs)" if cost is not None else ""))
    if rep.disagreements:
        lines += ["", "Disagreements with your labels (live pipeline):"] + [f"   - {d}" for d in rep.disagreements[:25]]
    lines += ["", f"Small samples are noisy: with {rep.n_labeled} labels, treat percentages as rough (+/- ~15 points)."]
    return "\n".join(lines)


def sweep_table(rows: list[EvalRow], rule_min: int, thresholds: range = range(20, 81, 10)) -> str:
    """Precision/recall at each cutoff, so the operating point is chosen from data, not guessed."""
    def cell(c: Confusion) -> str:
        return f"{_pct(c.precision):>5}/{_pct(c.recall):<5}{c.notified:>3}"

    lines = ["Cutoff sweep (precision/recall, number notified):",
             f"{'T':>4} | {'rules only (score>=T)':<22} | {'judge only (score>=T)':<22} | {'rules -> judge (judge>=T)':<26}"]
    for t in thresholds:
        r, j, p = Confusion(), Confusion(), Confusion()
        for row in rows:
            r.add(pred_rules(row, t), row.actual)
            pj = pred_judge_only(row, t)
            if pj is not None:
                j.add(pj, row.actual)
            p.add(pred_pipeline(row, rule_min, t), row.actual)
        lines.append(f"{t:>4} | {cell(r):<22} | {cell(j):<22} | {cell(p):<26}")
    return "\n".join(lines)
