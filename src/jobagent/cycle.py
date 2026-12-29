"""One polling cycle: fetch → filter → store → notify. Designed to be run repeatedly (cron/systemd)."""
from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

import httpx

from .config import Profile, Settings
from .filters import EARLY_CAREER_ALERT_BUCKETS, evaluate, passes_precheck
from .judge import Judge, JudgeError, is_fatal_api_error
from .models import CompanyEntry, Job
from .notify import Notifier, digest_chunks, format_alert
from .sources import FETCHERS, HYDRATORS
from .store import Store

log = logging.getLogger("jobagent")

FAILURE_ALERT_THRESHOLD = 3  # consecutive failed cycles before we tell you a source is down


@dataclass
class CycleReport:
    fetched: int = 0
    new: int = 0
    new_matched: int = 0
    closed: int = 0
    alerts_sent: int = 0
    digest_sent: int = 0
    baseline: bool = False
    judged: int = 0
    judge_blocked: int = 0
    judge_failed: int = 0
    judge_fatal: str = ""
    judge_capped: bool = False   # today's JUDGE_MAX_PER_DAY is used up and jobs are still waiting for a verdict
    taps: int = 0                # Applied / Not-for-me button presses recorded this cycle
    feedback_error: str = ""     # why reading the taps failed; logged, never an alarm (the taps wait for next cycle)
    failures: list[tuple[str, str]] = field(default_factory=list)
    notify_errors: list[str] = field(default_factory=list)


async def fetch_all(
    client: httpx.AsyncClient, companies: list[CompanyEntry], concurrency: int
) -> list[tuple[CompanyEntry, list[Job] | Exception]]:
    sem = asyncio.Semaphore(concurrency)

    async def one(entry: CompanyEntry) -> tuple[CompanyEntry, list[Job] | Exception]:
        async with sem:
            try:
                return entry, await FETCHERS[entry.ats](client, entry)
            except Exception as exc:  # noqa: BLE001 - one broken company must not stop the run
                return entry, exc

    return list(await asyncio.gather(*(one(c) for c in companies)))


async def hydrate_new(
    client: httpx.AsyncClient,
    entry: CompanyEntry,
    jobs: list[Job],
    store: Store,
    profile: Profile,
    concurrency: int,
) -> list[Job]:
    """Fetch full descriptions, but only for jobs that are new AND pass the free title/location checks.

    Bank career sites list jobs without descriptions and detail pages are heavy (Barclays ~560 KB),
    so hydrating everything every cycle would be wasteful and rude. A failed hydration keeps the job
    (judged on title + location alone) rather than losing it.
    """
    hydrator = HYDRATORS.get(entry.ats)
    if not hydrator:
        return jobs
    known = store.known_keys([j.key for j in jobs])
    todo = [j for j in jobs if j.key not in known and passes_precheck(j, profile)]
    if not todo:
        return jobs
    # Be gentle with one employer's servers. A site that rate-limits can lower this in companies.yaml.
    sem = asyncio.Semaphore(min(concurrency, int(entry.params.get("hydrate_concurrency", 4))))

    async def one(job: Job) -> Job:
        async with sem:
            try:
                return await hydrator(client, entry, job)
            except Exception as exc:  # noqa: BLE001
                log.warning("%s: could not load details for %r (%s)", entry.name, job.title[:50], _describe(exc))
                return job

    hydrated = {j.key: j for j in await asyncio.gather(*(one(j) for j in todo))}
    log.info("%s: loaded details for %d new candidate(s)", entry.name, len(todo))
    return [hydrated.get(j.key, j) for j in jobs]


def new_http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=30,
        follow_redirects=True,
        headers={"User-Agent": "jobagent/0.1 (personal job alerts)"},
    )


