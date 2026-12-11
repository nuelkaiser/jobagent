# Studying jobagent: how to own this codebase

You do not own code because you have read it. You own it when you can **predict what it will do before you run
it, rebuild a piece from nothing, and explain why it is shaped the way it is**. This guide is built around those three
things. It assumes you know JavaScript/TypeScript well and Python backends not yet, so Python ideas are translated.

Size check: the whole program is about 2,900 lines of source (plus ~1,500 lines of tests). That is learnable in
seven sessions of 1-2 hours.

## Ground rules

1. **Predict, run, compare.** Before every command in this guide, write your prediction down. A wrong prediction is the
   most valuable thing that can happen: it shows exactly where your model of the code is wrong.
2. **Tests are the specification.** Every behaviour has a test (`tests/`). When you do not understand a function, read its
   test first: it shows what the function is *for* with concrete examples.
3. **Break things on purpose** (section 6). You understand a safety mechanism when you have seen what happens without it.
4. **Teach it back** (section 7). If you cannot explain it without looking, you do not own it yet.
5. **Read `DESIGN.md` alongside.** The code says *what*; DESIGN.md says *why*, what was rejected, and what it costs.

## 1. The problem, from first principles

A job alert is only useful if it is **early** (people apply in the first days), **precise** (almost nothing you cannot
actually get) and **quiet** (the few good ones are not buried). For someone in Lagos the hard part is not "does my
skill set match?" but **"will this employer hire me from here?"**. So the system must:

1. **Get** postings straight from employers' career systems (earliest, structured, no scraping of social media).
2. **Throw away** most of them cheaply and deterministically (seniority, wrong role, wrong place).
3. **Judge** the survivors more carefully (an LLM reads the posting and returns *facts*).
4. **Remember** what it has already seen and told you (a database), so it only ever reports what is new.
5. **Tell** you through the right channel at the right urgency, and tell you when *it* is broken.
6. **Measure itself** against your own judgement, so "it works" is a number and not a feeling.

Everything in the code is one of those six jobs.

## 2. The map

```
companies.yaml ──▶ sources/*  (fetch listings)  ─▶ hydrate details (only NEW + passes cheap checks)
                       │
profile.yaml ──▶ filters.py (rules: title, location bucket, signals, score) ──▶ store.py (SQLite: EVERY job seen)
                       │                                                            │
                  judge.py (LLM facts → verified → score) ◀──── judge_pending ◀─────┘
                       │
                  cycle.py router ──▶ notify.py ──▶ Telegram           aws_handler.py wraps one cycle for Lambda
```

| File (lines) | Its one job | The idea to take away |
|---|---|---|
| `models.py` (87) | The shapes: `Job`, `CompanyEntry`, `Decision`, `Signals` | One normalized `Job` lets everything downstream ignore which website it came from |
| `config.py` (97) | `Settings` (from environment), `Profile` (from YAML) | Config is data, validated at load; secrets hidden from `repr` |
| `sources/base.py` (119) | HTTP with retries; `html_to_text`; JSON-LD helper | Retry only what can succeed on retry; honour `Retry-After` |
| `sources/*.py` (8 adapters) | `parse()` (pure) + `fetch()` (network) [+ `hydrate()`] | Separate pure parsing from I/O so parsing is testable without a network |
| `filters.py` (168) | Rules: `check_title`, `classify_location`, `extract_signals`, `score_breakdown`, `evaluate` | Cheap, deterministic, explainable; only drop when confident |
| `store.py` (273) | SQLite: jobs, sources (health), meta | Store *every* job incl. rejected, with the reason; "new" = key not seen before |
| `judge.py` (307) | Prompt → structured facts → verify quote → `claim_downgrade` → score | The model returns facts; code decides. Never trust a claim you cannot check |
| `cycle.py` (336) | One run: ingest → hydrate → judge → route → notify | Order, failure isolation, and at-least-once delivery |
| `notify.py` (156) | Telegram and console delivery, message formatting | Mark "sent" only after the send succeeds |
| `runner.py` (54) | Wires settings → judge → notifier → `run_cycle` | One place shared by the CLI and Lambda |
| `aws_handler.py` (144) | Lambda: secrets → pull DB from S3 → run → push DB | Single-writer state with an optimistic-concurrency check |
| `evaluation.py` (334) | Sampling, labels, confusion matrix, cutoff sweep | Collect (paid) is separate from score (free), so you can re-weight offline |
| `explain.py` (~140) | Narrate one job through every stage | A debugging and learning tool |
| `cli.py` (225) | The commands | Thin: parse arguments, call the modules above |

