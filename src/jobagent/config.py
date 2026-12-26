"""Settings (from .env) and the two YAML files you edit: profile.yaml, companies.yaml."""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel

from .models import CompanyEntry


class Profile(BaseModel):
    name: str
    based_in: str
    years_experience: float
    education: str = ""
    summary: str = ""
    title_include: list[str]
    title_exclude: list[str]
    seniority_exclude: list[str]
    off_stack_terms: list[str] = []
    on_stack_terms: list[str] = []
    early_career_terms: list[str]
    stack_terms: list[str]
    target_locations: list[str]
    africa_terms: list[str]
    open_remote_terms: list[str]
    us_terms: list[str]
    blocked_countries: list[str]
    generic_locations: list[str]


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str = field(repr=False)   # secrets are hidden from repr so they never reach logs or tracebacks
    telegram_chat_id: str
    db_path: Path
    alert_min_score: int
    digest_min_score: int
    digest_hour_utc: int
    baseline_digest_size: int
    fetch_concurrency: int
    anthropic_api_key: str = field(default="", repr=False)
    judge_model: str = "claude-haiku-5-5"
    judge_max_per_cycle: int = 300
    judge_max_per_day: int = 50   # about $0.03 a day at ~$0.0006 a job: a $1/month ceiling however many jobs arrive
    judge_switch: bool = True   # JUDGE_ENABLED=false turns the judge off even when a key exists
    store_rejected_descriptions: bool = True   # false on Lambda: keeps the S3-synced database small
    duplicate_window_days: int = 90   # a role you were told about this recently is a duplicate; older = a new opening
    digest_max_items: int = 25   # the daily digest carries the best N; the rest wait for tomorrow (0 = no cap)
    company_max_per_digest: int = 3   # at most N jobs from one company in a digest (0 = no limit)
    company_max_per_week: int = 5   # at most N notifications (alerts + digest) per company in 7 days (0 = no limit)

    @property
    def telegram_configured(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)

    @property
    def judge_enabled(self) -> bool:
        return bool(self.anthropic_api_key) and self.judge_switch


def load_settings(env_file: str | Path | None = ".env", environ: Mapping[str, str] | None = None) -> Settings:
    """Build Settings from a mapping. By default that is the process environment after loading `env_file`.

    Pass `environ` explicitly (the Lambda handler and the tests do) to read from exactly that mapping and
    never from a .env file or the real process environment."""
    if environ is None:
        if env_file is not None:
            load_dotenv(env_file)
        environ = os.environ
    get = environ.get
    return Settings(
        telegram_bot_token=get("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=get("TELEGRAM_CHAT_ID", "").strip(),
        db_path=Path(get("DB_PATH", "data/jobagent.db")),
        alert_min_score=int(get("ALERT_MIN_SCORE", "75")),
        digest_min_score=int(get("DIGEST_MIN_SCORE", "55")),
        digest_hour_utc=int(get("DIGEST_HOUR_UTC", "7")),
        baseline_digest_size=int(get("BASELINE_DIGEST_SIZE", "30")),
        fetch_concurrency=int(get("FETCH_CONCURRENCY", "8")),
        anthropic_api_key=get("ANTHROPIC_API_KEY", "").strip(),
        judge_model=get("JUDGE_MODEL", "claude-haiku-5-5").strip(),
        judge_max_per_cycle=int(get("JUDGE_MAX_PER_CYCLE", "300")),
        judge_max_per_day=int(get("JUDGE_MAX_PER_DAY", "50")),
        judge_switch=get("JUDGE_ENABLED", "true").strip().lower() != "false",
        store_rejected_descriptions=get("STORE_REJECTED_DESCRIPTIONS", "true").strip().lower() != "false",
        duplicate_window_days=int(get("DUPLICATE_WINDOW_DAYS", "90")),
        digest_max_items=int(get("DIGEST_MAX_ITEMS", "25")),
        company_max_per_digest=int(get("DIGEST_MAX_PER_COMPANY", "3")),
        company_max_per_week=int(get("COMPANY_MAX_PER_WEEK", "5")),
    )


def load_profile(path: str | Path = "profile.yaml") -> Profile:
    with open(path, encoding="utf-8") as fh:
        return Profile.model_validate(yaml.safe_load(fh))


def load_companies(path: str | Path = "companies.yaml") -> list[CompanyEntry]:
    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    return [CompanyEntry.model_validate(c) for c in data["companies"]]
