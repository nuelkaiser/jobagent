# jobagent: design decisions

Purpose of this file: for every non-obvious choice, record **what** was chosen, **why**, **what was
rejected**, and **what it costs**. If you cannot explain a section in your own words, read the code it points to
until you can. An interviewer will pick the weakest-looking decision, so the weaknesses are listed too.

## 1. The problem, stated from first principles

A job alert is only useful if it (a) arrives **early**, (b) contains almost no **roles I can't get**, and (c) doesn't
**bury** the few good ones. Three consequences drive everything below:

| Requirement | Consequence |
|---|---|
| Early | Poll the source of truth (company career systems), not aggregators that lag by days. |
| Few unreachable roles | The central question is *"will this employer hire me from Lagos?"*, not just "does my skill set match?". Most noise for this candidate is eligibility, not skills. |
| Don't bury the good ones | Rank, tier the delivery (instant / daily digest / silent), and never message when there is nothing new. |

**Non-goals (deliberate):** auto-applying (a wrong application is costly and irreversible; alerts are not), a web UI
(Telegram is the interface), covering every company (a curated list beats a noisy crawl).

## 2. Architecture

```
companies.yaml ─▶ adapters (fetch listings) ─▶ [hydrate details: new + passes cheap checks only]
                                                   │
profile.yaml ─▶ hard filters + eligibility bucket + signals + score ─▶ SQLite (every job, incl. rejected)
                                                   │
                         router: alert / daily digest / silent ─▶ Telegram      (health alerts too)
```

Code map: `sources/*` adapters · `filters.py` judgement rules · `store.py` persistence · `cycle.py` orchestration ·
`notify.py` delivery · `cli.py` entry points.

## 3. Decisions

### D1. Treat eligibility as a first-class concept (`filters.classify_location`)
- **Chose:** every job is bucketed (`REMOTE_GLOBAL`, `REMOTE_REGION_OK`, `RELOCATE_CANDIDATE`, `UNCLEAR`, ...) and
  region-locked or non-target-onsite jobs are dropped with a stored reason.
- **Why:** it removes the largest source of noise for this candidate, and a stored reason makes every drop auditable.
- **Rejected:** a single keyword "match score" (what the reference project did) - it ranks jobs I can never get highly.
- **Cost:** location strings are free text. Rules will be wrong sometimes (see D8, §5).