## 3. The seven sessions

Do them in order. Each has a goal, what to read, something to run, questions to answer *before* running, and an exercise.

### Session 1. Watch one job travel (1 hour)

**Goal:** see the whole pipeline on a single real job before reading any code.

```powershell
.venv\Scripts\jobagent explain palantir "software engineer, new grad"
.venv\Scripts\jobagent explain --rejected senior software engineer   # a rejected one (flag goes BEFORE the words)
.venv\Scripts\jobagent explain cohere web developer           # a multi-location one
```

Read: `models.py` completely (87 lines), then the output of `explain` line by line next to `filters.evaluate`.

Predict first: for `senior software engineer`, which stage rejects it, and will the later stages even run?
Then: In the Palantir output the rule score is 50 but the stored score is 90. Why? Which module overwrote it, and when?
(Hint: `cycle.judge_pending`, `store.apply_judgement`.)

**Exercise:** pick any matched job from `jobagent top` and write down, in your own words, its entire journey
in five sentences, naming the function responsible for each step.

### Session 2. The rules (2 hours)

**Goal:** understand deterministic filtering and why it is shaped as it is.

Read: `filters.py` top to bottom, then `profile.yaml`. Skim `tests/test_filters.py`: it is a table of examples.

Key ideas:
- `has()` compiles a **word-boundary regex** with lookarounds: why does "intern" not match "international"? Test it.
- `check_title` is **first rule wins**. Order matters: why is "seniority" checked before "title_include"?
- `classify_location` is a **decision ladder**, and each rung encodes a lesson from real labels (e.g. "Remote, Canada" means
  residents of Canada). Find the comment that says so.
- A score is a **list of reasons with points** (`score_breakdown`), and the total is derived from the list so the
  explanation can never disagree with the number.

Predict: what bucket does `"Hybrid - San Francisco"` get? `"Hybrid"` alone? `"Remote - Estonia"`? Run `evaluate` on
fake jobs in a Python shell or read `test_location` to check.

**Exercises**
1. Add a title term to `title_include` and see which jobs change (`jobagent run --console` on a throwaway `DB_PATH`).
2. In the Palantir `explain` output the "stack terms found" line counts `frontend` *and* `front-end` as two hits. Is that
   a bug or a choice? Propose a fix, then write the test first.
3. Why is `has(loc, ["us"])` safe but `loc.includes("us")` would not be? (Think "houston", "russia".)

### Session 3. Getting data: adapters (2 hours)

**Goal:** understand how messy outside systems become one clean `Job`.

Read: `sources/base.py`, `sources/greenhouse.py` (34 lines: the simplest), then `sources/workday.py` (pagination, facets,
hydrate), then `tests/test_sources.py` and `tests/test_bank_sources.py`.

Key ideas:
- `parse()` is pure (data in, `Job`s out). `fetch()` does the network. That split is why adapters are tested with small
  fixtures and no internet.
- **Hydration:** list cheaply, fetch heavy detail pages only for jobs that are new *and* pass the free checks. Find where
  `cycle.hydrate_new` decides that, and why it asks the store `known_keys`.
- `request()` retries timeouts, 429 and 5xx but **not** 404. Why is retrying a 404 pointless? What does `Retry-After` change?

