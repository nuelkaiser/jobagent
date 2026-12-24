import asyncio
from datetime import datetime, timedelta, timezone

from jobagent import cycle
from jobagent.config import Settings, load_companies
from jobagent.models import CompanyEntry
from jobagent.store import Store


def test_attempted_within_counts_failures_and_unknown_sources():
    s = Store(":memory:")
    now = datetime.now(timezone.utc)
    assert not s.attempted_within("x", 30)                                  # never tried: due
    s.record_failure("x", "HTTP 429")
    assert s.attempted_within("x", 30)                                      # a FAILED attempt also delays the next one
    assert not s.attempted_within("x", 30, now + timedelta(minutes=31))    # interval elapsed: due again
    s.record_ok("y")
    assert s.attempted_within("y", 5) and not s.attempted_within("y", 5, now + timedelta(minutes=6))


def test_ingest_skips_sources_polled_more_recently_than_their_interval(profile, tmp_path):
    fast = CompanyEntry(name="Fast", ats="greenhouse", slug="fast")
    slow = CompanyEntry(name="Slow", ats="greenhouse", slug="slow", params={"min_interval_minutes": 55})
    store = Store(":memory:")
    store.record_ok(slow.key)                                               # "Slow" was fetched just now
    fetched: list[str] = []

    async def fake_fetch_all(client, companies, concurrency):
        fetched.extend(c.name for c in companies)
        return [(c, []) for c in companies]

    settings = Settings("", "", tmp_path / "db", 75, 40, 7, 30, 4)
    orig, cycle.fetch_all = cycle.fetch_all, fake_fetch_all
    try:
        asyncio.run(cycle.ingest(settings, profile, [fast, slow], store, None, cycle.CycleReport()))
    finally:
        cycle.fetch_all = orig
    assert fetched == ["Fast"]


def test_every_bank_in_companies_yaml_is_polled_less_often_than_every_cycle():
    banks = {c.name: c.params.get("min_interval_minutes") for c in load_companies()
             if c.ats in ("workday", "oracle", "goldman", "barclays", "avature", "amazon")}
    # the five original banks must still be there (a loader bug must not drop them), and any later heavy-platform
    # source (Salesforce on Workday...) must also have an interval
    assert banks.keys() >= {"Morgan Stanley", "JPMorgan", "Goldman Sachs", "Barclays", "Bloomberg"}
    assert all(v for v in banks.values())
    assert all(v < 60 for v in banks.values() if v < 100)                    # "hourly" is set just under 60 on purpose