### D2. Read employers' own career systems; don't scrape aggregators, LinkedIn or X
- **Chose:** public JSON boards (Greenhouse, Lever, Ashby) plus bank career platforms (Workday, Oracle HCM,
  Goldman's GraphQL, Barclays/TalentBrew, Bloomberg/Avature).
- **Why:** structured data, stable-ish schemas, no login, first to show a posting. Scraping LinkedIn/X needs accounts,
  breaks constantly, and violates their terms. (An earlier prototype tried X scraping; it was dropped for these reasons.)
- **Cost:** many of these endpoints are *undocumented internal APIs* that can change without notice. Mitigated by
  parser tests built on real response shapes (D13) and per-source health alerts (D10).

### D3. A curated company list, not a crawl (`companies.yaml`)
- **Why:** the target is "employers that hire internationally". A curated list has high precision and every source can
  be verified. Discovery of *new* employers is a separate, later problem.
- **Cost:** I only see companies I thought of. The list is the project's real moat and its main blind spot.

### D4. Adapter pattern + one normalized `Job` (`sources/`, `models.py`)
- **Why:** everything downstream (filters, store, router) is written once against `Job`. Adding a source = one file.
- **Platform adapters over per-company adapters:** Workday and Oracle HCM host thousands of employers. Writing the
  adapter once and passing `host/site/tenant` as config means Morgan Stanley and JPMorgan are config, and so would be
  Citi, Arm, etc.
- **Cost:** the abstraction is shaped by the 8 sources I looked at; a 9th may not fit (e.g. one needing login).

### D5. Two-phase fetch: cheap listing, then "hydrate" details (`cycle.hydrate_new`)
- **Problem:** bank listings have titles/locations but no descriptions; Barclays detail pages are ~560 KB each.
  Fetching ~600 of them every cycle would be slow and rude to their servers.
- **Chose:** fetch the listing; request details **only** for jobs that are (1) new to the DB and (2) pass the free
  title/location check. Steady state: a handful of detail requests per cycle instead of hundreds.
- **Failure behaviour:** if a detail call fails the job is kept and judged on title+location (losing a job is worse
  than judging it on less information).
- **Cost:** a job is judged once, on first sight. If a posting is edited later (e.g. sponsorship added) we don't notice.

### D6. SQLite; store every job including rejected ones (`store.py`)
- **Chose:** one file, `jobs` table keyed `source:board:id`, with status, reason, bucket, score, signals.
- **Why:** zero ops on a small VPS; transactional; and keeping *rejected* jobs with reasons lets me audit and tune
  filters offline ("why did I never see X?"). It also makes "new job" detection a primary-key lookup.
- **Rejected:** Google Sheets (reference project) - no transactions, rate limits, full-sheet reads, row-number races.
  Postgres - operational weight with no benefit for one user and a few thousand rows.
- **Cost:** single writer. Fine for one cron-driven process; would need Postgres for multi-user.

### D7. Polling every ~30 min, "new" = unseen primary key, plus a baseline run
- **Why polling:** career sites offer no webhooks. 30 min is a balance between earliness and being a polite client.
- **Baseline:** the first run would otherwise "discover" ~10,000 existing jobs and spam the chat. It records
  everything and sends *one* digest of the best current matches; afterwards only genuinely new jobs notify.
- **Closing jobs:** a job missing from a successful fetch is marked closed, **except** when the fetch returned zero
  jobs (more likely an API hiccup than a company closing everything).

### D8. Cheap deterministic filters first; drop only when confident (`filters.py`)
- **Asymmetry:** a false negative (a good job silently dropped) is far worse than a false positive (one extra message).
  So rules drop only on clear evidence; ambiguity (`UNCLEAR`, `REMOTE_UNSPECIFIED`) is kept and flagged.
- **Why before any LLM:** in a live run, ~97% of jobs (about 10,000 fetched → about 240 kept) died on
  title/seniority/location for free. The LLM (planned) only sees survivors, which bounds cost and latency.
- **How I tuned it:** by reading *what was rejected* in real data, not by guessing. That found real false negatives
  (e.g. "Software Engineer, Security" dropped by an over-eager "security" exclusion; banks titling graduate programmes
  "Technology Analyst"). Each became a regression test.
- **Scope is a profile decision, not a code one:** the target is frontend / full-stack / product roles on a JS-TS stack
  plus early-career programmes. Backend-only and other-language roles are filtered by `title_include` (no bare
  "developer"/"backend") and an *off-stack* rule: a title naming Java/Python/Go/C++... is rejected **unless** it also
  names the candidate's stack ("Full Stack Software Engineer II - Java, React" stays). I started broader (generalist SWE)
  and narrowed on request; because scope lives in `profile.yaml`, widening it again is a config change.
- **Cost:** rules are English-only and keyword-based. They can't read "must be based in the EU" buried in paragraph 9.
  A generic title like "Software Engineer" reveals no stack, so those pass the title gate and rely on the score
  (React/TypeScript hits) to rank; the LLM judge is meant to do better.

### D9. Signals are regex *flags*, not verdicts (`extract_signals`)
- `sponsorship` / `requires_work_auth` / `early_career` / `min_years`. Sponsorship text is searched **after removing
  negations** - otherwise "no visa sponsorship" contains "visa sponsorship" and would count as an offer.
- Both can be true at once (Barclays says both); the LLM judge is meant to resolve that. The score uses them only as
  nudges.

### D10. Delivery tiers, and what "notified" means (`cycle.py`, `notify.py`)
- **Tiers:** instant alert (score ≥ 75, or any early-career role in a place I can work from), daily digest (≥ 55),
  otherwise silent. Early-career bypasses the score because those roles are the most reachable *and* close fast.
- **Delivery semantics:** a job is marked notified **only after** Telegram confirms. If sending fails it retries next
  cycle (at-least-once). The cost is a possible duplicate if the process dies between send and DB write; I chose a
  duplicate over a lost alert.
- **Health:** 3 consecutive failures of a source → one Telegram alert (not one per cycle).
- **Dedupe across boards:** `fingerprint` = hash(company, title, location), so the same role on two systems alerts once.

### D11. Isolation: one broken source must never stop the run
Per-company try/except in `fetch_all`; per-job try/except around hydration; sources fetched concurrently behind a
semaphore. The failure is recorded, not raised.

### D12. Be a polite, honest client
Identifiable User-Agent, small delays between pages, low hydration concurrency, retry with backoff on 429/5xx.
`careers.bloomberg.com` is behind a bot-challenge wall; I **did not** try to bypass it. I used Bloomberg's openly
served Avature portal, whose `robots.txt` allows `/careers`. Secrets live in `.env` (git-ignored); the Telegram bot
token is never logged (httpx request logging is turned down because URLs contain it).

### D13. Testing strategy
- Pure `parse(...)` functions per adapter, tested against fixtures **shaped like the real responses** I captured; a
  site redesign shows up as a failing test instead of silently missing jobs.
- Cycle tests use a fake notifier and a stubbed fetch: baseline, new-job alert, retry after failed send, cross-board
  dedupe, digest-once-per-day, close handling, source-failure alert, hydration rules.
- **Honest note:** some of the most valuable bugs were found by running against live data, not by tests (a Windows
  console crash on an emoji; the "Associate" grade wrongly counted as early-career; an alert rule that never ran
  because an earlier score cutoff removed the job first). Tests were added after each.

### D14. The LLM returns *facts*; code computes the score (`judge.py`)
- **Chose:** the model fills a schema (eligibility verdict, a quote, `stack_fit` 0-10, `seniority_fit` 0-10, early-career
  flag, red flags, a one-line summary). `score_from()` combines them with weights in code.
- **Why:** asking a model for "a score out of 100" gives unstable, uncalibrated numbers you can't tune. Facts are
  checkable; the combination is deterministic, unit-tested, and can be re-weighted on the eval set without touching the prompt.
- **Cost:** the weights are still hand-picked until calibrated on labels (see D19).

### D15. Eligibility claims must carry a verbatim quote that I verify (`verify_evidence`)
- **Problem:** the costly error is a wrong eligibility call ("blocked" when it isn't, or the reverse), and models
  confidently invent justification.
- **Chose:** a REMOTE_OPEN / SPONSORED / BLOCKED verdict needs a quoted phrase; code checks the quote really occurs in the
  posting (case/whitespace/quote-insensitive). Unverifiable claim → demoted to `UNCLEAR`. Only a *verified* BLOCKED can
  reject a job, and the quote is stored as the reason, so every LLM-driven drop is auditable.
- **Cost:** a correct paraphrase fails verification and is treated as unclear (safe direction: the job is kept).

**D15 addendum: a verbatim quote is necessary, not sufficient (`claim_downgrade`).** The first live run of the whole
pipeline showed the model quoting real text that did not support its verdict. Real examples, each now a regression test:
"This role will be based in Glasgow" cited as the reason a UK role was BLOCKED (a destination is not a restriction);
"Palantir is *particularly interested in* applicants with the right to work in Singapore" used for both BLOCKED (a
preference is not a requirement) and SPONSORED_RELOCATION (no sponsorship is mentioned); "Remote Germany" cited for
REMOTE_OPEN (one country is not "open"); and the bare word "Singapore" cited as a sponsorship offer. Two layers fix this:
the prompt now separates hard requirements from preferences and destinations, and code checks that each positive or
negative claim's quote actually contains the right kind of cue, else the verdict is downgraded (BLOCKED to UNCLEAR,
SPONSORED_RELOCATION to RELOCATION_UNSPECIFIED, REMOTE_OPEN to UNCLEAR), always toward keeping the job. Replaying
the guard over 164 stored real verdicts changed 4, all correct. Place detection is structural ("Remote - <Place>",
"based in <Place>") so it works for countries not in any list. It remains a heuristic: a polite model can still be wrong in
ways no regex sees, which is why alerts show the quote.

### D16. Failure policy for the judge (`cycle.judge_pending`)
| Failure | Behaviour | Why |
|---|---|---|
| Timeout / 5xx / 429 | leave the job unjudged; retried next cycle | transient |
| Refusal / unusable output | record `{"error": ...}`; never retry | would loop forever |
| Auth or **billing** error | stop calling for this cycle, alert Telegram **once**, use rule scores | every further call is doomed |
| Any failure | the job is never dropped; rule decision stands | a down API must not silence the alerts |
- Each job is judged exactly once (cost is bounded by the number of *new* jobs), and `JUDGE_MAX_PER_CYCLE` caps spend.

### D17. Untrusted input and privacy
- Postings are copied from the open web, so they may contain instructions aimed at AI systems. The prompt marks the
  posting as untrusted data and tells the model never to follow it; the constrained output schema limits what an
  injection could change. Name, email and phone are **not** sent, only the experience summary and location.

### D18. Model choice is a measurement, not a belief
- Default is a small, cheap model (`claude-haiku-5-5`) because this is classification over short documents at volume.
  `JUDGE_MODEL` and `jobagent eval --model X` let me compare models on the *same labels*: pick the cheapest that holds
  the quality. Low effort is requested (`output_config.effort = "low"`): the task needs reading, not long reasoning.
- Cost is bounded structurally: only rule-survivors are judged, once each.

### D19. Evaluation design (`evaluation.py`)
- A hand-labeled sample (`want_alert`, `eligible`) of real postings, ~25% of them jobs the rules *rejected*, so I can
  measure what the rules wrongly drop (recall), not only what they wrongly let through.
- Three predictors are scored on the same labels: **rules only**, **judge only**, **rules → judge (what runs live)**.
  That answers "does the LLM stage earn its cost?" with data. Also reported: false blocks (the costly error), the share
  of verified quotes, and cost per 1,000 jobs.
- **Limits:** ~40 labels is a small, noisy sample (± ~15 points). Labels are one person's judgement, written by the
  person the system serves, which is the right ground truth but not an independent one.

### D22. A duplicate is "told about recently", not "told about ever" (`DUPLICATE_WINDOW_DAYS`, default 90)
- **Bug found by reading the code against the hiring cycle:** the fingerprint (company + title + place) check had no time limit.
  Banks re-open the same programme every season under a new id with the same title, so next year's posting would have been
  silently dropped as a "duplicate" forever. Reproduced by a failing test first (310 days later: no alert).
- **Rule now:** a role you were notified about inside the window is a duplicate (two boards, a re-listing); older than that
  it is a new opening. Copies suppressed as duplicates do not extend the window, so only real notifications count.
- **Why 90:** longer than any re-listing of one live posting, shorter than a season. A guess, tunable by setting; titles that
  carry the year ("2027 ...") never collided in the first place.

### D23. A hard spend ceiling for the judge: `JUDGE_MAX_PER_DAY` (default 50, about $1/month)
- **Problem:** the only protection was "stop when Anthropic says the balance is empty" (D16), which tells you after the fact,
  and `JUDGE_MAX_PER_CYCLE` (300) allows ~14,400 calls a day in the worst case. A site format change letting thousands of
  postings through the rules would be bounded only by the balance.
- **Design:** count verdicts stored since 00:00 UTC (`store.judged_since`, so it survives restarts and needs no new table) and
  judge at most the remainder. Measured cost is ~$0.0006 per job (632k input + 74k output tokens for 164 jobs), so 50/day is
  about 1,500/month. The cap is a **job count, not dollars**: a price table in the code would go stale.
- **At the cap:** jobs keep their rule scores and are still announced; the rest are judged the next day. One Telegram notice per
  UTC day. This is the same fallback as a billing error (D16), reached deliberately.
- **Order:** jobs you have not been told about are judged first, then by rule score, so the budget is spent where a verdict can
  still change what you receive. Already-announced jobs are still judged afterwards (the record stays complete, and a transient
  failure is retried).
- **Limits:** a first-ever run judges at most 50 of the baseline's ~160 jobs per day. Transient API failures are not counted
  (they are retried), so a flapping API could exceed the cap slightly. The Anthropic Console spend limit remains the real backstop.

### D24. Adding sources: dry-run every candidate through `profile.yaml` first, and be honest about the yield
- Before adding a company I probe its public board, then run its real postings through `evaluate` (no database, no
  Telegram, no judge). 38 of ~60 candidate boards existed; ~1,900 open jobs, **11 passed (0.6%)**. Most of the loss is
  the seniority gate (60-80% of a typical board) and the title gate; location rejects are a small share.
- Consequence: more sources of the same kind raise the *stock* of matches a little (about 133 to about 144) and the daily
  *flow* by a fraction of a job. The honest levers are the seniority policy (a profile decision, not a code one) and
  sources that actually hire from Africa. So I kept the three African employers (Moniepoint, Jumia, Luno) although none
  has a matching role today, and skipped the 24 boards with zero passes.
- A slug that returns 200 is not proof it is the right company (`mercury`, `gemini`, `ramp`, `oyster` were other
  businesses or US-only). Identity is checked by looking at locations and job URLs before adding.
- Cost of the list: Greenhouse is fetched with `content=true`, so every cycle downloads every description (the existing
  boards already total well over 100 MB per cycle; the new ones add about 12 MB). Lambda memory is fixed, not elastic; the
  peak is set by the largest boards fetched at the same time (Anthropic, 11 MB), which none of the new ones exceed.
- **Fixed the same day:** Greenhouse is now listed *without* `content=true` and has a hydrator (`GET .../jobs/{id}`), so
  descriptions are fetched only for new jobs that pass the free title/location checks (`hydrate_new`, the bank approach).
  Measured live on Stripe + Canonical + Okta + Moniepoint (1,425 jobs, 44 matched): 48 requests, 1.9 MB, versus about
  12 MB before; every matched job still had its description. Known jobs are never re-fetched, and `upsert_jobs` only
  refreshes `last_seen_at` for them, so nothing stored is overwritten. Trade-off: a failed detail fetch keeps the job with
  no description (judged on title + location) and it is never re-fetched, the same behaviour as the banks. `jobagent check`
  now evaluates listings without descriptions, so its match counts ignore description-based signals.

### D25. Amazon: a custom adapter, and three things its first live run exposed
- amazon.jobs serves a JSON feed (`/en/search.json`; robots.txt disallows only `/internal`). The listing already holds the
  description and the qualifications, so no per-job call. Quirks found by probing, each pinned by a test: the `country[]`
  spelling is silently ignored (I first mis-reported a worldwide count as "UK jobs"), repeating `country=` does not combine
  countries, so there is one request series per country; `is_intern` / `university_job` were empty on every job, so early
  career is recognised from the title; the readable country name is only inside the `locations` JSON ("GBR" alone means
  nothing to the location rules). Measured: 223 software jobs in GBR/CAN/SGP/DEU/NLD, 1.9 MB, polled about hourly.
- **Title gap:** Amazon writes "Software Dev Engineer", which the title gate did not accept, so its internships ("2027 Software
  Dev Engineer Intern") would have been silently dropped. Fixed with one `title_include` entry.
- **Signal bug:** every Amazon posting says "Are 18 years of age or older"; `extract_signals` read that as 18 years of
  experience and took 20 points off the early-career roles. Age phrases are now excluded.
- **Flood protection:** 115 of Amazon's 223 jobs pass the rules (mostly Canada, score 40-44). Added `DIGEST_MAX_ITEMS`
  (default 25): the digest sends the best N by score and leaves the rest un-notified for the next day, so adding a source
  cannot bury the list and nothing is lost. Cost: a good new job can queue behind older ones with a higher score.

### D27. One company must not fill the inbox: per-company limits and a higher bar (min score 55)
- **What went wrong:** a new source (Amazon) arrived with 223 jobs, 115 passed the rules, and the best-first digest cap
  (D25) was filled by it three days running: 87 of 94 messages in a week were one company. Raising the score bar alone
  does not fix this (measured on what was actually sent: at min score 60 the digest would have been 12 items, all Amazon,
  because the score ranks jobs, not companies). Also, big employers limit how many roles you may apply to at once, so
  sending every opening of one company every day has no use.
- **Rule:** each company gets a *weekly budget* of notifications (`COMPANY_MAX_PER_WEEK`, default 5, rolling 7 days,
  instant alerts and digest items share it) and at most `DIGEST_MAX_PER_COMPANY` (default 3) per digest. The digest is
  built round-robin (the best job of every company, then every company's second best...) so the top of the message always
  shows variety. What does not fit stays un-notified and is sent when the budget frees up; nothing is dropped. 0 turns
  a limit off. `DIGEST_MIN_SCORE` default raised 40 to 55 as a volume dial (user's choice).
- **Honest limits:** this counts notifications, not applications; I cannot know what you applied for, and the 5 a week is
  the user's rough estimate, not a published rule. Quoted per-company application rules (for example "3 jobs per 30 days"
  at Google, "10 active" at Amazon) came from an unverified summary and are not encoded; they would be per-company
  overrides once verified. The real fix is Applied / Not-for-me buttons (next step): applied jobs count against the
  hiring-season allowance, and skipped jobs never come back.
- A bug the tests caught while building this: a company with no earlier notifications was missing from the budget, so
  its first batch of alerts was never counted down. The budget is now a `defaultdict` that starts everyone at the limit.

### D28. Applied / Not-for-me buttons: poll Telegram, no webhook
- **Why:** the agent cannot know what you applied for or what you thought of a match (D27), and every precision figure
  needs labels. Each alert carries two buttons under *Open posting*; each digest entry is numbered and gets its own pair
  of buttons under the message. A tap replaces that job's buttons with "Applied — undo" or "Not for me — undo".
- **How:** every cycle calls `getUpdates` (only `callback_query`), records the label on the job (`jobs.label`,
  `labeled_at`), stores the next update id in `meta.tg_update_offset`, then redraws the message. Callback data is
  `a|s|u:<row id>[:<digest number>]`, under Telegram's 64-byte cap; a job key is not, hence the SQLite row id.
- **Why polling and not a webhook:** a webhook needs a public endpoint (API Gateway or a Function URL) and, because the
  database lives in S3 with one writer (D20), a second writer racing the cycle. Polling adds no AWS parts and keeps the
  single writer. **Cost: a tap is recorded at the next cycle, within 30 minutes**, so the button changes after a delay.
  Telegram usually refuses the pop-up answer by then (the tap has expired); the redraw is a separate call and does not
  depend on it.
- **Safety:** only taps from the configured chat are accepted (anyone can message a bot). Recording is idempotent, the
  offset is saved after the labels, so a crash re-reads and re-applies the same taps harmlessly. Two taps on one digest
  message are applied to one running copy of its buttons, because Telegram keeps only the last edit. A failed read is
  logged, never an alarm, and never stops the cycle.
- **What it does not do yet:** the label changes no later decision. An applied or skipped job was already notified, so it
  never returns, and it already counts in the company's weekly budget (D27). No per-company *application* cap exists:
  the quoted big-tech rules are unverified. The labels are the data for that, for calibrating the score, and for the
  application tracker (phase 2c).

### D26. What the agent looks for: both programmes and full-time entry roles
- Decision (2026-12-24): internships/graduate programmes **and** full-time entry-level roles. The seniority gate already
  encodes it: early-career terms always pass; plain "Software Engineer" and level I/II pass (3.5 years fits); Senior, Staff,
  Principal, Lead, Manager, Director, VP, architect, numbered levels 3-5 and Salesforce's SMTS/LMTS/PMTS are out.
- Programmes have year rules (graduation year, "penultimate year") that rules cannot judge; the LLM judge flags a mismatch
  with the 2027 graduation as a red flag rather than dropping the job.

### D21. Be a polite client: per-source polling intervals (`min_interval_minutes`)
- Banks do not need polling every 30 minutes, and Morgan Stanley's site (behind Cloudflare) started answering with an
  anti-bot page (HTTP 429, no `Retry-After`) after repeated test runs. Retrying harder is pointless and I will not try to
  evade it. Each bank now has `min_interval_minutes` (about hourly; Morgan Stanley about every 2 hours), counted from the last
  *attempt*, so a failing source is not retried every cycle either. Values are set just under the target (55, 115) so schedule
  jitter cannot skip a whole extra cycle. Side benefit: shorter runs. Cost: a new bank posting can take up to ~1-2 hours to
  appear, which is acceptable for roles that stay open for weeks.
- Separately, retries now honour `Retry-After` (capped) and hydration concurrency is configurable per company.

### D20. Hosting: AWS Lambda on a schedule, SQLite kept in S3 (`aws_handler.py`, `deploy/lambda/`)
- **Reasoning from the workload:** one cycle takes about two minutes every 30 minutes (~7% duty cycle), and nothing connects
  *to* the app (Telegram is outbound, there is no UI). So an always-on server mostly bills idle time. Lambda bills the
  ~2 minutes.
- **Cost model:** 1,440 runs/month x measured 123 s x 0.5 GB = ~89,000 GB-seconds, against Lambda's free allowance of
  400,000 GB-s/month (a third-party figure, confirm on AWS's page): about 22% of it. Break-even is ~555 s per run, so there is
  ~4.5x headroom. Compute is therefore ~$0; the remaining cost is S3 (a ~7 MB object), logs, and the LLM judge. This was an
  *estimate* from measured local timing: real Lambda duration/memory (512 MB gets a fraction of a vCPU) is unmeasured.
- **State:** the SQLite file is pulled from S3 at the start and pushed at the end. Safe only with a **single writer**: the
  function has reserved concurrency 1, and `push` aborts (`StateConflict`) if the object's ETag changed during the run.
  S3 versioning (3-day expiry) lets me roll back a bad write.
- **Database size:** 98% of the original 63 MB was the descriptions of *rejected* jobs, which nothing reads in production.
  Not storing them gave 6.5 MB (measured), cutting the transfer ~10x. (`STORE_REJECTED_DESCRIPTIONS=false` on Lambda only.)
- **Secrets** live in SSM Parameter Store (SecureString) and are read through an allow-list of three names. The handler never
  reads a `.env`, and `Settings` hides secret fields from `repr`, because a test failure once printed a real bot token.
- **No VPC:** a VPC-attached Lambda needs a NAT gateway (~$30+/month) to reach the internet; this one does not need a VPC.
- **Failure behaviour:** notification failures raise *after* the state is saved, so the CloudWatch Errors alarm (optional
  email) fires and the next scheduled run retries the still-unmarked jobs. No automatic Lambda retries (they would only
  repeat the same failing call within seconds).
- **Rejected alternative: Lightsail/EC2 ($5-7/month).** Simpler (SQLite on a local disk, my systemd files work as written)
  but ~$60+/year for a machine that is idle 93% of the time.
- **What this design cannot do:** a second writer (a web UI, a Telegram webhook, an application tracker) breaks the
  single-writer assumption and would need a real database (DynamoDB or Postgres) behind `store.py`. That is a deliberate,
  known boundary of this choice, not an oversight.
- **First real deploy (2026-12-18, eu-west-2) - what the estimates got wrong:**
  1. *Concurrency limit:* a new account's total Lambda concurrency is 10 and AWS refuses a reservation that leaves fewer than
     10 unreserved, so `ReservedConcurrentExecutions: 1` failed the stack. It is now the `ReservedConcurrency` parameter
     (0 = none) until a quota increase is granted. Without it, single-writer safety rests on the 900 s timeout being shorter
     than the 30-minute schedule and on the ETag check.
  2. *The ETag check worked, but the schedule fires at creation:* the first scheduled run started ~45 s after the stack
     existed and overlapped my manual first run. The loser refused to save (`StateConflict`), so the database stayed correct,
     but it had already sent its Telegram messages: duplicates. That is the at-least-once trade-off in action.
  3. *Measured:* 81 s per cycle (estimate 123 s), peak memory 436-446 MB of 512, hence 768 MB now. Morgan Stanley (429 from a
     home connection) fetched fine from AWS; JPMorgan answered HTTP 302 from AWS. Not worked around.
- **Verification so far:** the handler is unit-tested against fake S3/SSM clients (state conflicts, crash-safe push,
  first-run, secret allow-listing, no `.env`), the package builds for Linux arm64 without Docker, and the template passes
  `cfn-lint` in two regions (the linter was shown to catch planted errors). **Not yet done: an actual deploy**, so IAM,
  SSM decryption and the real Lambda duration are untested against AWS.

## 4a. Measured so far (rules only; the judge has not been run on the live API yet)

Sample: 40 real postings, labeled by hand (24 wanted / 16 not; 10 of the 40 were jobs the rules had rejected).

| Rules version | Digest cutoff | Precision | Recall | Notified |
|---|---|---|---|---|
| first version | 55 | 100% | 58% | 14 |
| first version | 40 | 82% | 96% | 28 |
| after label-driven fixes | 40 | 96% | 96% | 24 |

- The hard filters lost **0 of 10** wanted jobs among the rejected ones; all misses were low *scores*, not rejections.
  The score barely ranked jobs (unwanted 37-50, wanted down to 35), so a high cutoff mostly discarded good jobs.
- **Caveat that matters:** the fixes were made after reading these same 40 labels, so the last row is performance on the
  data I tuned against, not a held-out estimate. A fresh labeled sample is needed to confirm it. n=40 is also small
  (roughly +/- 15 points on any one figure).
- Your `want_alert` and `eligible` labels agreed on 33 of 40 rows (the one real conflict had the note "not sure of the
  location"): whether a job is wanted is mostly whether it is reachable, which supports making eligibility the core.

## 4b. Measured so far: the LLM judge (claude-haiku-5-5, live API)

Same labeled sample; 33 of the 40 postings were still available when the evaluation database was rebuilt. Cutoff 40.

| Predictor | Precision | Recall | Notified |
|---|---|---|---|
| rules only | 100% | 95% | 18 |
| judge only (first weights) | 100% | 68% | 13 |
| judge only (reachability-weighted) | 100% | 89% | 17 |
| rules -> judge (what runs live) | 100% | 89% | 17 |

- **The judge did not beat the rules on this sample.** At best it matches them on precision and is slightly lower on
  recall. The rules were tuned on these very labels and the judge was not, so this comparison favours the rules;
  a fresh labeled sample is the real test. What the judge adds regardless: a quoted reason for each eligibility call,
  a one-line summary in the notification, and a veto path for cases the rules cannot see.
- **The first weights were wrong, and the labels showed why.** Stack fit (worth up to 40 points) did not separate wanted
  from unwanted jobs (wanted roles averaged 3.7/10, Java/Python ones included), while eligibility separated them almost
  perfectly (all 10 BLOCKED + 4 UNCLEAR among the unwanted; none eligible). Re-weighting so reachability dominates took
  recall from 68% to 89% with **no new API calls**, because the model returns facts, not a score (D14).
- **Eligibility calls:** 22/23 correct where the judge committed (it abstained on 5/28). Its one "false block" is
  Cloudflare "Bengaluru (Hybrid)", where the quote is genuinely in the posting, so the label, not the judge, is probably
  wrong. 19/20 evidence quotes verified.
- **Cost:** about $0.57 per 1,000 postings judged (~$0.02 for 33), measured from the API's token counts at the
  provider's listed prices. Each job is judged once, so steady-state cost is tiny.
- **Caveat:** weights were chosen after seeing these labels; n=33 is small (about +/- 15 points). Treat as a direction,
  not a result.

## 4c. First full live run (local, judge on, real Telegram)

- 9,825 jobs fetched from 34 companies, 164 matched, all 164 judged with 0 failures: **$0.10**, ~5.5 minutes end to end
  (about 2.5 minutes of it judging). A second, steady-state run sent nothing and skipped the 5 bank sources, as designed.
- Reading the *content* of the messages (not just counting them) found three classes of judge mistake (D15 addendum):
  wrong blocks, unsupported sponsorship claims, and "open remote" for single-country roles. All were fixed and verified by
  re-judging the affected postings live (a few cents) and by replaying the stored verdicts offline.
- Still unverified: judge quality on a fresh labeled sample after these changes, and Morgan Stanley at the real cadence.

## 4. Stories worth telling (each is a real bug found and fixed)
1. *Alert rule never fired:* pending jobs were filtered by digest score **before** the early-career rule ran. The test
   I wrote for the rule failed; fix was to evaluate the rule first.
2. *"Associate" ≠ early career:* at banks it is a mid-level grade; counting it produced false instant alerts.
3. *Negated sponsorship:* "no visa sponsorship" matched the "visa sponsorship" pattern. Fixed by stripping negations first.
4. *Silent data loss risk:* treating an empty fetch as "everything closed" would have closed every job on one API blip.
5. *Billing outage looks like a bug:* the first live call to the API returned HTTP 400 "credit balance is too low" (not
   a 401). A naive loop would have fired hundreds of doomed requests every cycle. Billing/auth errors are now detected,
   stop the cycle's calls, and alert once (D16).
8. *Counting alerts is not the same as reading them:* the first live run "worked" (right counts, no errors), but reading
   the two instant alerts showed one claiming sponsorship that the posting never offered and one calling a
   Germany-only remote role "open". A model that cites real quotes can still reach wrong conclusions from them.
9. *My own test leaked a secret:* a failing assertion printed a settings object that held a real bot token, because the
   test had loaded the real `.env`. Fixed at the root: settings hide secret fields from `repr`, the Lambda handler never
   reads a `.env`, and tests inject their environment explicitly.
6. *The labeling sample found a rule bug immediately:* Goldman postings with location "N/A" were dropped as "not a
   target location"; unknown should be kept as unclear.
7. *Labels exposed two wrong assumptions in the location rules:* (a) "Hybrid - San Francisco" was treated as an unknown
   location because the vague word "hybrid" matched anywhere in the string; a named place must win. (b) "Remote, Canada"
   was bucketed as eligible remote, but it means residents of Canada: 0 of 5 such roles were applicable. They now get
   their own bucket and a lower rank (kept, not dropped, since a posting may offer sponsorship).

## 5. Known weaknesses and next steps (say these before they're asked)
- **Score weights are hand-picked** (rules in `filters.py`, judge weights in `judge.score_from`). They get calibrated on the
  labeled set; until then thresholds are guesses. Next after that: 👍/👎 feedback buttons to keep calibrating.
- **Rule-based eligibility is shallow** (see D8 cost); the judge is the real fix, *if* the eval shows it is.
- **Undocumented endpoints can break;** only parser tests and health alerts protect me.
- **Goldman/JPMorgan job URL formats are unverified** (their sites return 200 for any ID), so links may need a fix.
- **Judged once on first sight** (D5); edited postings aren't re-evaluated.
- **Coverage = my company list** (D3).
- **No measured quality number yet.** The evaluation tooling exists (D19) but needs the labels. Don't claim a precision or
  recall figure until `jobagent eval` has produced one, and quote it with its sample size.
- **The judge has been run live on 33 labeled postings only** (section 4b), never yet in the scheduled pipeline on a
  full feed. Prompt-injection resistance (D17) is by design and unit-tested for prompt content, not red-teamed.
- **Upstream rate limits are real:** Morgan Stanley returned HTTP 429 on both its listing and its detail pages during
  repeated test runs minutes apart. Fixes made: retries now honour `Retry-After` (capped at 30 s) and MS hydrates one page
  at a time (`hydrate_concurrency: 1`). Not yet verified at the real 30-minute cadence; persistent failure is reported to
  Telegram after 3 cycles.
- **Single-writer state (D20):** adding anything that writes concurrently (UI, webhook, tracker) requires moving off
  SQLite-in-S3 first.

## 6. Resume framing (accurate claims only)
- "Built an eligibility-aware job-alert pipeline polling 30+ employers (8 ATS/career-platform adapters incl. Workday,
  Oracle HCM, GraphQL) into SQLite, with Telegram alerting." - true.
- "Reduced ~10,000 open roles to ~hundreds of candidates with deterministic filters before ranking." - true; the exact
  precision is unmeasured, so don't state one.
- Mention the engineering judgement: two-phase fetching, at-least-once delivery, failure isolation, robots-respecting
  scraping. Be ready to explain D5, D6, D8, D10 without the doc.
