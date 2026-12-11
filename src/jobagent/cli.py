"""Command line: run a cycle, check sources, inspect matches, set up Telegram."""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from .config import load_companies, load_profile, load_settings
from .cycle import CycleReport, fetch_all, ingest, new_http_client
from .evaluation import (
    build_report, collect, format_report, has_filled_labels, load_rows, read_labels, sample_rows, save_rows,
    sweep_table, write_labels_csv,
)
from .explain import explain_job, find_jobs
from .filters import evaluate
from .judge import Judge
from .notify import TelegramNotifier, telegram_chat_id
from .runner import configure_logging, run_once
from .store import Store


async def _cmd_run(args: argparse.Namespace) -> int:
    settings, profile, companies = load_settings(), load_profile(), load_companies()
    store = Store(settings.db_path, keep_rejected_descriptions=settings.store_rejected_descriptions)
    if args.no_judge or not settings.judge_enabled:
        print("Judge off (no ANTHROPIC_API_KEY, JUDGE_ENABLED=false, or --no-judge): using rule-based scores.\n")
    r = await run_once(settings, profile, companies, store, console=args.console, no_judge=args.no_judge)
    print(
        f"\nfetched={r.fetched} new={r.new} new_matched={r.new_matched} closed={r.closed} "
        f"judged={r.judged} judge_blocked={r.judge_blocked} judge_failed={r.judge_failed} "
        f"alerts={r.alerts_sent} digests={r.digest_sent} baseline={r.baseline} "
        f"failures={len(r.failures)} notify_errors={len(r.notify_errors)}"
    )
    if r.judge_fatal:
        print(f"  JUDGE PAUSED: {r.judge_fatal}")
    for name, err in r.failures:
        print(f"  FAILED {name}: {err}")
    return 1 if r.notify_errors else 0


def _cmd_explain(args: argparse.Namespace) -> int:
    settings, profile = load_settings(), load_profile()
    store = Store(args.db or settings.db_path)
    rows = find_jobs(store.db, " ".join(args.query), args.limit, status="rejected" if args.rejected else None)
    if not rows:
        print("No stored job matches that. Try fewer words, e.g.:  jobagent explain palantir new grad")
        return 1
    for row in rows:
        print(explain_job(row, profile, settings))
    return 0


EVAL_DB = Path("data/eval.db")
EVAL_LABELS = Path("data/eval/labels.csv")


EVAL_RUN = Path("data/eval/last_run.json")


async def _cmd_eval_refresh(args: argparse.Namespace) -> int:
    """Rebuild the eval database from the live feeds. Needed after a schema or ingestion change; labels are kept
    (they are keyed by job id), jobs that have since closed simply drop out of the evaluation."""
    settings, profile, companies = load_settings(), load_profile(), load_companies()
    Path(args.db).unlink(missing_ok=True)
    store = Store(args.db)
    async with new_http_client() as client:
        await ingest(settings, profile, companies, store, client, CycleReport())
    print(f"Eval database rebuilt: {store.stats()}")
    return 0


async def _cmd_eval_sample(args: argparse.Namespace) -> int:
    settings, profile, companies = load_settings(), load_profile(), load_companies()
    if has_filled_labels(args.out) and not args.force:
        print(f"{args.out} already contains your labels; refusing to overwrite them. "
              f"Use --out for a new file or --force to replace it.")
        return 1
    store = Store(args.db)
    if store.stats()["jobs_total"] == 0:
        print("Eval database is empty: fetching every source once (no notifications, no judge)...")
        async with new_http_client() as client:
            await ingest(settings, profile, companies, store, client, CycleReport())
    rows = store.db.execute("SELECT * FROM jobs WHERE closed_at IS NULL").fetchall()
    matched = [r for r in rows if r["status"] == "matched"]
    rejected = [r for r in rows if r["status"] == "rejected"]
    chosen = sample_rows(matched, rejected, args.n)
    write_labels_csv(chosen, args.out)
    print(f"Wrote {len(chosen)} postings to {args.out}  ({len(matched)} matched / {len(rejected)} rejected in the DB).")
    print("Open it in Excel/Sheets and fill, for each row:")
    print("  want_alert: y = I'd want a Telegram alert for this, n = no, m = maybe (maybe rows are ignored)")
    print("  eligible:   y = I could realistically apply from Nigeria, n = no, u = can't tell")
    print(f"Then run:  jobagent eval --labels {args.out}")
    return 0


