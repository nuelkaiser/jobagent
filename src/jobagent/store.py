"""SQLite persistence: every posting ever seen, what we decided, and what we told you."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from .models import Decision, Job

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    key            TEXT PRIMARY KEY,
    source         TEXT NOT NULL,
    board          TEXT NOT NULL,
    company        TEXT NOT NULL,
    title          TEXT NOT NULL,
    url            TEXT NOT NULL,
    location_raw   TEXT NOT NULL,
    description    TEXT NOT NULL,
    fingerprint    TEXT NOT NULL,
    posted_at      TEXT,
    first_seen_at  TEXT NOT NULL,
    last_seen_at   TEXT NOT NULL,
    closed_at      TEXT,
    status         TEXT NOT NULL,          -- matched | rejected
    reject_reason  TEXT NOT NULL DEFAULT '',
    bucket         TEXT,
    score          INTEGER NOT NULL DEFAULT 0,
    signals_json   TEXT NOT NULL DEFAULT '{}',
    notified_at    TEXT,
    notify_kind    TEXT,                   -- alert | digest | baseline | duplicate
    judge_json     TEXT,                   -- NULL = not judged yet; {"error": ...} = judge failed for this job
    judge_model    TEXT,
    judged_at      TEXT,
    workplace_type TEXT NOT NULL DEFAULT '',   -- kept so the rules can be re-run offline on stored jobs
    extra_json     TEXT NOT NULL DEFAULT '{}',
    label          TEXT,                   -- what you told the bot: applied | skipped (NULL = nothing)
    labeled_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_fp ON jobs(fingerprint);
CREATE INDEX IF NOT EXISTS idx_jobs_pending ON jobs(status, notified_at, closed_at);

CREATE TABLE IF NOT EXISTS sources (
    key                  TEXT PRIMARY KEY,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_error           TEXT NOT NULL DEFAULT '',
    last_ok_at           TEXT,
    alerted              INTEGER NOT NULL DEFAULT 0,
    last_attempt_at      TEXT
);

CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str | Path, *, keep_rejected_descriptions: bool = True):
        # Rejected jobs are ~98% of rows and ~98% of the bytes (their descriptions). Nothing reads those descriptions
        # in production, so the Lambda deployment drops them to keep the database it copies to/from S3 small.
        self.keep_rejected_descriptions = keep_rejected_descriptions
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self._add_missing_columns()

    def _add_missing_columns(self) -> None:
        """CREATE TABLE IF NOT EXISTS never alters an existing table, so databases created before a column
        existed get it added here. Keep this list in step with SCHEMA."""
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(jobs)")}
        for col in (
            "judge_json TEXT", "judge_model TEXT", "judged_at TEXT",
            "workplace_type TEXT NOT NULL DEFAULT ''", "extra_json TEXT NOT NULL DEFAULT '{}'",
            "label TEXT", "labeled_at TEXT",
        ):
            if col.split()[0] not in have:
                self.db.execute(f"ALTER TABLE jobs ADD COLUMN {col}")
        have_src = {r["name"] for r in self.db.execute("PRAGMA table_info(sources)")}
        if "last_attempt_at" not in have_src:
            self.db.execute("ALTER TABLE sources ADD COLUMN last_attempt_at TEXT")
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    # ---- jobs ---------------------------------------------------------------------------

    def upsert_jobs(self, jobs: list[Job], decide: Callable[[Job], Decision]) -> list[Job]:
        """Insert unseen jobs (calling `decide` only for those); refresh last_seen on known ones.
        Returns the new ones."""
        ts = now_iso()
        new: list[Job] = []
        with self.db:
            for job in jobs:
                exists = self.db.execute("SELECT 1 FROM jobs WHERE key = ?", (job.key,)).fetchone()
                if exists:
                    self.db.execute(
                        "UPDATE jobs SET last_seen_at = ?, closed_at = NULL WHERE key = ?", (ts, job.key)
                    )
                    continue
                d = decide(job)
                description = job.description_text if (d.keep or self.keep_rejected_descriptions) else ""
                self.db.execute(
                    """INSERT INTO jobs (key, source, board, company, title, url, location_raw, description,
                           fingerprint, posted_at, first_seen_at, last_seen_at, status, reject_reason,
                           bucket, score, signals_json, workplace_type, extra_json)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        job.key, job.source, job.board, job.company, job.title, job.url, job.location_raw,
                        description, job.fingerprint,
                        job.posted_at.isoformat() if job.posted_at else None, ts, ts,
                        "matched" if d.keep else "rejected", d.reason, d.bucket, d.score,
                        d.signals.model_dump_json(), job.workplace_type, json.dumps(job.extra),
                    ),
                )
                new.append(job)
        return new

    def known_keys(self, keys: list[str]) -> set[str]:
        """Which of these job keys we have stored already (SQLite caps bound variables, so chunk)."""
        known: set[str] = set()
        for i in range(0, len(keys), 500):
            chunk = keys[i : i + 500]
            marks = ",".join("?" * len(chunk))
            rows = self.db.execute(f"SELECT key FROM jobs WHERE key IN ({marks})", chunk).fetchall()
            known.update(r["key"] for r in rows)
        return known

    def close_missing(self, source: str, board: str, seen_keys: set[str]) -> int:
        """Mark open jobs of this board that vanished from the latest fetch as closed."""
        ts = now_iso()
        rows = self.db.execute(
            "SELECT key FROM jobs WHERE source = ? AND board = ? AND closed_at IS NULL", (source, board)
        ).fetchall()
        gone = [r["key"] for r in rows if r["key"] not in seen_keys]
        with self.db:
            self.db.executemany("UPDATE jobs SET closed_at = ? WHERE key = ?", [(ts, k) for k in gone])
        return len(gone)

    def pending(self, min_score: int = 0) -> list[sqlite3.Row]:
        """Matched, still-open, not yet notified, best first. `id` is the row number: short enough for a Telegram
        button (callback data is capped at 64 bytes, a job key is not)."""
        return self.db.execute(
            """SELECT rowid AS id, * FROM jobs
               WHERE status = 'matched' AND notified_at IS NULL AND closed_at IS NULL AND score >= ?
               ORDER BY score DESC, first_seen_at DESC""",
            (min_score,),
        ).fetchall()

    def unjudged(self, limit: int) -> list[sqlite3.Row]:
        """Matched, open jobs the judge has not seen yet. Jobs you have not been told about come first (a verdict
        can still change what you are sent), then best rule-score first, so a cap spends tokens where they matter
        most; the rest are picked up next cycle. Already-announced jobs are still judged, to complete the record."""
        return self.db.execute(
            """SELECT * FROM jobs
               WHERE status = 'matched' AND judge_json IS NULL AND closed_at IS NULL
               ORDER BY (notified_at IS NULL) DESC, score DESC, first_seen_at DESC LIMIT ?""",
            (limit,),
        ).fetchall()

    def judged_since(self, since: str) -> int:
        """How many verdicts (including recorded refusals, which also cost a call) were stored at or after `since`."""
        return self.db.execute("SELECT COUNT(*) FROM jobs WHERE judged_at >= ?", (since,)).fetchone()[0]

    def apply_judgement(
        self, key: str, *, judge_json: str, model: str, score: int | None = None,
        reject_reason: str | None = None,
    ) -> None:
        """Record a verdict. `score` replaces the rule score; `reject_reason` turns the job into a rejection
        (kept in the table, with the reason, so the decision stays auditable)."""
        sets, args = ["judge_json = ?", "judge_model = ?", "judged_at = ?"], [judge_json, model, now_iso()]
        if score is not None:
            sets.append("score = ?")
            args.append(score)
        if reject_reason is not None:
            sets += ["status = 'rejected'", "reject_reason = ?"]
            args.append(reject_reason)
        with self.db:
            self.db.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE key = ?", (*args, key))

    def fingerprint_notified(self, fingerprint: str, since: str) -> bool:
        """Were you told about this role (same company, title and place) at or after `since` (an ISO UTC time)?

        Older notifications do not count: a bank re-posts a programme every season under a new id with the same
        title, and that is a new opening. Copies that were silently dropped as duplicates do not count either, so
        suppressing a copy never extends the window."""
        return self.db.execute(
            "SELECT 1 FROM jobs WHERE fingerprint = ? AND notified_at >= ? AND notify_kind != 'duplicate' LIMIT 1",
            (fingerprint, since),
        ).fetchone() is not None

    def notified_counts_since(self, since: str) -> dict[str, int]:
        """How many times each company has been sent to you (instant alerts + digest items) since `since`.
        Baseline and silently-suppressed duplicates do not count: you were not actually told about those."""
        rows = self.db.execute(
            """SELECT company, COUNT(*) AS n FROM jobs
               WHERE notified_at >= ? AND notify_kind IN ('alert', 'digest') GROUP BY company""",
            (since,),
        ).fetchall()
        return {r["company"]: r["n"] for r in rows}

    def mark_notified(self, keys: list[str], kind: str) -> None:
        ts = now_iso()
        with self.db:
            self.db.executemany(
                "UPDATE jobs SET notified_at = ?, notify_kind = ? WHERE key = ?", [(ts, kind, k) for k in keys]
            )

    LABELS = ("applied", "skipped")

    def set_label(self, job_id: int, label: str | None) -> sqlite3.Row | None:
        """Record what you did with a job (None undoes it). Returns the job, or None when the id is unknown.
        Setting the same label twice is harmless, so a tap that is processed twice changes nothing."""
        if label is not None and label not in self.LABELS:
            raise ValueError(f"unknown label {label!r}")
        job = self.db.execute("SELECT rowid AS id, * FROM jobs WHERE rowid = ?", (job_id,)).fetchone()
        if job is None:
            return None
        with self.db:
            self.db.execute(
                "UPDATE jobs SET label = ?, labeled_at = ? WHERE rowid = ?",
                (label, now_iso() if label else None, job_id),
            )
        return job

    def count_board(self, source: str, board: str) -> int:
        return self.db.execute(
            "SELECT COUNT(*) FROM jobs WHERE source = ? AND board = ?", (source, board)
        ).fetchone()[0]

    def stats(self) -> dict[str, int]:
        q = lambda sql: self.db.execute(sql).fetchone()[0]  # noqa: E731
        return {
            "jobs_total": q("SELECT COUNT(*) FROM jobs"),
            "matched": q("SELECT COUNT(*) FROM jobs WHERE status = 'matched'"),
            "matched_open": q("SELECT COUNT(*) FROM jobs WHERE status = 'matched' AND closed_at IS NULL"),
            "notified": q("SELECT COUNT(*) FROM jobs WHERE notified_at IS NOT NULL"),
            "pending": q(
                "SELECT COUNT(*) FROM jobs WHERE status='matched' AND notified_at IS NULL AND closed_at IS NULL"
            ),
        }

    @staticmethod
    def job_from_row(row: sqlite3.Row) -> Job:
        """Rebuild the Job the rules saw, so decisions can be re-run offline with the current rules."""
        return Job(
            source=row["source"], board=row["board"], external_id=row["key"].split(":", 2)[2],
            company=row["company"], title=row["title"], url=row["url"], location_raw=row["location_raw"],
            description_text=row["description"], workplace_type=row["workplace_type"] or "",
            extra=json.loads(row["extra_json"] or "{}"),
        )

    @staticmethod
    def signals_of(row: sqlite3.Row) -> dict:
        return json.loads(row["signals_json"])

    # ---- source health --------------------------------------------------------------------

    def record_ok(self, key: str) -> None:
        ts = now_iso()
        with self.db:
            self.db.execute(
                """INSERT INTO sources (key, consecutive_failures, last_error, last_ok_at, alerted, last_attempt_at)
                   VALUES (?, 0, '', ?, 0, ?)
                   ON CONFLICT(key) DO UPDATE SET consecutive_failures = 0, last_error = '',
                       last_ok_at = excluded.last_ok_at, alerted = 0, last_attempt_at = excluded.last_attempt_at""",
                (key, ts, ts),
            )

    def attempted_within(self, key: str, minutes: float, now: datetime | None = None) -> bool:
        """Was this source tried (successfully or not) less than `minutes` ago? Used to poll polite sources less
        often than the schedule ticks, and to avoid retrying a rate-limited source on every cycle."""
        row = self.db.execute("SELECT last_attempt_at FROM sources WHERE key = ?", (key,)).fetchone()
        if not row or not row["last_attempt_at"]:
            return False
        age = (now or datetime.now(timezone.utc)) - datetime.fromisoformat(row["last_attempt_at"])
        return age.total_seconds() < minutes * 60

    def record_failure(self, key: str, error: str) -> int:
        with self.db:
            self.db.execute(
                """INSERT INTO sources (key, consecutive_failures, last_error, last_attempt_at) VALUES (?, 1, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET consecutive_failures = consecutive_failures + 1,
                       last_error = excluded.last_error, last_attempt_at = excluded.last_attempt_at""",
                (key, error[:300], now_iso()),
            )
        return self.db.execute("SELECT consecutive_failures FROM sources WHERE key = ?", (key,)).fetchone()[0]

    def failing_unalerted(self, threshold: int) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM sources WHERE consecutive_failures >= ? AND alerted = 0", (threshold,)
        ).fetchall()

    def mark_alerted(self, keys: list[str]) -> None:
        with self.db:
            self.db.executemany("UPDATE sources SET alerted = 1 WHERE key = ?", [(k,) for k in keys])

    # ---- meta ----------------------------------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        row = self.db.execute("SELECT v FROM meta WHERE k = ?", (key,)).fetchone()
        return row["v"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO meta (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v", (key, value)
            )
