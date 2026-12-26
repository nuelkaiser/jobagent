"""The runner reads button taps when it delivers through Telegram, and never touches Telegram in console mode."""
import asyncio
import json

import httpx

from jobagent import runner
from jobagent.config import Settings
from jobagent.store import Store


def settings(tmp_path, token="123:TOKEN", chat="42"):
    return Settings(token, chat, tmp_path / "db.sqlite", alert_min_score=75, digest_min_score=55, digest_hour_utc=7,
                    baseline_digest_size=30, fetch_concurrency=4)


def run(monkeypatch, cfg, profile, **kw):
    methods = []

    def handler(req):
        methods.append(req.url.path.rsplit("/", 1)[-1])
        return httpx.Response(200, json={"ok": True, "result": []})

    monkeypatch.setattr(runner, "new_http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    report = asyncio.run(runner.run_once(cfg, profile, [], Store(":memory:"), no_judge=True, **kw))
    return report, methods


def test_a_telegram_run_reads_taps_before_it_sends(monkeypatch, tmp_path, profile):
    report, methods = run(monkeypatch, settings(tmp_path), profile)
    assert methods == ["getUpdates", "sendMessage"] and report.feedback_error == ""


def test_console_mode_never_calls_telegram(monkeypatch, tmp_path, profile):
    _, methods = run(monkeypatch, settings(tmp_path), profile, console=True)
    assert methods == []


def test_without_a_bot_token_nothing_is_called(monkeypatch, tmp_path, profile):
    _, methods = run(monkeypatch, settings(tmp_path, token="", chat=""), profile)
    assert methods == []