async def _cmd_eval(args: argparse.Namespace) -> int:
    settings, profile = load_settings(), load_profile()
    rule_min = args.rule_min if args.rule_min is not None else settings.digest_min_score
    judge_min = args.judge_min if args.judge_min is not None else settings.digest_min_score
    if args.reuse:
        if not args.run_file.exists():
            print(f"{args.run_file} not found: run `jobagent eval` once (paid) before using --reuse.")
            return 1
        rows = load_rows(args.run_file)
        print(f"Re-scoring {len(rows)} saved judge results with the current weights (no API calls).")
    else:
        if not settings.anthropic_api_key:
            print("ANTHROPIC_API_KEY is not set in .env.")
            return 1
        labels = read_labels(args.labels)
        if not labels:
            print(f"No filled-in labels found in {args.labels}. Fill the want_alert column first.")
            return 1
        store = Store(args.db)
        by_key = {r["key"]: r for r in store.db.execute("SELECT * FROM jobs")}
        model = args.model or settings.judge_model
        n_calls = len([lb for lb in labels if lb.want != "m" and lb.key in by_key])
        print(f"Replaying the judge ({model}) on {n_calls} labeled postings; this makes {n_calls} paid API calls.")
        import anthropic

        judge = Judge(anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key, timeout=90.0, max_retries=2), profile, model)
        rows = await collect(by_key, labels, judge, profile)
        save_rows(rows, args.run_file)
        print(f"Saved the judge's raw facts to {args.run_file} (re-score later for free with --reuse).")
    print("\n" + format_report(build_report(rows, rule_min=rule_min, judge_min=judge_min), rule_min=rule_min, judge_min=judge_min))
    print("\n" + sweep_table(rows, rule_min))
    return 0


async def _cmd_check(_: argparse.Namespace) -> int:
    settings, profile, companies = load_settings(), load_profile(), load_companies()
    async with new_http_client() as client:
        results = await fetch_all(client, companies, settings.fetch_concurrency)
    bad = 0
    print(f"{'company':16}{'ats':11}{'open':>6}{'match':>7}   notes")
    for entry, res in sorted(results, key=lambda x: x[0].name.lower()):
        if isinstance(res, Exception):
            bad += 1
            print(f"{entry.name:16}{entry.ats:11}{'-':>6}{'-':>7}   FAILED: {type(res).__name__} {res}"[:140])
            continue
        matched = sum(1 for j in res if evaluate(j, profile).keep)
        print(f"{entry.name:16}{entry.ats:11}{len(res):>6}{matched:>7}   {entry.notes}")
    return 1 if bad else 0


def _cmd_top(args: argparse.Namespace) -> int:
    store = Store(load_settings().db_path)
    rows = store.db.execute(
        """SELECT company, title, location_raw, bucket, score, url, notified_at FROM jobs
           WHERE status = 'matched' AND closed_at IS NULL ORDER BY score DESC LIMIT ?""",
        (args.n,),
    ).fetchall()
    for r in rows:
        print(f"{r['score']:>3}  {r['company']:<14} {r['title'][:55]:<55} {r['location_raw'][:30]:<30} {r['bucket']}")
        print(f"     {r['url']}")
    print(f"\n{store.stats()}")
    return 0


async def _cmd_chat_id(_: argparse.Namespace) -> int:
    settings = load_settings()
    if not settings.telegram_bot_token:
        print("Set TELEGRAM_BOT_TOKEN in .env first, then message your bot once and re-run this.")
        return 1
    async with new_http_client() as client:
        chats = await telegram_chat_id(settings.telegram_bot_token, client)
    if not chats:
        print("No messages found. Open your bot in Telegram, press Start / send 'hi', then re-run.")
        return 1
    for chat_id, label in chats:
        print(f"TELEGRAM_CHAT_ID={chat_id}   ({label})")
    return 0