def _describe(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        host = exc.request.url.host
        text = f"HTTP {exc.response.status_code} from {host}"
        if location := exc.response.headers.get("location"):
            target = httpx.URL(location)          # may be relative ("/login"); host and path only, never a query string
            text += f" -> {target.host or host}{target.path}"
        return text
    return f"{type(exc).__name__}: {exc}"[:200]


async def ingest(
    settings: Settings,
    profile: Profile,
    companies: list[CompanyEntry],
    store: Store,
    client: httpx.AsyncClient,
    report: CycleReport,
) -> None:
    """Fetch every company that is due, hydrate new candidates, run the rule filters, and store the result.

    A company can set `min_interval_minutes` in companies.yaml: banks do not need polling every 30 minutes, and
    polling them less is kinder to their servers (one rate-limited us with an anti-bot page). The interval counts
    from the last ATTEMPT, so a failing source is not retried on every cycle either."""
    due = [c for c in companies
           if not (c.params.get("min_interval_minutes") and store.attempted_within(c.key, float(c.params["min_interval_minutes"])))]
    if len(due) < len(companies):
        log.info("skipping %d source(s) polled less often than every cycle", len(companies) - len(due))
    for entry, result in await fetch_all(client, due, settings.fetch_concurrency):
        if isinstance(result, Exception):
            n = store.record_failure(entry.key, _describe(result))
            report.failures.append((entry.name, _describe(result)))
            log.warning("%s failed (%d in a row): %s", entry.name, n, _describe(result))
            continue
        store.record_ok(entry.key)
        report.fetched += len(result)
        result = await hydrate_new(client, entry, result, store, profile, settings.fetch_concurrency)
        decided: dict[str, bool] = {}

        def decide(job: Job, _decided: dict[str, bool] = decided):
            d = evaluate(job, profile)
            _decided[job.key] = d.keep
            return d

        new = store.upsert_jobs(result, decide)
        report.new += len(new)
        report.new_matched += sum(decided.values())
        if result:  # an empty list is more likely an API hiccup than a company closing everything
            report.closed += store.close_missing(entry.ats, entry.slug, {j.key for j in result})
        log.info("%s: %d open, %d new", entry.name, len(result), len(new))


JUDGE_CONCURRENCY = 4


async def _note_daily_cap(
    settings: Settings, store: Store, notifier: Notifier, report: CycleReport, day_start: str
) -> None:
    """Say so, once per UTC day, when the day's judge budget is used up while jobs still wait for a verdict."""
    if store.judged_since(day_start) < settings.judge_max_per_day or not store.unjudged(1):
        return
    report.judge_capped = True
    today = day_start[:10]
    if store.get_meta("judge_cap_notified") == today:
        return
    try:
        await notifier.send_text(
            f"<b>Judge daily cap reached</b>\n{settings.judge_max_per_day} jobs judged today (JUDGE_MAX_PER_DAY). "
            "The rest are judged tomorrow; until then they use rule-based scores."
        )
        store.set_meta("judge_cap_notified", today)
    except Exception as exc:  # noqa: BLE001
        report.notify_errors.append(str(exc))


async def judge_pending(
    settings: Settings, store: Store, judge: Judge, notifier: Notifier, report: CycleReport,
    now: datetime | None = None,
) -> None:
    """Judge matched jobs the LLM has not seen yet (rule-survivors only, each job exactly once).

    Failure policy: a verdict never drops a job unless the model's BLOCKED claim is backed by a quote that
    really occurs in the posting. Transient errors leave the job unjudged (retried next cycle). A refusal or
    unusable output is recorded so we do not retry it forever. Billing/auth errors are fatal for the whole
    cycle: stop calling, tell the user once, and fall back to rule scores.

    Spend ceiling: at most JUDGE_MAX_PER_DAY verdicts per UTC day (counted from the stored verdicts, so it survives
    restarts), on top of the per-cycle cap. Past it, jobs keep their rule scores and are judged the next day.
    """
    day_start = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
    left = settings.judge_max_per_day - store.judged_since(day_start)
    rows = store.unjudged(min(settings.judge_max_per_cycle, max(left, 0)))
    if not rows:
        await _note_daily_cap(settings, store, notifier, report, day_start)
        return
    sem = asyncio.Semaphore(JUDGE_CONCURRENCY)
    fatal: list[str] = []

    async def one(row) -> None:
        async with sem:
            if fatal:
                return
            try:
                out = await judge.judge(
                    title=row["title"], company=row["company"],
                    location=row["location_raw"], description=row["description"],
                )
            except JudgeError as exc:
                store.apply_judgement(row["key"], judge_json=json.dumps({"error": str(exc)}), model=judge.model)
                report.judge_failed += 1
                return
            except Exception as exc:  # noqa: BLE001
                if is_fatal_api_error(exc):
                    fatal.append(_describe(exc))
                else:
                    report.judge_failed += 1
                    log.warning("judge skipped %r (will retry): %s", row["title"][:50], _describe(exc))
                return
            reason = None
            if out.eligibility == "BLOCKED":  # effective: only set when the quoted evidence was verified
                reason = f"judge: blocked - {out.result.eligibility_evidence[:160]}"
                report.judge_blocked += 1
            store.apply_judgement(
                row["key"], judge_json=out.to_json(), model=out.model, score=out.score, reject_reason=reason
            )
            report.judged += 1

    await asyncio.gather(*(one(r) for r in rows))
    if fatal:
        report.judge_fatal = fatal[0]
        log.error("judge disabled for this cycle: %s", fatal[0])
        if not store.get_meta("judge_alerted"):
            try:
                await notifier.send_text(
                    f"<b>Judge paused</b>\n{fatal[0][:300]}\nFalling back to rule-based scores until this is fixed."
                )
                store.set_meta("judge_alerted", "1")
            except Exception as exc:  # noqa: BLE001
                report.notify_errors.append(str(exc))
    elif report.judged:
        store.set_meta("judge_alerted", "")   # healthy again: re-arm the one-time alert
    await _note_daily_cap(settings, store, notifier, report, day_start)
    log.info("judge: %d judged, %d blocked, %d failed", report.judged, report.judge_blocked, report.judge_failed)


async def run_cycle(
    settings: Settings,
    profile: Profile,
    companies: list[CompanyEntry],
    store: Store,
    notifier: Notifier,
    client: httpx.AsyncClient,
    *,
    judge: Judge | None = None,
    now: datetime | None = None,
    sync_taps: Callable[[Store], Awaitable[int]] | None = None,
) -> CycleReport:
    now = now or datetime.now(timezone.utc)
    report = CycleReport()
    baseline = store.get_meta("baseline_done") is None
    report.baseline = baseline

    # 0) record the Applied / Not-for-me taps since last time, 1) fetch + ingest, 2) judge what the rules let through,
    # 3) notify. A failure reading taps is noted and the cycle carries on: the taps are still waiting at Telegram.
    if sync_taps is not None:
        try:
            report.taps = await sync_taps(store)
        except Exception as exc:  # noqa: BLE001
            report.feedback_error = _describe(exc)
            log.warning("could not read button taps: %s", report.feedback_error)
    await ingest(settings, profile, companies, store, client, report)
    if judge is not None:
        await judge_pending(settings, store, judge, notifier, report, now)
    if baseline:
        await _send_baseline(settings, store, notifier, report, now)
    else:
        await _send_alerts_and_digest(settings, store, notifier, report, now)
    await _send_health_alerts(store, notifier, report)
    return report


async def _send_baseline(
    settings: Settings, store: Store, notifier: Notifier, report: CycleReport, now: datetime
) -> None:
    """First run: one digest of the best current matches; everything else is silently recorded."""
    pending = store.pending(0)
    dedup, dupes = _dedupe(store, pending, _duplicate_window_start(settings, now))
    top = [r for r in dedup if r["score"] >= settings.digest_min_score][: settings.baseline_digest_size]
    try:
        if top:
            for text, jobs in digest_chunks(top, "Open roles right now (initial scan)"):
                await notifier.send_text(text, jobs=jobs)
            report.digest_sent += 1
        else:
            await notifier.send_text("Initial scan finished: no open roles match yet. I'll alert you on new ones.")
    except Exception as exc:  # noqa: BLE001
        report.notify_errors.append(str(exc))
        log.error("baseline notification failed, will retry next cycle: %s", exc)
        return
    store.mark_notified([r["key"] for r in pending], "baseline")
    store.set_meta("baseline_done", datetime.now(timezone.utc).isoformat(timespec="seconds"))


def is_alert(row, alert_min_score: int) -> bool:
    """Instant-ping rule: a high score, or any early-career role (internship / graduate / junior)
    in a place we can actually work from. Those are the most reachable roles, and they go fast."""
    if row["score"] >= alert_min_score:
        return True
    early = json.loads(row["signals_json"]).get("early_career", False)
    return bool(early and row["bucket"] in EARLY_CAREER_ALERT_BUCKETS)


def _duplicate_window_start(settings: Settings, now: datetime) -> str:
    """ISO UTC time before which an earlier notification no longer makes a repost a duplicate."""
    start = now.astimezone(timezone.utc) - timedelta(days=settings.duplicate_window_days)
    return start.isoformat(timespec="seconds")


def _dedupe(store: Store, rows: list, window_start: str) -> tuple[list, list]:
    """Drop rows whose fingerprint was notified inside the window, or appears earlier in this batch."""
    seen: set[str] = set()
    keep, dupes = [], []
    for r in rows:
        fp = r["fingerprint"]
        if fp in seen or store.fingerprint_notified(fp, window_start):
            dupes.append(r)
        else:
            seen.add(fp)
            keep.append(r)
    return keep, dupes


_UNLIMITED = 10**9


def _weekly_budget(settings: Settings, store: Store, now: datetime) -> defaultdict[str, int]:
    """Notifications each company may still send this week: the limit minus what was sent in the last 7 days.
    A company that has sent nothing starts at the full limit (that is what the defaultdict is for); with the limit
    off, everyone has an effectively unlimited allowance."""
    limit = settings.company_max_per_week
    if limit <= 0:
        return defaultdict(lambda: _UNLIMITED)
    week_start = (now.astimezone(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds")
    budget: defaultdict[str, int] = defaultdict(lambda: limit)
    for company, used in store.notified_counts_since(week_start).items():
        budget[company] = max(0, limit - used)
    return budget


def _choose_for_digest(rows: list, per_company: int, budget: defaultdict[str, int], overall: int) -> list:
    """Pick digest rows best-first, but one company at a time: the best job of every company, then the second best of
    every company, and so on. So no single company can fill the digest, and the first lines show variety.
    `per_company` and `overall` of 0 mean no limit; `budget` is each company's remaining weekly allowance."""
    queues: dict[str, list] = {}
    for row in rows:                       # rows arrive best-first, so each queue is too
        queues.setdefault(row["company"], []).append(row)
    chosen: list = []
    depth = 0
    while True:
        progressed = False
        for company, queue in queues.items():   # insertion order = order of each company's best job
            allowed = min(per_company or _UNLIMITED, budget[company])
            if depth < len(queue) and depth < allowed:
                chosen.append(queue[depth])
                progressed = True
        if not progressed:
            break
        depth += 1
    return chosen[:overall] if overall > 0 else chosen


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _quiet_day_note(store: Store, waiting: int) -> str:
    """The digest message on a day with nothing to send. Without it a quiet day looks the same as a broken agent.
    `waiting` is how many good matches the company limits are holding back."""
    if waiting:
        return (f"<b>Daily digest</b>\nNothing sent today: {_plural(waiting, 'match', 'matches')} held back by company "
                "limits. They follow when a company's weekly budget frees up.")
    below = store.pending(0)
    if not below:
        return "<b>Daily digest</b>\nNo new matches today."
    best = max(r["score"] for r in below)
    return (f"<b>Daily digest</b>\nNo new matches today. {_plural(len(below), 'role is', 'roles are')} waiting below "
            f"the score bar (best score {best}).")


async def _send_alerts_and_digest(
    settings: Settings, store: Store, notifier: Notifier, report: CycleReport, now: datetime
) -> None:
    # Early-career roles in a place we can work from bypass the digest cutoff (see is_alert).
    eligible = [
        r for r in store.pending(0)
        if r["score"] >= settings.digest_min_score or is_alert(r, settings.alert_min_score)
    ]
    keep, dupes = _dedupe(store, eligible, _duplicate_window_start(settings, now))
    if dupes:
        store.mark_notified([r["key"] for r in dupes], "duplicate")

    # Big employers let you apply to only a few roles at a time, and one company can hold dozens of strong matches
    # (87 of 94 messages in one week were Amazon). So each company gets a weekly budget of notifications, shared by
    # instant alerts and the digest; what does not fit stays pending and is sent when the budget frees up.
    budget = _weekly_budget(settings, store, now)

    alerts = [r for r in keep if is_alert(r, settings.alert_min_score)]
    alert_keys = {r["key"] for r in alerts}
    held_back_alerts = 0
    for row in alerts:
        if budget[row["company"]] <= 0:
            held_back_alerts += 1
            continue
        try:
            await notifier.send_text(format_alert(row), button_url=row["url"], jobs=[("", row["id"])])
        except Exception as exc:  # noqa: BLE001
            report.notify_errors.append(str(exc))
            log.error("alert failed for %s: %s", row["key"], exc)
            continue
        store.mark_notified([row["key"]], "alert")
        report.alerts_sent += 1
        budget[row["company"]] -= 1

    today = now.date().isoformat()
    if now.hour >= settings.digest_hour_utc and store.get_meta("last_digest_date") != today:
        candidates = [r for r in keep if r["key"] not in alert_keys]   # best score first (Store.pending)
        rest = _choose_for_digest(candidates, settings.company_max_per_digest, budget, settings.digest_max_items)
        heading, total = "Daily digest", len(candidates)
        if len(rest) < total:
            # Held back by a company limit or the overall cap. They stay un-notified, so nothing is lost.
            heading = f"Daily digest, best {len(rest)} of {total}, the rest follow later"
        try:
            if rest:
                for text, jobs in digest_chunks(rest, heading):
                    await notifier.send_text(text, jobs=jobs)
                store.mark_notified([r["key"] for r in rest], "digest")
                report.digest_sent += 1
            else:
                await notifier.send_text(_quiet_day_note(store, waiting=len(candidates) + held_back_alerts))
            store.set_meta("last_digest_date", today)
        except Exception as exc:  # noqa: BLE001
            report.notify_errors.append(str(exc))
            log.error("digest failed, will retry next cycle: %s", exc)


async def _send_health_alerts(store: Store, notifier: Notifier, report: CycleReport) -> None:
    down = store.failing_unalerted(FAILURE_ALERT_THRESHOLD)
    if not down:
        return
    lines = ["<b>Sources failing</b>"] + [
        f"{r['key']}: {r['consecutive_failures']} cycles in a row — {r['last_error']}" for r in down
    ]
    try:
        await notifier.send_text("\n".join(lines))
    except Exception as exc:  # noqa: BLE001
        report.notify_errors.append(str(exc))
        return
    store.mark_alerted([r["key"] for r in down])
