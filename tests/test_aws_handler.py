"""Lambda handler tests with fake S3/SSM clients: no AWS account, no network."""
import io
import sqlite3
from pathlib import Path

import pytest

from jobagent import aws_handler
from jobagent.aws_handler import S3State, StateConflict, load_secrets, run_lambda
from jobagent.cycle import CycleReport


class NotFound(Exception):
    def __init__(self):
        super().__init__("not found")
        self.response = {"Error": {"Code": "404"}}


class FakeS3:
    """Just enough of the S3 client: one bucket, versioned by a counter-based ETag."""

    def __init__(self, initial: bytes | None = None):
        self.data, self.n = initial, 0
        self.puts: list[bytes] = []

    def _etag(self):
        return f'"etag-{self.n}"'

    def get_object(self, Bucket, Key):
        if self.data is None:
            raise NotFound()
        return {"ETag": self._etag(), "Body": io.BytesIO(self.data)}

    def head_object(self, Bucket, Key):
        if self.data is None:
            raise NotFound()
        return {"ETag": self._etag()}

    def put_object(self, Bucket, Key, Body, **kw):
        self.data, self.n = Body, self.n + 1
        self.puts.append(Body)

    def change_behind_our_back(self, data: bytes):
        self.data, self.n = data, self.n + 1


class FakeSSM:
    def __init__(self, params: dict[str, str], page_size: int = 10):
        self.params, self.page = params, page_size
        self.calls: list[dict] = []

    def get_parameters_by_path(self, Path, WithDecryption, NextToken=None):
        self.calls.append({"Path": Path, "WithDecryption": WithDecryption})
        items = [{"Name": f"{Path}/{k}", "Value": v} for k, v in self.params.items()]
        start = int(NextToken or 0)
        chunk = items[start:start + self.page]
        more = start + self.page < len(items)
        return {"Parameters": chunk, **({"NextToken": str(start + self.page)} if more else {})}


def sqlite_bytes(tmp_path: Path, marker: str) -> bytes:
    p = tmp_path / f"seed-{marker}.db"
    db = sqlite3.connect(p)
    db.execute("create table t (v text)")
    db.execute("insert into t values (?)", (marker,))
    db.commit()
    db.close()
    return p.read_bytes()


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parent.parent
    return {
        "SSM_PREFIX": "/jobagent", "STATE_BUCKET": "b", "STATE_KEY": "jobagent.db", "CONFIG_DIR": str(root),
        "DB_PATH": str(tmp_path / "work" / "jobagent.db"), "STORE_REJECTED_DESCRIPTIONS": "false",
    }


@pytest.fixture
def fake_run(monkeypatch):
    calls = {}

    async def fake_run_once(settings, profile, companies, store, **kw):
        calls["settings"], calls["store"], calls["n_companies"] = settings, store, len(companies)
        store.set_meta("ran", "yes")                       # a visible state change to check it gets pushed
        return calls.setdefault("report", CycleReport(fetched=5, new=2))

    monkeypatch.setattr(aws_handler, "run_once", fake_run_once)
    return calls


# ---------------- secrets ----------------
def test_secrets_are_allow_listed_decrypted_and_paginated():
    ssm = FakeSSM({"TELEGRAM_BOT_TOKEN": "t", "telegram_chat_id": "c", "ANTHROPIC_API_KEY": "k", "PATH": "/evil", "LD_PRELOAD": "x"},
                  page_size=2)
    got = load_secrets(ssm, "/jobagent")
    assert got == {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "c", "ANTHROPIC_API_KEY": "k"}   # PATH etc. ignored
    assert all(c["WithDecryption"] for c in ssm.calls) and len(ssm.calls) == 3                       # followed NextToken


# ---------------- state ----------------
def test_first_run_has_no_state_then_pushes_a_new_database(tmp_path, env, fake_run):
    s3 = FakeS3(None)
    summary = run_lambda({}, s3=s3, ssm=FakeSSM({"TELEGRAM_BOT_TOKEN": "t"}), environ=env)
    assert summary["fetched"] == 5 and s3.data is not None and len(s3.puts) == 1
    assert env["TELEGRAM_BOT_TOKEN"] == "t"                            # secret reached the environment
    assert fake_run["settings"].store_rejected_descriptions is False   # Lambda config reaches the store
    assert fake_run["n_companies"] > 20                                # config files were found next to the code
    pushed = sqlite3.connect(":memory:")
    pushed.deserialize(s3.data)
    assert pushed.execute("select v from meta where k='ran'").fetchone()[0] == "yes"


def test_existing_state_is_pulled_before_the_run_and_pushed_after(tmp_path, env, fake_run):
    from jobagent.store import Store
    seed = tmp_path / "seed.db"
    s = Store(seed)
    s.set_meta("baseline_done", "2026-11-01")
    s.close()
    s3 = FakeS3(seed.read_bytes())
    run_lambda({}, s3=s3, ssm=FakeSSM({}), environ=env)
    after = sqlite3.connect(":memory:")
    after.deserialize(s3.data)
    got = dict(after.execute("select k, v from meta").fetchall())
    assert got == {"baseline_done": "2026-11-01", "ran": "yes"}        # old state survived and the new change was added


