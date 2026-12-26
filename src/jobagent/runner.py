"""One full pipeline run, shared by the command line and the AWS Lambda handler so they cannot drift apart."""
from __future__ import annotations

import logging

from .config import Profile, Settings
from .cycle import CycleReport, new_http_client, run_cycle
from .feedback import sync_feedback
from .judge import Judge
from .models import CompanyEntry
from .notify import ConsoleNotifier, TelegramNotifier
from .store import Store

log = logging.getLogger("jobagent")


def configure_logging(verbose: bool = False) -> None:
    root = logging.getLogger()
    if not root.handlers:   # Lambda pre-installs a handler; locally we add one
        logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    # These log full request URLs. The Telegram bot token is part of its URL, so keep them quiet.
    for noisy in ("httpx", "httpx2", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def make_judge(settings: Settings, profile: Profile) -> Judge | None:
    """A Judge when an API key is configured, else None (rule-based scores only)."""
    if not settings.judge_enabled:
        return None
    import anthropic

    # Explicit timeout: a stalled call must not hang a run. The SDK already retries 429/5xx twice.
    client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key, timeout=90.0, max_retries=2)
    return Judge(client, profile, settings.judge_model)


async def run_once(
    settings: Settings,
    profile: Profile,
    companies: list[CompanyEntry],
    store: Store,
    *,
    console: bool = False,
    no_judge: bool = False,
) -> CycleReport:
    judge = None if no_judge else make_judge(settings, profile)
    async with new_http_client() as client:
        sync_taps = None
        if settings.telegram_configured and not console:
            notifier = TelegramNotifier(settings.telegram_bot_token, settings.telegram_chat_id, client)

            async def sync_taps(s: Store) -> int:   # Applied / Not-for-me presses since the last cycle
                return await sync_feedback(s, settings.telegram_bot_token, settings.telegram_chat_id, client)
        else:
            notifier = ConsoleNotifier()
            if not console:
                log.warning("Telegram not configured; printing notifications to the log instead.")
        return await run_cycle(settings, profile, companies, store, notifier, client, judge=judge, sync_taps=sync_taps)
