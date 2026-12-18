import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from jobagent import cycle
from jobagent.config import Settings
from jobagent.filters import evaluate
from jobagent.models import CompanyEntry
from jobagent.store import Store
from conftest import make_job


class FakeNotifier:
    def __init__(self, fail=False):
        self.sent: list[str] = []
        self.fail = fail

    async def send_text(self, text, *, button_url=None):
        if self.fail:
            raise RuntimeError("telegram down")
        self.sent.append(text)


@pytest.fixture
def settings(tmp_path):
    return Settings("", "", tmp_path / "db.sqlite", alert_min_score=75, digest_min_score=55,
                    digest_hour_utc=7, baseline_digest_size=30, fetch_concurrency=4)


ENTRY = CompanyEntry(name="Acme", ats="greenhouse", slug="acme")
STRONG = dict(description="React TypeScript Next.js frontend. We offer visa sponsorship.")


def run(settings, profile, store, notifier, jobs_by_cycle, now=None):
    """Run one cycle with fetch_all stubbed to return `jobs_by_cycle` (or an Exception)."""
    async def fake_fetch_all(client, companies, concurrency):
        return [(ENTRY, jobs_by_cycle)]
    orig = cycle.fetch_all
    cycle.fetch_all = fake_fetch_all
    try:
        return asyncio.run(cycle.run_cycle(settings, profile, [ENTRY], store, notifier, client=None, now=now))
    finally:
        cycle.fetch_all = orig


NOON = datetime(2026, 11, 7, 12, tzinfo=timezone.utc)   # after the 07:00 UTC digest hour
EARLY = datetime(2026, 11, 7, 3, tzinfo=timezone.utc)


def test_baseline_then_only_new_jobs_alert(settings, profile):
    store, n = Store(":memory:"), FakeNotifier()
    old = make_job(title="Frontend Engineer", external_id="1", **STRONG)
    r1 = run(settings, profile, store, n, [old], now=EARLY)
    assert r1.baseline and len(n.sent) == 1 and "initial scan" in n.sent[0]

    n.sent.clear()
    r2 = run(settings, profile, store, n, [old], now=EARLY)           # nothing new: silence
    assert not r2.baseline and n.sent == []

    fresh = make_job(title="Full Stack Engineer", external_id="2", **STRONG)
    r3 = run(settings, profile, store, n, [old, fresh], now=EARLY)
    assert r3.new == 1 and r3.new_matched == 1 and r3.alerts_sent == 1
    assert "Full Stack Engineer" in n.sent[0]


def test_early_career_in_target_location_alerts_instantly_even_with_low_score(settings, profile):
    store, n = Store(":memory:"), FakeNotifier()
    run(settings, profile, store, n, [], now=EARLY)
    n.sent.clear()
    # No stack keywords + "no sponsorship": score is far below ALERT_MIN, but it is a London internship.
    intern = make_job(title="Software Engineering Intern", external_id="7", description="Mostly Java. No visa sponsorship.")
    r = run(settings, profile, store, n, [intern], now=EARLY)
    assert r.alerts_sent == 1


def test_early_career_in_blocked_bucket_is_not_alerted(settings, profile):
    from jobagent.cycle import is_alert
    row = {"score": 40, "bucket": "UNCLEAR", "signals_json": '{"early_career": true}'}
    assert not is_alert(row, 75)
    row["bucket"] = "RELOCATE_CANDIDATE"
    assert is_alert(row, 75)


def test_failed_notification_is_retried_not_lost(settings, profile):
    store = Store(":memory:")
    run(settings, profile, store, FakeNotifier(), [], now=EARLY)       # finish baseline on an empty board
    job = make_job(title="Frontend Engineer", external_id="9", **STRONG)

    bad = FakeNotifier(fail=True)
    r = run(settings, profile, store, bad, [job], now=EARLY)
    assert r.alerts_sent == 0 and r.notify_errors

    good = FakeNotifier()
    r = run(settings, profile, store, good, [job], now=EARLY)
    assert r.alerts_sent == 1


def test_duplicate_posting_on_two_boards_alerts_once(settings, profile):
    store, n = Store(":memory:"), FakeNotifier()
    run(settings, profile, store, n, [], now=EARLY)
    a = make_job(title="Frontend Engineer", external_id="1", **STRONG)
    b = make_job(title="Frontend Engineer", external_id="2", source="lever", **STRONG)
    n.sent.clear()
    r = run(settings, profile, store, n, [a, b], now=EARLY)
    assert r.alerts_sent == 1