def test_stale_local_file_from_a_warm_invocation_is_replaced_by_s3(tmp_path, env, fake_run):
    local = Path(env["DB_PATH"])
    local.parent.mkdir(parents=True)
    local.write_bytes(b"stale garbage from the previous warm invocation")
    s3 = FakeS3(None)                                                   # S3 says: no state
    run_lambda({}, s3=s3, ssm=FakeSSM({}), environ=env)
    assert s3.data is not None and s3.data[:6] == b"SQLite"             # garbage was discarded, not carried forward


def test_concurrent_writer_is_detected_and_never_overwritten(tmp_path, env, monkeypatch):
    s3 = FakeS3(sqlite_bytes(tmp_path, "mine"))

    async def run_while_someone_else_writes(settings, profile, companies, store, **kw):
        s3.change_behind_our_back(b"another writer's database")
        return CycleReport()

    monkeypatch.setattr(aws_handler, "run_once", run_while_someone_else_writes)
    with pytest.raises(StateConflict):
        run_lambda({}, s3=s3, ssm=FakeSSM({}), environ=env)
    assert s3.data == b"another writer's database" and s3.puts == []   # the other writer's data is untouched


def test_state_is_saved_even_if_the_cycle_crashes(tmp_path, env, monkeypatch):
    s3 = FakeS3(None)

    async def crash(settings, profile, companies, store, **kw):
        store.set_meta("progress", "alerts already sent")
        raise ValueError("boom")

    monkeypatch.setattr(aws_handler, "run_once", crash)
    with pytest.raises(ValueError):
        run_lambda({}, s3=s3, ssm=FakeSSM({}), environ=env)
    assert len(s3.puts) == 1                                            # progress recorded => no duplicate alerts next run


def test_failed_pull_does_not_push_anything(env, fake_run):
    class Broken(FakeS3):
        def get_object(self, Bucket, Key):
            raise PermissionError("access denied")

    s3 = Broken(b"precious")
    with pytest.raises(PermissionError):
        run_lambda({}, s3=s3, ssm=FakeSSM({}), environ=env)
    assert s3.puts == [] and s3.data == b"precious"


def test_notification_failures_raise_after_state_is_saved(env, monkeypatch):
    s3 = FakeS3(None)

    async def run_with_errors(settings, profile, companies, store, **kw):
        return CycleReport(notify_errors=["telegram down"])

    monkeypatch.setattr(aws_handler, "run_once", run_with_errors)
    with pytest.raises(RuntimeError, match="state saved"):
        run_lambda({}, s3=s3, ssm=FakeSSM({}), environ=env)             # raising makes the Errors alarm fire
    assert len(s3.puts) == 1


def test_handler_never_reads_a_dotenv_file_and_stays_inside_its_own_environment(tmp_path, env, fake_run):
    import shutil
    root = Path(__file__).resolve().parent.parent
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    for name in ("profile.yaml", "companies.yaml"):
        shutil.copy(root / name, cfg / name)
    (cfg / ".env").write_text("TELEGRAM_BOT_TOKEN=from-dotenv\nANTHROPIC_API_KEY=from-dotenv\n")
    env = {**env, "CONFIG_DIR": str(cfg)}
    run_lambda({}, s3=FakeS3(None), ssm=FakeSSM({"TELEGRAM_BOT_TOKEN": "from-ssm"}), environ=env)
    assert fake_run["settings"].telegram_bot_token == "from-ssm"          # SSM wins; the .env in the package is ignored
    assert fake_run["settings"].anthropic_api_key == ""
    assert fake_run["settings"].db_path == Path(env["DB_PATH"])           # the test database lives under tmp_path
    assert Path(env["DB_PATH"]).exists()


def test_secrets_never_appear_in_repr_or_error_text():
    from jobagent.config import load_settings
    s = load_settings(None, {"TELEGRAM_BOT_TOKEN": "tok-123:SECRET", "TELEGRAM_CHAT_ID": "42", "ANTHROPIC_API_KEY": "sk-ant-SECRET"})
    text = repr(s) + str(s)
    assert "SECRET" not in text and "tok-123" not in text and "sk-ant" not in text
    assert s.telegram_bot_token == "tok-123:SECRET" and s.judge_enabled      # still usable, just not printable


def test_load_settings_with_explicit_environ_ignores_the_real_environment(monkeypatch):
    from jobagent.config import load_settings
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "real-process-env")
    assert load_settings(None, {}).telegram_bot_token == ""


def test_access_denied_explains_the_missing_listbucket_permission(tmp_path):
    class Denied(Exception):
        response = {"Error": {"Code": "AccessDenied"}}

    class DeniedS3(FakeS3):
        def get_object(self, Bucket, Key):
            raise Denied()

    with pytest.raises(PermissionError, match="s3:ListBucket"):
        S3State(DeniedS3(), "b", "k", tmp_path / "x.db").pull()


def test_s3state_pull_reports_whether_state_existed(tmp_path):
    assert S3State(FakeS3(None), "b", "k", tmp_path / "a.db").pull() is False
    assert S3State(FakeS3(b"x"), "b", "k", tmp_path / "b.db").pull() is True
