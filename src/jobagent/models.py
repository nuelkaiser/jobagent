"""Core data shapes shared by every module."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

Ats = Literal[
    "greenhouse", "lever", "ashby",              # simple public JSON boards
    "workday", "oracle", "goldman", "barclays", "avature",  # bank-style career sites
    "amazon",                                    # custom JSON feed (amazon.jobs)
]

# What the rule-based classifier thinks about where the job can be done from.
Bucket = Literal[
    "REMOTE_GLOBAL",        # remote, worldwide/EMEA/global wording
    "REMOTE_REGION_OK",     # remote, and the region explicitly includes Nigeria/Africa
    "REMOTE_COUNTRY_RESTRICTED",  # remote but tied to a target country ("Remote, Canada"): means residents of it
    "REMOTE_UNSPECIFIED",   # says "remote" with no region; the description must decide
    "RELOCATE_CANDIDATE",   # onsite/hybrid in a target country; sponsorship decides
    "UNCLEAR",              # location missing or vague
    "REMOTE_REGION_BLOCKED",
    "ONSITE_BLOCKED",
]


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


class CompanyEntry(BaseModel):
    name: str
    ats: Ats
    slug: str
    tier: str = "B"
    notes: str = ""
    params: dict[str, Any] = Field(default_factory=dict)   # per-platform settings (host, site, country ids...)

    @property
    def key(self) -> str:
        return f"{self.ats}:{self.slug}"


class Job(BaseModel):
    """One posting, normalized from any source."""

    source: Ats
    board: str                      # ATS slug, e.g. "gitlab"
    external_id: str
    company: str                    # display name, not the slug
    title: str
    url: str
    location_raw: str = ""
    description_text: str = ""
    posted_at: datetime | None = None
    workplace_type: str = ""        # "remote" | "hybrid" | "onsite" when the ATS says so, else ""
    # Transient hints between fetch and hydrate (detail path, early-career tag...). Never persisted.
    extra: dict[str, str] = Field(default_factory=dict)

    @property
    def key(self) -> str:
        return f"{self.source}:{self.board}:{self.external_id}"

    @property
    def fingerprint(self) -> str:
        """Same role posted twice (two boards, re-listed) hashes the same."""
        raw = "|".join((_norm(self.company), _norm(self.title), _norm(self.location_raw)))
        return hashlib.sha1(raw.encode(), usedforsecurity=False).hexdigest()[:16]   # a dedupe key, not a security hash


class Signals(BaseModel):
    """Cheap regex flags; the LLM judge will confirm or overturn them."""

    sponsorship: bool = False        # posting offers visa sponsorship / relocation help
    requires_work_auth: bool = False  # posting demands existing right to work / no sponsorship
    early_career: bool = False
    min_years: int | None = None     # smallest "N years" figure in the posting (rough experience ask)


class Decision(BaseModel):
    keep: bool
    bucket: Bucket | None = None
    reason: str = ""
    signals: Signals = Field(default_factory=Signals)
    score: int = 0