@pytest.mark.parametrize("days_since_first_alert,alerts", [(18, 0), (310, 1)])
def test_a_recurring_programme_alerts_again_only_after_the_duplicate_window(settings, profile, days_since_first_alert, alerts):
    """Banks re-post a programme next season under a new id with the same title and place. Inside the window it is
    the same role listed twice (silent); long after, it is a new opening you want to hear about."""
    store, n = Store(":memory:"), FakeNotifier()
    run(settings, profile, store, n, [], now=EARLY)
    first = make_job(title="Frontend Engineer", external_id="1", **STRONG)
    run(settings, profile, store, n, [first], now=EARLY)
    assert n.sent
    told = (NOON - timedelta(days=days_since_first_alert)).isoformat(timespec="seconds")
    store.db.execute("UPDATE jobs SET notified_at = ? WHERE key = ?", (told, first.key))
    repost = make_job(title="Frontend Engineer", external_id="2", **STRONG)   # same fingerprint, new id
    n.sent.clear()
    r = run(settings, profile, store, n, [repost], now=NOON)
    assert r.alerts_sent == alerts


def test_a_suppressed_duplicate_does_not_extend_the_window(settings, profile):
    """The window counts from the last time you were actually told, not from when a copy was silently dropped."""
    store = Store(":memory:")
    store.upsert_jobs([make_job(external_id="1"), make_job(external_id="2")], lambda j: evaluate(j, profile))
    store.mark_notified(["greenhouse:acme:1"], "alert")
    store.mark_notified(["greenhouse:acme:2"], "duplicate")
    fp = make_job(external_id="1").fingerprint
    store.db.execute("UPDATE jobs SET notified_at = '2026-01-01T00:00:00+00:00' WHERE key = 'greenhouse:acme:1'")
    window_start = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
    assert store.fingerprint_notified(fp, since=window_start) is False   # the duplicate was marked just now: ignored


def _status_error(status, url, location=None):
    request = httpx.Request("GET", url)
    headers = {"Location": location} if location else {}
    return httpx.HTTPStatusError(f"HTTP {status}", request=request, response=httpx.Response(status, headers=headers, request=request))


def test_a_failed_request_names_the_host_and_where_it_redirected():
    """JPMorgan answered 'HTTP 302' from AWS and the log could not say where it was sent. Hosts and paths only:
    query strings are left out of logs and Telegram alerts."""
    err = _status_error(302, "https://jpmc.example/hcmRestApi/jobs?finder=abc", "https://login.example/sso?next=/x")
    assert cycle._describe(err) == "HTTP 302 from jpmc.example -> login.example/sso"
    assert cycle._describe(_status_error(302, "https://jpmc.example/a", "/maintenance")) == "HTTP 302 from jpmc.example -> jpmc.example/maintenance"
    assert cycle._describe(_status_error(429, "https://ms.example/wday/jobs?x=1")) == "HTTP 429 from ms.example"


def test_daily_digest_once_per_day_after_digest_hour(settings, profile):
    store, n = Store(":memory:"), FakeNotifier()
    run(settings, profile, store, n, [], now=EARLY)
    # 4 stack hits, no sponsorship signal: lands between DIGEST_MIN (55) and ALERT_MIN (75)
    mid = make_job(title="Software Engineer", external_id="5", description="React TypeScript JavaScript Node.js")
    n.sent.clear()
    run(settings, profile, store, n, [mid], now=EARLY)
    assert n.sent == []                                  # before digest hour: held
    run(settings, profile, store, n, [mid], now=NOON)
    assert len(n.sent) == 1 and "Daily digest" in n.sent[0]
    n.sent.clear()
    run(settings, profile, store, n, [mid], now=NOON)
    assert n.sent == []                                  # already sent today


def test_vanished_jobs_are_closed_and_empty_fetch_is_ignored(settings, profile):
    store, n = Store(":memory:"), FakeNotifier()
    j = make_job(title="Frontend Engineer", external_id="1", **STRONG)
    run(settings, profile, store, n, [j], now=EARLY)
    r = run(settings, profile, store, n, [], now=EARLY)   # empty = likely API hiccup, don't close
    assert r.closed == 0
    other = make_job(title="Software Engineer", external_id="2")
    r = run(settings, profile, store, n, [other], now=EARLY)
    assert r.closed == 1


def test_source_failure_alerts_after_three_cycles(settings, profile):
    store, n = Store(":memory:"), FakeNotifier()
    run(settings, profile, store, n, [], now=EARLY)
    n.sent.clear()
    for _ in range(3):
        r = run(settings, profile, store, n, RuntimeError("boom"), now=EARLY)
    assert r.failures and any("Sources failing" in m for m in n.sent)
    n.sent.clear()
    run(settings, profile, store, n, RuntimeError("boom"), now=EARLY)
    assert n.sent == []                                  # only alerted once
