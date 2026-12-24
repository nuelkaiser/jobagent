"""Free, deterministic first pass: role, seniority, where-can-I-work, and cheap signals.

Everything here is a pre-filter. It should only drop jobs it is confident about and pass
anything ambiguous on, because the LLM judge (later) is the real decision-maker.
"""
from __future__ import annotations

import re
from functools import lru_cache

from .config import Profile
from .models import Bucket, Decision, Job, Signals


@lru_cache(maxsize=None)
def _compile(terms: tuple[str, ...]) -> re.Pattern[str]:
    alts = "|".join(re.escape(t.lower()) for t in sorted(set(terms), key=len, reverse=True))
    return re.compile(rf"(?<![a-z0-9])(?:{alts})(?![a-z0-9])")


def has(text: str, terms: list[str] | tuple[str, ...]) -> bool:
    """Whole-word, case-insensitive match of any term ('intern' must not hit 'international')."""
    return bool(terms) and _compile(tuple(terms)).search(text.lower()) is not None


def count_hits(text: str, terms: list[str]) -> int:
    return sum(1 for t in terms if has(text, [t]))


_NO_SPONSOR = re.compile(
    r"""(?ix)
    \bno\s+(?:visa\s+|immigration\s+)?sponsorship
    | (?:unable|not\ able|cannot|can't|can\ not|won't|will\ not|do\ not|don't|does\ not|doesn't)
        \s+(?:to\s+)?(?:offer\s+|provide\s+)?(?:visa\s+|immigration\s+|work\s+)?sponsor
    | not\s+(?:currently\s+)?(?:offering|providing)\s+(?:visa\s+|immigration\s+)?sponsorship
    | without\s+(?:the\s+need\s+for\s+)?(?:visa\s+|employer\s+|immigration\s+)?sponsorship
    | must\s+(?:already\s+)?(?:be|have|hold)\s+(?:the\s+)?(?:legally\s+|currently\s+)?
        (?:authori[sz]ed|eligible|entitled|permitted|right)\s+to\s+work
    | (?:right|authori[sz]ation|eligibility)\s+to\s+work\s+in\s+(?:the\s+)?
        (?:uk|united\ kingdom|canada|singapore|germany|eu|netherlands|u\.?s\.?|united\ states)
    """
)

_SPONSOR = re.compile(
    r"""(?ix)
    visa\s+sponsorship
    | relocation\s+(?:assistance|support|package|bonus|allowance|benefits?|provided|available)
    | (?:we|company|employer)\s+(?:can\s+|will\s+|do\s+|does\s+)?(?:offer\s+|provide\s+)?
        (?:visa\s+|immigration\s+|work\s+permit\s+)?sponsor
    | sponsor(?:s|ing)?\s+(?:your\s+)?(?:work\s+)?visa
    | skilled\s+worker\s+visa | blue\s+card | global\s+talent | visa\s+support
    | work\s+permit\s+(?:support|assistance)
    """
)


# "5+ years", "3-5 years", "7 yrs". The smallest figure is the real floor ("3-5 years" asks for 3).
# "18 years of age" / "18 years old" / "18 years or older" is an age rule, not an experience ask (Amazon lists it first).
_YEARS = re.compile(
    r"(?i)\b(\d{1,2})\s*\+?\s*(?:-|–|to)?\s*(?:\d{1,2}\s*)?\+?\s*(?:years|yrs)\b(?!\s+(?:of\s+age|old|or\s+older)\b)"
)


def extract_signals(job: Job, profile: Profile) -> Signals:
    text = f"{job.title}\n{job.description_text}"
    no_sponsor = bool(_NO_SPONSOR.search(text))
    # Strip "no sponsorship" phrases first so they cannot count as offering it.
    sponsor = bool(_SPONSOR.search(_NO_SPONSOR.sub(" ", text)))
    years = [int(m) for m in _YEARS.findall(text)]
    return Signals(
        sponsorship=sponsor,
        requires_work_auth=no_sponsor,
        early_career=has(job.title, profile.early_career_terms) or job.extra.get("early_career") == "1",
        min_years=min(years) if years else None,
    )


def check_title(title: str, profile: Profile) -> tuple[bool, str]:
    if has(title, profile.seniority_exclude):
        return False, "seniority above target"
    if has(title, profile.title_exclude):
        return False, "non-SWE title"
    if has(title, profile.off_stack_terms) and not has(title, profile.on_stack_terms):
        return False, "off-stack language in title"
    if not has(title, profile.title_include):
        return False, "title not a software role"
    return True, ""


