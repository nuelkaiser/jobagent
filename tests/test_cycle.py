import asyncio
import dataclasses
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
        self.jobs: list = []        # the (number, job id) buttons each message carried
        self.fail = fail

    async def send_text(self, text, *, button_url=None, jobs=None):
        if self.fail:
            raise RuntimeError("telegram down")
        self.sent.append(text)
        self.jobs.append(jobs)


@pytest.fixture
def settings(tmp_path):
    return Settings("", "", tmp_path / "db.sqlite", alert_min_score=75, digest_min_score=55,
                    digest_hour_utc=7, baseline_digest_size=30, fetch_concurrency=4,
                    company_max_per_digest=0, company_max_per_week=0)


ENTRY = CompanyEntry(name="Acme", ats="greenhouse", slug="acme")
STRONG = dict(description="React TypeScript Next.js frontend. We offer visa sponsorship.")


def run(settings, profile, store, notifier, jobs_by_cycle, now=None, **kw):
    """Run one cycle with fetch_all stubbed to return `jobs_by_cycle` (or an Exception)."""
    async def fake_fetch_all(client, companies, concurrency):
        return [(ENTRY, jobs_by_cycle)]
    orig = cycle.fetch_all
    cycle.fetch_all = fake_fetch_all
    try:
        return asyncio.run(cycle.run_cycle(settings, profile, [ENTRY], store, notifier, client=None, now=now, **kw))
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


def test_digest_sends_the_best_n_and_the_rest_wait_for_tomorrow(settings, profile):
    """A newly added source can bring dozens of matches at once; the digest must stay readable, and nothing is lost."""
    small = dataclasses.replace(settings, digest_max_items=2)
    store, n = Store(":memory:"), FakeNotifier()
    run(small, profile, store, n, [], now=EARLY)                                   # baseline out of the way
    stack = "React TypeScript JavaScript Node.js"
    jobs = [make_job(title=f"Software Engineer {name}", external_id=name, description=stack + extra)
            for name, extra in [("A", ""), ("B", " Next.js"), ("C", ""), ("D", " Next.js GraphQL"), ("E", "")]]
    n.sent.clear()
    run(small, profile, store, n, jobs, now=NOON)
    assert len(n.sent) == 1 and "best 2 of 5" in n.sent[0]
    assert "Software Engineer D" in n.sent[0] and "Software Engineer B" in n.sent[0]   # the highest scores go first
    assert len(store.pending(0)) == 3                                               # the others are still waiting

    n.sent.clear()
    day2 = NOON + timedelta(days=1)
    run(small, profile, store, n, jobs, now=day2)
    assert len(n.sent) == 1 and "best 2 of 3" in n.sent[0]
    run(small, profile, store, n, jobs, now=day2 + timedelta(days=1))
    assert "Daily digest" in n.sent[-1] and "best" not in n.sent[-1]               # last one: nothing left over, plain heading
    assert store.pending(0) == []


def test_digest_below_the_cap_is_unchanged_and_zero_means_no_cap(settings, profile):
    for cap in (25, 0):
        s = dataclasses.replace(settings, digest_max_items=cap)
        store, n = Store(":memory:"), FakeNotifier()
        run(s, profile, store, n, [], now=EARLY)
        jobs = [make_job(title=f"Software Engineer {i}", external_id=str(i), description="React TypeScript JavaScript Node.js")
                for i in range(4)]
        n.sent.clear()
        run(s, profile, store, n, jobs, now=NOON)
        assert len(n.sent) == 1 and "best" not in n.sent[0] and store.pending(0) == []


STACK = "React TypeScript JavaScript Node.js"


def _jobs(company, count, prefix):
    return [make_job(title=f"Software Engineer {prefix}{i}", external_id=f"{prefix}{i}", company=company, description=STACK)
            for i in range(count)]


def _order(message):
    """Company names in the order the digest lists them."""
    import re
    return re.findall(r"\n(Alpha|Beta|Gamma) — ", message)