Predict: if Barclays's listing page changes its HTML tomorrow, which test fails first, and what does the pipeline do at runtime?
(Hint: `test_barclays_parse_listing_and_detail`, `store.record_failure`, the 3-failure Telegram alert.)

**Exercise:** write a new adapter for a company on Greenhouse by editing only `companies.yaml`. Why did that require no code?

### Session 4. Memory and orchestration (3 hours: the hardest, the most important)

**Goal:** understand state, idempotency, and why alerts are never lost or doubled in normal operation.

Read: `store.py` (schema first), then `cycle.py` top to bottom, then `tests/test_cycle.py`.

Key ideas, in order:
1. **Primary key = `source:board:external_id`.** "New" simply means that key is not in the table. Everything else follows.
2. **Baseline:** the first run records everything and sends one digest; afterwards only new jobs notify. What would
   happen without it? (Roughly 10,000 messages.)
3. **Closing:** a job missing from a fetch is marked closed, **except** when the fetch returned zero jobs. Why? (An API
   hiccup would close everything.) Find that line.
4. **At-least-once delivery:** `mark_notified` is called only *after* `send_text` succeeds. What is the worst case if the
   process dies between the two? (A duplicate, never a loss: a deliberate choice.)
5. **Async:** `fetch_all` uses `asyncio.gather` with a `Semaphore`. In JS terms: `Promise.all` with a concurrency limiter
   (like `p-limit`). Why is the cap needed?

Predict: run `jobagent run --console` twice on a fresh `DB_PATH`. What does the second run print for `new=`? Then check.

**Exercises**
1. Draw, on paper, the state machine of one job row: `matched -> notified(alert|digest|baseline|duplicate)`, `rejected`, `closed`.
2. Find `fingerprint`. Two boards list the same role: what stops two alerts? Which test proves it?

### Session 5. The judge (2-3 hours)

**Goal:** understand how to use an LLM *safely* as one component.

Read: `judge.py` top to bottom, then `tests/test_judge.py`, then DESIGN.md D14-D17 and the D15 addendum.

Key ideas:
- The model returns **facts** in a typed schema (`JudgeResult`); `score_parts`/`score_from` turn facts into a score.
  Why does that matter for tuning? (You can re-weight offline with no new API calls: see `jobagent eval --reuse`.)
- **Verify, don't trust:** `verify_evidence` checks the quote exists; `claim_downgrade` checks it *supports* the verdict.
  Read the live failures listed in the D15 addendum, then try to invent a new one the guard would miss.
- **The posting is untrusted text.** Find the sentence in `build_system_prompt` that deals with it. What could a malicious
  posting try, and what limits the damage? (The constrained output schema; the guard; the worst case is one wrong score.)
- **Failure policy** (`cycle.judge_pending`): transient errors retry next cycle; refusals are recorded; billing/auth errors
  stop the cycle and alert once. Why can a model failure never drop a job?

Predict: what happens to the pipeline if the API key is invalid? (Run it with a bad key on a throwaway DB, or read
`test_billing_error_stops_calls_alerts_once_and_falls_back_to_rule_scores`.)

**Exercise:** write three fake postings (a real restriction, a preference, a destination) and push each through
`blocked_claim_is_sound` in a Python shell. Then try to write a quote that fools it, and fix the guard with a test first.

### Session 6. Delivery and operation (2 hours)

**Goal:** understand how it runs unattended and fails safely.

Read: `notify.py`, `runner.py`, `aws_handler.py`, `deploy/lambda/template.yaml`, `deploy/lambda/README.md`,
`tests/test_aws_handler.py`, `tests/test_telegram_retry.py`.

Key ideas:
- **The Telegram token is in the URL.** So an HTTP error message contains the secret. Read how `TelegramNotifier.send_text`
  avoids that (and why `raise ... from None` was *not* enough: look at `test_auth_failure_is_not_retried_and_never_reveals_the_token`).
- **SQLite in S3 is safe only with one writer.** What enforces that? (Reserved concurrency 1 in the template; the ETag check
  in `S3State.push`.) What would break it? (A web UI or webhook writing too.)