def classify_location(job: Job, profile: Profile) -> tuple[Bucket, str]:
    loc = job.location_raw.lower().strip()
    remote = job.workplace_type == "remote" or has(loc, ["remote"])
    in_target = has(loc, profile.target_locations)
    in_africa = has(loc, profile.africa_terms)
    open_remote = has(loc, profile.open_remote_terms)
    in_us = has(loc, profile.us_terms)
    other_country = has(loc, profile.blocked_countries)

    if in_africa:
        return ("REMOTE_REGION_OK" if remote else "RELOCATE_CANDIDATE"), ""
    if in_target:
        # "Remote, Canada" means residents of Canada, not "from anywhere": labeled data showed 0 of 5 such
        # roles were applicable from Nigeria. Kept (a posting may offer sponsorship) but ranked lower.
        return ("REMOTE_COUNTRY_RESTRICTED" if remote else "RELOCATE_CANDIDATE"), ""
    if open_remote:
        return "REMOTE_GLOBAL", ""
    if remote:
        if in_us or other_country:
            return "REMOTE_REGION_BLOCKED", f"remote but restricted to a region we are not in: '{job.location_raw}'"
        return "REMOTE_UNSPECIFIED", ""
    if not loc or _only_vague(loc, profile.generic_locations):
        return "UNCLEAR", ""
    return "ONSITE_BLOCKED", f"location '{job.location_raw}' is not a target"


def _only_vague(loc: str, generic_terms: list[str]) -> bool:
    """True if nothing but vague words ("hybrid", "multiple locations", "n/a") is left in the location.
    "Hybrid - San Francisco" is NOT vague: it names a place, and that place decides."""
    rest = _compile(tuple(t.lower() for t in generic_terms)).sub(" ", loc)
    return not re.search(r"[a-z]", rest)


_BUCKET_BONUS: dict[str, int] = {
    "REMOTE_GLOBAL": 12,
    "REMOTE_REGION_OK": 10,
    "REMOTE_COUNTRY_RESTRICTED": -8,
    "RELOCATE_CANDIDATE": 0,
    "REMOTE_UNSPECIFIED": -2,
    "UNCLEAR": -5,
}
_FOCUS_TITLE = ["frontend", "front-end", "front end", "full stack", "full-stack", "fullstack", "product engineer"]


def matching_terms(text: str, terms: list[str]) -> list[str]:
    """Which of these terms occur in the text (whole-word). Used to explain decisions."""
    return [t for t in terms if has(text, [t])]


def score_breakdown(job: Job, bucket: Bucket, sig: Signals, profile: Profile) -> list[tuple[str, int]]:
    """The rule score as (reason, points) lines. The score is their sum, clamped to 0-100, so the explanation can
    never disagree with the number. Untuned heuristic; thresholds live in .env."""
    text = f"{job.title}\n{job.description_text[:6000]}"
    hits = matching_terms(text, profile.stack_terms)
    parts: list[tuple[str, int]] = [
        ("base", 40),
        (f"stack terms found x4, max 24 ({', '.join(hits) or 'none'})", min(len(hits) * 4, 24)),
    ]
    if has(job.title, _FOCUS_TITLE):
        parts.append(("frontend / full-stack / product title", 8))
    if sig.early_career:
        parts.append(("early-career role", 10))
    if sig.sponsorship:
        parts.append(("posting mentions visa sponsorship / relocation help", 12))
    if sig.requires_work_auth and bucket == "RELOCATE_CANDIDATE" and not sig.sponsorship:
        parts.append(("requires existing work authorization and offers no sponsorship", -20))
    if sig.min_years is not None and sig.min_years >= 5:
        parts.append((f"asks for {sig.min_years}+ years of experience", -10 if sig.min_years == 5 else -20))
    if _BUCKET_BONUS.get(bucket, 0):
        parts.append((f"location bucket {bucket}", _BUCKET_BONUS[bucket]))
    return parts


def prelim_score(job: Job, bucket: Bucket, sig: Signals, profile: Profile) -> int:
    return max(0, min(100, sum(points for _, points in score_breakdown(job, bucket, sig, profile))))


# Early-career roles in these buckets alert instantly regardless of score (see cycle.is_alert).
EARLY_CAREER_ALERT_BUCKETS = {"RELOCATE_CANDIDATE", "REMOTE_REGION_OK", "REMOTE_GLOBAL"}


def passes_precheck(job: Job, profile: Profile) -> bool:
    """Title + location only (no description). Decides whether a detail request is worth making."""
    if not check_title(job.title, profile)[0]:
        return False
    return classify_location(job, profile)[0] not in ("ONSITE_BLOCKED", "REMOTE_REGION_BLOCKED")


def evaluate(job: Job, profile: Profile) -> Decision:
    ok, reason = check_title(job.title, profile)
    if not ok:
        return Decision(keep=False, reason=reason)
    bucket, reason = classify_location(job, profile)
    if bucket in ("ONSITE_BLOCKED", "REMOTE_REGION_BLOCKED"):
        return Decision(keep=False, bucket=bucket, reason=reason)
    sig = extract_signals(job, profile)
    return Decision(keep=True, bucket=bucket, signals=sig, score=prelim_score(job, bucket, sig, profile))
