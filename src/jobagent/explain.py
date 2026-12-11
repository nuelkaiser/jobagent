"""`jobagent explain`: follow ONE job through every stage and show why each decision came out the way it did.

This is a study and debugging tool. It re-runs the rules with the current code on the stored job, so it also shows
whether a stored decision is stale. Read it next to the code it narrates:
    title gate      -> filters.check_title
    location bucket -> filters.classify_location
    rule score      -> filters.score_breakdown
    judge verdict   -> judge.Judge.judge, judge.claim_downgrade, judge.score_parts
    routing         -> cycle.is_alert and the digest rule in cycle._send_alerts_and_digest
"""
from __future__ import annotations

import json
import re
import sqlite3

from .config import Profile, Settings
from .cycle import is_alert
from .filters import (
    EARLY_CAREER_ALERT_BUCKETS, check_title, classify_location, evaluate, extract_signals, has, matching_terms,
    score_breakdown,
)
from .judge import JudgeResult, claim_downgrade, effective_eligibility, score_from, score_parts
from .store import Store


def _list(terms: list[str]) -> str:
    return ", ".join(terms) if terms else "-"


def _title_section(job, profile: Profile) -> list[str]:
    t = job.title
    s, x = matching_terms(t, profile.seniority_exclude), matching_terms(t, profile.title_exclude)
    off, on = matching_terms(t, profile.off_stack_terms), matching_terms(t, profile.on_stack_terms)
    inc = matching_terms(t, profile.title_include)
    ok, reason = check_title(t, profile)
    lines = ["STAGE 1  TITLE GATE   (filters.check_title: the first rule that fires decides)",
             f"  1. too senior?        matches {_list(s)}  -> {'REJECT' if s else 'pass'}"]
    if not s:
        lines.append(f"  2. non-SWE title?     matches {_list(x)}  -> {'REJECT' if x else 'pass'}")
    if not s and not x:
        lines.append(f"  3. off-stack language? names {_list(off)}; also names our stack {_list(on)}  -> "
                     f"{'REJECT' if off and not on else 'pass'}")
    if not (s or x or (off and not on)):
        lines.append(f"  4. software title?    matches {_list(inc)}  -> {'pass' if inc else 'REJECT'}")
    lines.append(f"  => {'KEPT' if ok else 'REJECTED: ' + reason}")
    return lines


def _location_section(job, profile: Profile) -> list[str]:
    loc = job.location_raw.lower().strip()
    remote = job.workplace_type == "remote" or has(loc, ["remote"])
    bucket, reason = classify_location(job, profile)
    return [
        "STAGE 2  LOCATION   (filters.classify_location: Africa, then target country, then open-remote, then remote, then vague)",
        f"  location text: {job.location_raw!r}   workplace type from the site: {job.workplace_type or '(not given)'}",
        f"  remote={remote}  names Africa={has(loc, profile.africa_terms)}  names a target country={has(loc, profile.target_locations)}  "
        f"open-remote wording={has(loc, profile.open_remote_terms)}  US={has(loc, profile.us_terms)}  "
        f"other country={has(loc, profile.blocked_countries)}",
        f"  => bucket {bucket}" + (f"   ({reason})" if reason else ""),
    ]


def _routing_section(row: sqlite3.Row, settings: Settings) -> list[str]:
    sig = json.loads(row["signals_json"] or "{}")
    score = row["score"]
    early = bool(sig.get("early_career")) and row["bucket"] in EARLY_CAREER_ALERT_BUCKETS
    lines = [
        "STAGE 5  ROUTING   (cycle.is_alert, then the daily-digest rule)",
        f"  score used for routing: {score}   (alert cutoff {settings.alert_min_score}, digest cutoff {settings.digest_min_score})",
        f"  instant alert if score >= {settings.alert_min_score} ({score >= settings.alert_min_score}) "
        f"OR early-career in a workable bucket ({early})   -> {'INSTANT ALERT' if is_alert(row, settings.alert_min_score) else 'not an alert'}",
        f"  daily digest if score >= {settings.digest_min_score} ({score >= settings.digest_min_score})",
    ]
    if row["status"] == "rejected":
        lines.append(f"  => never notified: status 'rejected' ({row['reject_reason']})")
    else:
        lines.append(f"  => what actually happened: notified as {row['notify_kind'] or '(not yet)'}"
                     + (f" at {row['notified_at']}" if row["notified_at"] else ""))
    return lines