- **Why no VPC?** (A NAT gateway costs more than everything else combined.) **Why SSM, not environment variables?**

Predict: the Lambda crashes halfway through a run after sending 3 alerts. What does the next run do about those 3?
(`finally: state.push()`.) What if the *push* fails too?

**Exercise:** read `test_concurrent_writer_is_detected_and_never_overwritten` and explain, to an imaginary interviewer, what
bug it prevents and how the fake S3 simulates it.

### Session 7. Measuring quality (2 hours)

**Goal:** understand why "it seems to work" is not enough, and how to produce an honest number.

Read: `evaluation.py`, DESIGN.md sections 4a-4c, `tests/test_evaluation.py`.

Key ideas:
- **Precision** = of the jobs we alerted, the fraction you wanted. **Recall** = of the jobs you wanted, the fraction we
  alerted. Compute both by hand for the example in `test_confusion_metrics_hand_computed`.
- **Why labels from you?** Whether a job is worth alerting is your judgement; no one else can supply the ground truth.
- **Overfitting:** the rules were tuned on the same 40 labels used to score them. State, in one sentence, why that makes the
  reported number optimistic, and what you would do about it. (Fresh labels.)
- **Collect vs score:** the paid phase saves the model's raw facts; scoring with different weights is free.

**Exercise:** run `jobagent eval --reuse --judge-min 30`, then `--judge-min 50`. Predict the direction of precision and recall
change *before* running. Explain the tradeoff.

## 4. Python for a JS developer (cheat sheet)

| JavaScript / TypeScript | Python in this codebase |
|---|---|
| `async`/`await`, `Promise.all` | `async def`/`await`, `asyncio.gather`; `asyncio.run(main())` starts the loop |
| `p-limit` | `asyncio.Semaphore(n)` used as `async with sem:` |
| zod schema + inferred type | `pydantic.BaseModel` (validates at runtime, `model_dump()` to dict) |
| string union `'a' \| 'b'` | `Literal["a", "b"]` |
| `T \| null` | `T \| None` |
| `class` + `constructor` + `this` | `class` + `__init__` + `self` |
| plain object / interface | `@dataclass` (a class that generates `__init__`) |
| `obj?.k ?? d` | `obj.get("k", d)` |
| `arr.map/filter` | list comprehension `[f(x) for x in xs if cond]` |
| `try/finally`, `using` | `try/finally`, `with open(...) as f:` |
| `new RegExp` | `re.compile(r"...")` (note the `r` raw-string prefix) |
| `JSON.parse/stringify` | `json.loads/dumps` |
| `Jest`, `beforeEach`, `jest.spyOn` | `pytest`, fixtures, `monkeypatch` |
| `better-sqlite3` | built-in `sqlite3` |
| `npm run` scripts | `[project.scripts]` in `pyproject.toml` -> the `jobagent` command |
| types checked by `tsc` | type hints are **not enforced** at runtime (only pydantic validates) |

Two Python-isms to know: `from __future__ import annotations` lets annotations refer to things defined later; and indentation
*is* the syntax (no braces).

## 5. Katas: rebuild a piece from nothing

This is the strongest way to own code. For each: delete the function body (keep the signature), rewrite it **without
looking**, and run the matching tests until green. Then diff against the original and ask why each difference exists.

| Kata | Tests that specify it | What it teaches |
|---|---|---|
| `filters.has` | `test_word_boundaries` | regex lookarounds, escaping |
| `filters.check_title` | `test_title` | first-match-wins ordering |
| `sources/base.html_to_text` | `test_html_to_text_handles_escaped_greenhouse_html` | double-escaped HTML |
| `sources/base.request` (retry) | `tests/test_http_retry.py` | what is and is not worth retrying |
| `store.Store.upsert_jobs` | `tests/test_cycle.py` | idempotency |
| `cycle.is_alert` | `test_early_career_*` | routing rules |
| `judge.verify_evidence` | `test_verify_evidence_is_*` | normalisation before comparing |
| `aws_handler.S3State.push` | `test_concurrent_writer_*` | optimistic concurrency |
| `evaluation.Confusion` | `test_confusion_metrics_hand_computed` | precision, recall, divide-by-zero |

