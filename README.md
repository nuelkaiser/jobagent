# jobagent

Eligibility-aware software-engineering job alerts. Polls company career boards, throws away
roles you can't realistically get from Nigeria (senior, US-onsite, region-locked remote),
ranks the rest, and sends them to Telegram.

Status: fetchers (Greenhouse, Lever, Ashby, plus Morgan Stanley / JPMorgan / Goldman Sachs / Barclays /
Bloomberg adapters), store, filters, LLM judge, Telegram with Applied / Not-for-me buttons (a tap is recorded at the
next 30-minute cycle, see DESIGN D28), scheduling.
**Why things are built the way they are: see [DESIGN.md](DESIGN.md). Learning the code: see
[docs/STUDY_GUIDE.md](docs/STUDY_GUIDE.md) and try `jobagent explain <company> <title words>`.**

## Run it

```powershell
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"
copy .env.example .env          # Telegram is optional at first
.venv\Scripts\jobagent check    # verify every company; shows open vs. matching counts
.venv\Scripts\jobagent run --console   # one cycle, printed to the terminal
.venv\Scripts\jobagent top      # best stored matches
.venv\Scripts\pytest
```

### Evaluate the judge (so you can quote a real number)
```powershell
.venv\Scripts\jobagent eval-sample -n 40      # writes data\eval\labels.csv from real postings (free)
# open the CSV, fill want_alert (y/n/m) and eligible (y/n/u) for every row
.venv\Scripts\jobagent eval                   # replays the judge on your labels (paid API calls, ~cents)
.venv\Scripts\jobagent eval --model claude-sonnet-5-5   # compare another model on the same labels
```

The first `run` is a **baseline**: it records every open role and sends one digest of the best
current matches. After that you only hear about *new* roles.

## Telegram setup

1. In Telegram, message **@BotFather** → `/newbot` → copy the token into `.env` as `TELEGRAM_BOT_TOKEN`.
2. Open your new bot, press **Start**, send "hi".
3. `jobagent telegram-chat-id` prints your `TELEGRAM_CHAT_ID` → paste it into `.env`.
4. `jobagent test-telegram` should message you.

## How a job is judged (today: rules only)

1. **Title**: must look like a software role (`profile.yaml → title_include`), and not senior/staff/manager/etc.
2. **Where can I work from?** Each job gets a bucket: `REMOTE_GLOBAL`, `REMOTE_REGION_OK`,
   `REMOTE_UNSPECIFIED`, `RELOCATE_CANDIDATE` (UK/Canada/Singapore/Germany/Netherlands), `UNCLEAR`.
   Jobs that are US-only/other-country-only, or onsite outside the target countries, are dropped.
3. **Signals** (regex): sponsorship offered, existing work authorization required, early-career, years asked.
4. **Preliminary score** 0–100 → `alert` (≥75, instant message), `digest` (≥55, daily), else stored silently.

Scoring weights are in `src/jobagent/filters.py` and are **untuned placeholders**; thresholds are in `.env`.

## Config you edit

- `profile.yaml`: who you are, title/seniority rules, target locations.
- `companies.yaml`: who to poll. `pending_custom` lists companies with no public API yet (the banks, etc.).

## Deploy on the VPS (Linux, systemd)

```bash
sudo useradd -r -m jobagent && sudo mkdir -p /opt/jobagent && sudo chown jobagent: /opt/jobagent
# copy the project to /opt/jobagent (not .venv/.env/data), then as the jobagent user:
cd /opt/jobagent && python3 -m venv .venv && .venv/bin/pip install -e .
cp .env.example .env && chmod 600 .env && nano .env
.venv/bin/jobagent check && .venv/bin/jobagent test-telegram
# as root:
cp deploy/jobagent.service deploy/jobagent.timer /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now jobagent.timer
journalctl -u jobagent -n 50      # logs
```

Needs Python 3.11+. Back up `data/jobagent.db` if you care about history.