def test_digest_gives_every_company_a_turn_and_caps_each_one(settings, profile):
    """One company with many strong matches must not fill the whole digest (87 of 94 messages were Amazon)."""
    s = dataclasses.replace(settings, company_max_per_digest=3)
    store, n = Store(":memory:"), FakeNotifier()
    run(s, profile, store, n, [], now=EARLY)
    jobs = _jobs("Alpha", 5, "a") + _jobs("Beta", 2, "b") + _jobs("Gamma", 1, "g")
    n.sent.clear()
    run(s, profile, store, n, jobs, now=NOON)
    order = _order(n.sent[0])
    assert order.count("Alpha") == 3 and order.count("Beta") == 2 and order.count("Gamma") == 1
    assert set(order[:3]) == {"Alpha", "Beta", "Gamma"}          # round-robin: the best of each company comes first
    assert "best 6 of 8" in n.sent[0]
    assert len(store.pending(0)) == 2                              # Alpha's other two wait, they are not lost
    n.sent.clear()
    run(s, profile, store, n, jobs, now=NOON + timedelta(days=1))
    assert _order(n.sent[0]) == ["Alpha", "Alpha"] and store.pending(0) == []


def test_a_company_has_a_weekly_budget_and_it_frees_up_after_seven_days(settings, profile):
    s = dataclasses.replace(settings, company_max_per_digest=3, company_max_per_week=5)
    store, n = Store(":memory:"), FakeNotifier()
    run(s, profile, store, n, [], now=EARLY)
    jobs = _jobs("Alpha", 8, "a")
    n.sent.clear()
    run(s, profile, store, n, jobs, now=NOON)
    assert _order(n.sent[0]).count("Alpha") == 3
    run(s, profile, store, n, jobs, now=NOON + timedelta(days=1))
    assert _order(n.sent[1]).count("Alpha") == 2                   # 3 + 2 = this week's 5
    sent_so_far = len(n.sent)
    run(s, profile, store, n, jobs, now=NOON + timedelta(days=2))
    # budget used up: the only message is the "held back" line, and the 3 jobs are still pending
    assert len(n.sent) == sent_so_far + 1 and "held back" in n.sent[-1] and len(store.pending(0)) == 3

    day4 = NOON + timedelta(days=3)                                  # more than seven days after the first notifications
    old = (day4 - timedelta(days=8)).isoformat(timespec="seconds")
    store.db.execute("UPDATE jobs SET notified_at = ? WHERE notified_at IS NOT NULL", (old,))
    run(s, profile, store, n, jobs, now=day4)
    assert _order(n.sent[-1]).count("Alpha") == 3 and store.pending(0) == []


def test_instant_alerts_use_the_same_weekly_budget(settings, profile):
    s = dataclasses.replace(settings, company_max_per_week=2)
    store, n = Store(":memory:"), FakeNotifier()
    run(s, profile, store, n, [], now=EARLY)
    jobs = [make_job(title=f"Frontend Engineer {x}", external_id=x, company="Alpha", **STRONG) for x in "ABCD"]
    r = run(s, profile, store, n, jobs, now=EARLY)
    assert r.alerts_sent == 2 and len(store.pending(0)) == 2
    sent = len(n.sent)
    run(s, profile, store, n, jobs, now=NOON)                         # the digest cannot spend a budget that is already gone
    assert len(n.sent) == sent + 1 and "held back" in n.sent[-1] and len(store.pending(0)) == 2   # only the note goes out


def test_zero_switches_the_company_limits_off(settings, profile):
    s = dataclasses.replace(settings, company_max_per_digest=0, company_max_per_week=0)
    store, n = Store(":memory:"), FakeNotifier()
    run(s, profile, store, n, [], now=EARLY)
    n.sent.clear()
    run(s, profile, store, n, _jobs("Alpha", 9, "a"), now=NOON)
    assert _order(n.sent[0]).count("Alpha") == 9 and "best" not in n.sent[0]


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


# ---- Applied / Not-for-me buttons ---------------------------------------------------------------------------------

def test_an_instant_alert_carries_the_buttons_for_its_job(settings, profile):
    store, n = Store(":memory:"), FakeNotifier()
    run(settings, profile, store, n, [], now=EARLY)                                  # baseline first
    n.sent.clear(), n.jobs.clear()
    job = make_job(title="Frontend Engineer", external_id="9", **STRONG)
    run(settings, profile, store, n, [job], now=EARLY)
    [(tag, job_id)] = n.jobs[0]
    assert tag == "" and store.db.execute("SELECT key FROM jobs WHERE rowid = ?", (job_id,)).fetchone()["key"] == job.key