def explain_job(row: sqlite3.Row, profile: Profile, settings: Settings) -> str:
    job = Store.job_from_row(row)
    out: list[str] = ["=" * 100,
                      f"{job.company} | {job.title}",
                      f"  {job.url}",
                      f"  stored: status={row['status']} bucket={row['bucket']} score={row['score']} first seen {row['first_seen_at']}",
                      ""]
    out += _title_section(job, profile) + [""] + _location_section(job, profile) + [""]

    decision = evaluate(job, profile)
    out.append("STAGE 3  SIGNALS AND RULE SCORE   (filters.extract_signals, filters.score_breakdown)")
    if not decision.keep:
        out.append(f"  rules reject this job now ({decision.reason}), so there is no rule score.")
    else:
        sig = extract_signals(job, profile)
        out.append(f"  signals: sponsorship mentioned={sig.sponsorship}  requires existing work auth={sig.requires_work_auth}  "
                   f"early career={sig.early_career}  years asked={sig.min_years}")
        parts = score_breakdown(job, decision.bucket, sig, profile)
        for label, pts in parts:
            out.append(f"    {pts:+4d}  {label}")
        out.append(f"    ----  total {sum(p for _, p in parts)} -> clamped to 0-100 = {decision.score}")
        if row["status"] != "rejected" and decision.score != row["score"] and not row["judge_json"]:
            out.append(f"  note: stored score is {row['score']} but today's rules give {decision.score}: the stored decision is stale.")
    out.append("")

    out.append("STAGE 4  LLM JUDGE   (judge.Judge.judge)")
    raw = row["judge_json"] or ""
    if not raw.startswith('{"result"'):
        out.append("  not judged" + (f" (judge error: {raw})" if raw else " (the rules rejected it, or the judge was off/paused)"))
    else:
        j = json.loads(raw)
        res = JudgeResult(**j["result"])
        stored_down = j.get("downgrade")                           # what the code decided when it was judged
        today_down = claim_downgrade(res, profile, job.location_raw)   # what today's code decides about the same facts
        eff = effective_eligibility(res, j["evidence_verified"], stored_down)
        eff_today = effective_eligibility(res, j["evidence_verified"], today_down)
        out += [
            f"  model said: {res.eligibility}   quote: {res.eligibility_evidence!r}",
            f"  quote found verbatim in the posting? {j['evidence_verified']}",
            f"  does the quote actually support the verdict? (claim_downgrade, today's code): {today_down is None}"
            + ("" if today_down is None else f"  -> would be downgraded to {today_down}"),
            f"  eligibility used when judged: {eff}",
            f"  stack fit {res.stack_fit}/10, seniority fit {res.seniority_fit}/10, early-career programme: {res.early_career_programme}",
            f"  red flags: {res.red_flags or 'none'}",
            f"  summary: {res.summary}",
            "  judge score (judge.score_parts):",
        ]
        parts = score_parts(res, eff)
        out += [f"    {pts:+4d}  {label}" for label, pts in parts]
        out.append(f"    ----  total {sum(p for _, p in parts)}  (stored score: {row['score']}, model: {j['model']}, "
                   f"{j['usage']['input']} in / {j['usage']['output']} out tokens)")
        if eff_today != eff:
            out.append(f"  NOTE: stale verdict. It was judged before the current guard existed. With today's code the "
                       f"eligibility would be {eff_today} and the score {score_from(res, eff_today)} (not {row['score']}).")
    out.append("")
    out += _routing_section(row, settings)
    return "\n".join(out)


def find_jobs(db: sqlite3.Connection, query: str, limit: int, *, status: str | None = None) -> list[sqlite3.Row]:
    """Jobs whose company+title contain every WHOLE word of the query (case-insensitive); matched jobs first.

    `status` ('matched' or 'rejected') restricts the search. SQL LIKE is a substring match, so it is only used to
    narrow the candidates: "senior" would also hit "seniority". The filter below is whole-word, like the rules."""
    words = query.lower().split()
    where = " AND ".join("lower(company || ' ' || title) LIKE ?" for _ in words) or "1=1"
    args: list = [f"%{w}%" for w in words]
    if status:
        where += " AND status = ?"
        args.append(status)
    rows = db.execute(f"SELECT * FROM jobs WHERE {where} ORDER BY (status = 'matched') DESC, score DESC", args).fetchall()
    patterns = [re.compile(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])") for w in words]
    hits = [r for r in rows if all(p.search(f"{r['company']} {r['title']}".lower()) for p in patterns)]
    return hits[:limit]