Rule: if you get stuck for more than 20 minutes, read the test again, not the answer.

## 6. Break it on purpose (predict first)

| Experiment (on a throwaway `DB_PATH`) | What do you think happens? | Where to look |
|---|---|---|
| In `cycle.ingest`, make an empty fetch close every job | ? | `store.close_missing` and its guard |
| Call `mark_notified` *before* `send_text` | ? | `_send_alerts_and_digest`; `test_failed_notification_is_retried_not_lost` |
| Set `FETCH_CONCURRENCY=1`, then `=50` | ? | `fetch_all`; run time and failures |
| Put a wrong `ANTHROPIC_API_KEY` in the environment | ? | `is_fatal_api_error`, `judge_pending` |
| Remove `from None`/the sanitising in `TelegramNotifier` and force a 401 | ? | `test_auth_failure_is_not_retried_and_never_reveals_the_token` |
| Delete `data/jobagent.db` and run twice | ? | baseline logic, `meta` table |

After each: restore the code and re-run the tests. **Do `git init` and make a first commit before starting these**
(the folder is not a repository yet), so restoring is one command: `git checkout -- <file>`.

## 7. Teach-back questions (can you answer without looking?)

Answer each out loud in 60-90 seconds. The pointer says where the answer lives.

1. Why poll career sites instead of scraping LinkedIn or X? *(DESIGN D2)*
2. Why is the first run special, and what would happen without that? *(D7, cycle baseline)*
3. Why store jobs the rules rejected? *(D6)*
4. Why does the LLM return facts instead of a score? What did that buy you in practice? *(D14, `eval --reuse`)*
5. A quote exists in a posting but still misleads the model's verdict. Give two real examples and say how the code defends. *(D15 addendum)*
6. What are the judge's failure modes, and which of them can drop a job? *(D16)*
7. Why can SQLite in S3 work here, and exactly what would break it? *(D20)*
8. Walk through what happens if Telegram is down for two hours. *(cycle, notify, at-least-once)*
9. Why did Morgan Stanley's site start returning HTTP 429, and what did you do and *not* do about it? *(D21; the bot-wall decision, D12)*
10. How do you know the system works? Give a number, its sample size, and its biggest caveat. *(4a, 4b)*
11. The reported 96%/96% was tuned on the same labels. Why is that optimistic, and how would you fix the evaluation? *(4a)*
12. Where could a secret leak in this system, and what stops each path? *(D12, D20, story 9)*
13. Why is a hard timeout on Lambda worse than a long one, and what did you set? *(template comments)*
14. What is the cost model, what did you measure, and what is still an estimate? *(D20)*
15. What would you do first if asked to add an application tracker, and why does the hosting design stop you from just doing it? *(D20 "cannot do")*

## 8. What you should say plainly (and not over-claim)

- The judge has been run on 33 labeled postings and one full live run, not at scale. The 96%/96% number is from rules tuned on
  that same sample.
- The Lambda deployment is tested against fake AWS clients and a linter, not yet on real AWS.
- Many career endpoints are undocumented internal APIs; they can change without notice.
- The code was written with AI assistance; your ownership claim rests on your being able to do sections 5-7 above.

## 9. You own it when...

- [ ] You can draw the data flow from memory and name the function at every arrow.
- [ ] You can predict `explain`'s output for a job you pick, before you run it.
- [ ] You rebuilt at least four katas from section 5 with tests green.
- [ ] You can answer fifteen of the teach-back questions without notes.
- [ ] You changed something real (a new company, a new rule, a new guard) and wrote the test first.
- [ ] You can list three weaknesses of the system and what you would do about each.