def test_the_digest_carries_numbered_buttons_for_each_job(settings, profile):
    store, n = Store(":memory:"), FakeNotifier()
    run(settings, profile, store, n, [], now=EARLY)
    n.sent.clear(), n.jobs.clear()
    jobs = [make_job(title=f"Frontend Engineer {t}", external_id=t, company=f"Co{t}", description="React TypeScript")
            for t in "ABC"]
    run(settings, profile, store, n, jobs, now=EARLY)                                # stored; below the alert bar
    n.sent.clear(), n.jobs.clear()
    run(settings, profile, store, n, jobs, now=NOON)
    digest_jobs = [j for batch in n.jobs for j in (batch or [])]
    assert [tag for tag, _ in digest_jobs] == ["1", "2", "3"]


def test_taps_are_read_every_cycle_and_counted(settings, profile):
    store, n, calls = Store(":memory:"), FakeNotifier(), []

    async def sync_taps(s):
        calls.append(s)
        return 2

    report = run(settings, profile, store, n, [], now=EARLY, sync_taps=sync_taps)
    assert calls == [store] and report.taps == 2


def test_a_failure_reading_taps_does_not_stop_the_cycle_or_raise_the_alarm(settings, profile):
    store, n = Store(":memory:"), FakeNotifier()

    async def sync_taps(s):
        raise RuntimeError("Telegram getUpdates failed: HTTP 409")

    job = make_job(title="Frontend Engineer", external_id="1", **STRONG)
    report = run(settings, profile, store, n, [job], now=EARLY, sync_taps=sync_taps)
    assert "409" in report.feedback_error and report.notify_errors == [] and n.sent       # the cycle still notified


# ---- a quiet day still says so -------------------------------------------------------------------------------------

def test_an_empty_digest_day_sends_one_line_saying_nothing_matched(settings, profile):
    store, n = Store(":memory:"), FakeNotifier()
    run(settings, profile, store, n, [], now=EARLY)                      # baseline
    n.sent.clear()
    run(settings, profile, store, n, [], now=NOON)
    assert len(n.sent) == 1 and "No new matches today" in n.sent[0]
    run(settings, profile, store, n, [], now=NOON + timedelta(minutes=30))
    assert len(n.sent) == 1                                              # once a day, not every cycle


def test_the_quiet_day_line_mentions_what_is_waiting_below_the_bar(settings, profile):
    store, n = Store(":memory:"), FakeNotifier()
    run(settings, profile, store, n, [], now=EARLY)
    weak = make_job(title="Software Engineer", external_id="w1", description="")      # rule score 40, under 55
    run(settings, profile, store, n, [weak], now=EARLY)
    n.sent.clear()
    run(settings, profile, store, n, [weak], now=NOON)
    assert "1 role" in n.sent[0] and "best score 40" in n.sent[0]


def test_a_day_when_company_limits_held_everything_back_says_so(settings, profile):
    limited = dataclasses.replace(settings, company_max_per_week=1)
    store, n = Store(":memory:"), FakeNotifier()
    run(limited, profile, store, n, [], now=EARLY)
    jobs = [make_job(title=f"Frontend Engineer {t}", external_id=t, description="React TypeScript") for t in "AB"]
    run(limited, profile, store, n, jobs, now=EARLY)
    n.sent.clear()
    run(limited, profile, store, n, jobs, now=NOON)                      # budget 1: one goes out, one is held back
    assert len(n.sent) == 1 and "best 1 of 2" in n.sent[0]
    n.sent.clear()
    run(limited, profile, store, n, jobs, now=NOON + timedelta(days=1))  # budget used up: nothing can go out
    assert len(n.sent) == 1 and "held back" in n.sent[0] and "1 match" in n.sent[0]


def test_a_failed_quiet_day_line_is_retried_next_cycle(settings, profile):
    store, ok = Store(":memory:"), FakeNotifier()
    run(settings, profile, store, ok, [], now=EARLY)
    ok.sent.clear()
    report = run(settings, profile, store, FakeNotifier(fail=True), [], now=NOON)
    assert report.notify_errors
    run(settings, profile, store, ok, [], now=NOON + timedelta(minutes=30))
    assert len(ok.sent) == 1 and "No new matches today" in ok.sent[0]
