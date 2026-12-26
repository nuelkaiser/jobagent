"""Applied / Not-for-me buttons: the label stored on a job, and (further down) the Telegram taps that set it."""
import sqlite3

from jobagent.filters import evaluate
from jobagent.store import Store
from conftest import make_job


def stored(store, profile, **kw):
    """Store one matching job and return its row as pending() shows it."""
    job = make_job(title="Frontend Engineer", description="React TypeScript", **kw)
    store.upsert_jobs([job], lambda j: evaluate(j, profile))
    return next(r for r in store.pending(0) if r["key"] == job.key)


def test_a_pending_row_carries_a_short_id_that_fits_in_a_button(profile):
    store = Store(":memory:")
    row = stored(store, profile, external_id="a-very-long-external-id-" * 5)
    assert isinstance(row["id"], int)     # Telegram callback data is capped at 64 bytes; a job key can be longer


def test_applying_records_the_label_and_says_which_job_it_was(profile):
    store = Store(":memory:")
    row = stored(store, profile, company="Acme", external_id="1")
    job = store.set_label(row["id"], "applied")
    assert (job["company"], job["title"]) == ("Acme", "Frontend Engineer")
    after = store.db.execute("SELECT label, labeled_at FROM jobs WHERE key = ?", (row["key"],)).fetchone()
    assert after["label"] == "applied" and after["labeled_at"]


def test_a_label_can_be_changed_or_undone(profile):
    store = Store(":memory:")
    row = stored(store, profile, external_id="1")
    store.set_label(row["id"], "applied")
    store.set_label(row["id"], "skipped")
    label = lambda: store.db.execute("SELECT label FROM jobs WHERE key = ?", (row["key"],)).fetchone()["label"]  # noqa: E731
    assert label() == "skipped"
    store.set_label(row["id"], None)
    assert label() is None


def test_an_unknown_id_changes_nothing(profile):
    store = Store(":memory:")
    stored(store, profile, external_id="1")
    assert store.set_label(9999, "applied") is None
    assert store.db.execute("SELECT COUNT(*) FROM jobs WHERE label IS NOT NULL").fetchone()[0] == 0


def test_only_the_two_known_labels_are_accepted(profile):
    store = Store(":memory:")
    row = stored(store, profile, external_id="1")
    try:
        store.set_label(row["id"], "interviewing")
    except ValueError:
        return
    raise AssertionError("an unknown label must be refused")


def test_a_database_made_before_labels_existed_gets_the_columns(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE jobs (key TEXT PRIMARY KEY, source TEXT, board TEXT, company TEXT, title TEXT, url TEXT, "
                "location_raw TEXT, description TEXT, fingerprint TEXT, posted_at TEXT, first_seen_at TEXT, "
                "last_seen_at TEXT, closed_at TEXT, status TEXT, reject_reason TEXT, bucket TEXT, score INTEGER, "
                "signals_json TEXT, notified_at TEXT, notify_kind TEXT)")
    old.commit()
    old.close()
    store = Store(path)
    columns = {r["name"] for r in store.db.execute("PRAGMA table_info(jobs)")}
    assert {"label", "labeled_at"} <= columns
