"""AWS Lambda entry point: ONE pipeline cycle per invocation, with the SQLite database kept in S3.

Flow per invocation (every ~30 minutes, triggered by EventBridge Scheduler):
    secrets from SSM  ->  pull database from S3  ->  run_once()  ->  push database back to S3

Why this shape (DESIGN.md D20):
- The pipeline is a short batch job, so Lambda bills ~1 minute per 30 instead of an always-on server.
- SQLite is a file, so state lives in S3 and is copied in and out around the run. That is safe ONLY while there is a
  single writer. The function is deployed with reserved concurrency 1, and `push` also checks that nobody else changed
  the object since we pulled it. A second writer (a web UI, a webhook) would need a real database instead.
- Secrets come from SSM Parameter Store, never from the deployment package or the template.
- A failure to deliver notifications raises AFTER the state is saved, so the Lambda "Errors" alarm fires and the next
  scheduled run retries the still-unmarked jobs.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any

from .config import load_companies, load_profile, load_settings
from .runner import configure_logging, run_once
from .store import Store

log = logging.getLogger("jobagent")

# Only these parameter names are copied into the environment, so a stray parameter can never change behaviour.
ALLOWED_SECRETS = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "ANTHROPIC_API_KEY")
_NOT_FOUND = {"404", "NoSuchKey", "NotFound"}


class StateConflict(RuntimeError):
    """The database object in S3 changed while this run was in progress; we refuse to overwrite it."""


def _error_code(exc: Exception) -> str:
    return str(getattr(exc, "response", {}).get("Error", {}).get("Code", ""))


class S3State:
    """The database file as an S3 object, with an optimistic-concurrency check on write."""

    def __init__(self, s3: Any, bucket: str, key: str, local: Path):
        self.s3, self.bucket, self.key, self.local = s3, bucket, key, Path(local)
        self.etag: str | None = None

    def pull(self) -> bool:
        """Download the database to the local path. Returns False (and leaves no file) on the very first run."""
        self.local.parent.mkdir(parents=True, exist_ok=True)
        self.local.unlink(missing_ok=True)   # /tmp can survive between warm invocations; S3 is the source of truth
        try:
            resp = self.s3.get_object(Bucket=self.bucket, Key=self.key)   # one call => etag and bytes agree
        except Exception as exc:  # noqa: BLE001
            if _error_code(exc) in _NOT_FOUND:
                self.etag = None
                log.info("No state in s3://%s/%s yet: starting a fresh database.", self.bucket, self.key)
                return False
            if _error_code(exc) in ("AccessDenied", "403"):
                # S3 answers 403 (not 404) for a missing key when the role lacks s3:ListBucket on the bucket.
                raise PermissionError(
                    f"Access denied reading s3://{self.bucket}/{self.key}. If the object does not exist yet, the role is "
                    "probably missing s3:ListBucket on the bucket (without it S3 hides the difference); otherwise check "
                    "s3:GetObject."
                ) from exc
            raise
        self.etag = resp["ETag"]
        self.local.write_bytes(resp["Body"].read())
        log.info("Pulled state: %.1f MB", self.local.stat().st_size / 1_048_576)
        return True

    def push(self) -> None:
        try:
            current = self.s3.head_object(Bucket=self.bucket, Key=self.key)["ETag"]
        except Exception as exc:  # noqa: BLE001
            if _error_code(exc) not in _NOT_FOUND:
                raise
            current = None
        if current != self.etag:
            raise StateConflict(
                f"s3://{self.bucket}/{self.key} changed during the run (was {self.etag}, now {current}); not overwriting."
            )
        data = self.local.read_bytes()
        self.s3.put_object(Bucket=self.bucket, Key=self.key, Body=data, ContentType="application/x-sqlite3")
        log.info("Pushed state: %.1f MB", len(data) / 1_048_576)


def load_secrets(ssm: Any, prefix: str) -> dict[str, str]:
    """Read /prefix/NAME parameters (decrypted) and return the allow-listed ones as {NAME: value}."""
    found: dict[str, str] = {}
    token: str | None = None
    while True:
        kwargs: dict[str, Any] = {"Path": prefix, "WithDecryption": True}
        if token:
            kwargs["NextToken"] = token
        resp = ssm.get_parameters_by_path(**kwargs)
        for param in resp.get("Parameters", []):
            name = param["Name"].rsplit("/", 1)[-1].upper()
            if name in ALLOWED_SECRETS:
                found[name] = param["Value"]
        token = resp.get("NextToken")
        if not token:
            return found


def run_lambda(event: dict, *, s3: Any, ssm: Any, environ: dict[str, str] | None = None) -> dict:
    """The whole invocation with injectable AWS clients (so it is testable without AWS)."""
    environ = os.environ if environ is None else environ
    configure_logging()
    environ.update(load_secrets(ssm, environ["SSM_PREFIX"]))

    config_dir = Path(environ.get("CONFIG_DIR") or Path(__file__).resolve().parent.parent)
    settings = load_settings(None, environ)   # never a .env file: values come only from this environment mapping
    profile = load_profile(config_dir / "profile.yaml")
    companies = load_companies(config_dir / "companies.yaml")

    state = S3State(s3, environ["STATE_BUCKET"], environ.get("STATE_KEY", "jobagent.db"), settings.db_path)
    state.pull()                       # if this raises there is nothing to save, so we must not push
    store = Store(settings.db_path, keep_rejected_descriptions=settings.store_rejected_descriptions)
    try:
        report = asyncio.run(run_once(settings, profile, companies, store))
    finally:
        store.close()
        state.push()                   # even after a crash: alerts may already have gone out and been recorded

    summary = {
        "fetched": report.fetched, "new": report.new, "new_matched": report.new_matched, "closed": report.closed,
        "judged": report.judged, "judge_blocked": report.judge_blocked, "judge_failed": report.judge_failed,
        "alerts": report.alerts_sent, "digests": report.digest_sent, "baseline": report.baseline,
        "source_failures": len(report.failures), "notify_errors": len(report.notify_errors),
        "taps": report.taps, "feedback_error": report.feedback_error,
    }
    log.info("cycle summary %s", json.dumps(summary))
    if report.notify_errors:
        raise RuntimeError(f"{len(report.notify_errors)} notification(s) failed; state saved, will retry next run")
    return summary


def handler(event: dict, context: Any) -> dict:
    """Lambda entry point (template.yaml: Handler jobagent.aws_handler.handler)."""
    import boto3   # provided by the Lambda runtime; deliberately not bundled or listed as a dependency

    return run_lambda(event, s3=boto3.client("s3"), ssm=boto3.client("ssm"))
