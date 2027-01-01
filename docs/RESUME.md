# Resume entry: Job Alert Agent

Written in the XYZ form: **accomplished X, as measured by Y, by doing Z.** Every number below was measured in this
project (source in brackets). Do not add a precision or recall figure until `jobagent eval` has produced one with its
sample size, and do not claim users, hours saved or offers: none of those exist.

Last checked: 2027-01-01 (50 employers in `companies.yaml`, 9 adapter types, 264 tests, 8,341 postings fetched in the
latest cycle).

## Entry

**Job Alert Agent** | Python, AWS Lambda, EventBridge, S3, SSM, CloudFormation/SAM, SQLite, Anthropic API, Telegram |
github.com/nuelkaiser/jobagent

- Cut each polling cycle's job-data download by about 84% (12 MB to 1.9 MB on a 1,425-posting sample) by listing postings
  without full descriptions and fetching a description only for new jobs that pass free title and location checks. [D24]
- Shrank the database copied to and from S3 on every run about 10x (63 MB to 6.5 MB) by not storing the descriptions of
  rejected postings, which nothing reads in production. [D20]
- Narrowed 8,000+ postings per cycle to a digest of at most 25 items a day, with LLM-judge spend held to about $1 a month,
  by chaining deterministic gates (title, seniority, location, visa signals) before a Claude judge that may reject a
  job only on a quote verified in the posting text. [D17, D24, run log]
- Stopped one employer from flooding the inbox (87 of 94 messages in three days were Amazon) by limiting each company to
  3 digest items and 5 notifications per rolling week, and building the digest round-robin. [D27]
- Kept state safe on a single-writer serverless design at near-zero running cost, compared with RDS, by storing SQLite
  in versioned S3 with ETag-checked writes and reserved concurrency of 1, so a crash or overlapping run can repeat an
  alert but never lose one. [D20]
- Caught a real bug before release (a company's first alerts were never counted against its budget) by writing 264
  tests test-first; added Applied / Not-for-me Telegram buttons that work by polling, with no public endpoint. [D28]

## Three-line version

- Built a serverless job-alert agent (AWS Lambda, EventBridge, S3, SSM) that polls 50 employers through 9 adapters and
  sends a ranked daily digest of at most 25 jobs to Telegram.
- Cut data downloaded per cycle by about 84% and the stored database about 10x by fetching details only for new,
  plausible jobs and not storing rejected postings.
- Held LLM-judge cost to about $1 a month with a daily cap and verified-evidence rule; 264 tests, deployed with SAM.

## Be ready to defend each number

| Claim | Where it comes from | Say this if pushed |
|---|---|---|
| 12 MB to 1.9 MB | D24, measured live on Stripe, Canonical, Okta and Moniepoint (1,425 jobs, 48 requests) | It is a sample of four boards, not every board. |
| 63 MB to 6.5 MB | D20, measured on the real database | 98% of the bytes were descriptions of rejected jobs. |
| 8,000+ postings | Lambda run summary, `fetched: 8341` | It counts open postings seen per cycle, not unique new jobs. |
| About $1 a month | The daily cap of 50 judged jobs at about $0.0006 a job | It is a ceiling set by the cap, not a billed total; check Cost Explorer before quoting the whole bill. |
| 87 of 94 | The production database, Dec 24 to 26 | Amazon's 223 jobs arrived at once, and early-career roles bypass the digest as instant alerts. |
| 264 tests | `pytest` | They cover parsing, rules, cycle logic, the handler and Telegram calls; no live AWS test. |

## Honest limits to say before they are asked

- Score weights are hand-picked and not yet calibrated; there is no measured precision. The Applied / Not-for-me taps
  are the data to fix that.
- Taps are recorded at the next 30-minute cycle, not instantly.
- Single writer by design: a web UI or webhook would need a real database first.
- Coverage is my list of employers, and 0.6% of postings on new boards pass the rules (11 of about 1,900).
- A timeout kill can repeat alerts (at-least-once delivery), which was chosen over losing them.