async def _cmd_test_telegram(_: argparse.Namespace) -> int:
    settings = load_settings()
    if not settings.telegram_configured:
        print("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set in .env.")
        return 1
    async with new_http_client() as client:
        await TelegramNotifier(settings.telegram_bot_token, settings.telegram_chat_id, client).send_text(
            "✅ jobagent is connected."
        )
    print("Sent.")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="jobagent", description=__doc__)
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="run one fetch/filter/notify cycle")
    run.add_argument("--console", action="store_true", help="print instead of sending to Telegram")
    run.add_argument("--no-judge", action="store_true", help="skip the LLM judge (rule-based scores only)")
    sub.add_parser("check", help="verify every company in companies.yaml and show open/matching counts")
    top = sub.add_parser("top", help="show best stored matches")
    top.add_argument("-n", type=int, default=25)
    ex = sub.add_parser("explain", help="follow one stored job through every stage and show why (for studying)")
    ex.add_argument("query", nargs="+", help="words from the company and/or title, e.g.  palantir new grad")
    ex.add_argument("--limit", type=int, default=1)
    ex.add_argument("--rejected", action="store_true", help="only show jobs the pipeline rejected (put it BEFORE the words)")
    ex.add_argument("--db", type=Path, default=None, help="database to read (default: DB_PATH)")
    es = sub.add_parser("eval-sample", help="write a CSV of real postings for you to label")
    es.add_argument("-n", type=int, default=40)
    es.add_argument("--db", type=Path, default=EVAL_DB)
    es.add_argument("--out", type=Path, default=EVAL_LABELS)
    es.add_argument("--force", action="store_true", help="overwrite an existing labels file that has answers in it")
    er = sub.add_parser("eval-refresh", help="rebuild the eval database from the live feeds (labels are kept)")
    er.add_argument("--db", type=Path, default=EVAL_DB)
    ev = sub.add_parser("eval", help="score the rules and the judge against your labels (paid unless --reuse)")
    ev.add_argument("--db", type=Path, default=EVAL_DB)
    ev.add_argument("--labels", type=Path, default=EVAL_LABELS)
    ev.add_argument("--model", default=None, help="override JUDGE_MODEL, e.g. to compare models")
    ev.add_argument("--reuse", action="store_true", help="re-score the last saved judge facts: free, no API calls")
    ev.add_argument("--run-file", type=Path, default=EVAL_RUN)
    ev.add_argument("--rule-min", type=int, default=None, help="rule-score cutoff (default: DIGEST_MIN_SCORE)")
    ev.add_argument("--judge-min", type=int, default=None, help="judge-score cutoff (default: DIGEST_MIN_SCORE)")
    sub.add_parser("telegram-chat-id", help="find your chat id after messaging the bot")
    sub.add_parser("test-telegram", help="send a test message")

    args = p.parse_args(argv)
    # Windows consoles default to cp1252, which cannot print the emoji in notifications.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    configure_logging(args.verbose)
    handlers = {
        "run": lambda: asyncio.run(_cmd_run(args)),
        "check": lambda: asyncio.run(_cmd_check(args)),
        "eval-sample": lambda: asyncio.run(_cmd_eval_sample(args)),
        "eval-refresh": lambda: asyncio.run(_cmd_eval_refresh(args)),
        "eval": lambda: asyncio.run(_cmd_eval(args)),
        "top": lambda: _cmd_top(args),
        "explain": lambda: _cmd_explain(args),
        "telegram-chat-id": lambda: asyncio.run(_cmd_chat_id(args)),
        "test-telegram": lambda: asyncio.run(_cmd_test_telegram(args)),
    }
    return handlers[args.cmd]()


if __name__ == "__main__":
    sys.exit(main())
