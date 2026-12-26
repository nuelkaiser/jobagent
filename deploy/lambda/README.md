# Deploying jobagent to AWS Lambda

Runs one pipeline cycle every 30 minutes. Cost is expected to be roughly $0-1/month (see DESIGN.md D20 for the
arithmetic and what was measured). Nothing here is reachable from the internet: it only makes outbound calls.

```
EventBridge Scheduler --(every 30 min)--> Lambda (arm64, 512 MB, concurrency 1)
                                            |-- reads secrets  <- SSM Parameter Store (SecureString)
                                            |-- pulls/pushes   <-> S3 object  jobagent.db   (the SQLite database)
                                            `-- calls          -> company career sites, Anthropic API, Telegram
```

## 0. Prerequisites (one time)

1. An AWS account. **Do not use the root user for day-to-day work**: create an IAM Identity Center user or an IAM user
   with permissions for CloudFormation, Lambda, S3, IAM roles, SSM, SNS, CloudWatch and EventBridge Scheduler.
2. Install the **AWS CLI v2** and the **AWS SAM CLI**. Then `aws configure` (or `aws sso login`) and pick a region
   (any is fine; latency does not matter for this workload).
3. Python 3.11+ with this project's venv (for the build step).

## 1. Store the secrets (never in the template, the package, or a command line)

Use the AWS console: **Systems Manager -> Parameter Store -> Create parameter**, type **SecureString**, standard tier
(free), with these exact names:

| Name | Value |
|---|---|
| `/jobagent/TELEGRAM_BOT_TOKEN` | your bot token (use a freshly generated one if the old one was ever printed or shared) |
| `/jobagent/TELEGRAM_CHAT_ID` | your chat id |
| `/jobagent/ANTHROPIC_API_KEY` | your API key (optional: without it the pipeline uses rule-based scores only) |

(The console avoids putting the secret in your shell history. If you use the CLI instead, read the value from a file:
`aws ssm put-parameter --name /jobagent/TELEGRAM_BOT_TOKEN --type SecureString --value file://token.txt`, then delete the file.)

Only those three names are ever read; anything else under `/jobagent` is ignored.

## 2. Build the package

```powershell
python deploy/lambda/build.py        # -> build/lambda  (about 23 MB; Linux arm64 wheels, no Docker needed)
```

The build refuses to continue if a `.env`, database or key file ended up in the package.

## 3. Deploy

```powershell
sam deploy --template-file deploy/lambda/template.yaml --stack-name jobagent `
    --capabilities CAPABILITY_IAM --resolve-s3 --parameter-overrides AlertEmail=you@example.com
```

`AlertEmail` is optional but recommended: it creates an alarm that emails you if the function errors (a crash, a state
conflict, or notifications failing). Confirm the subscription email AWS sends you.

The state bucket has `DeletionPolicy: Retain`, so deleting the stack never deletes your history.

## 4. First run (the baseline digest)

```powershell
aws lambda invoke --function-name <FunctionName from the stack outputs> --cli-read-timeout 700 out.json
sam logs --stack-name jobagent
```

The first run records every open job and sends **one** digest of the best current matches to Telegram. In the log, find the
`REPORT` line and check `Max Memory Used` and `Duration`: if memory is above about 400 MB, raise `MemorySize` in the template.

After that the schedule takes over. Check the logs after an hour to see runs at the 30-minute mark.

## 5. Guard rail on cost

In the AWS console create a **Budget** (Billing -> Budgets): monthly cost budget of about $5 with an email alert at 80%.
That catches a mistake (a wrong schedule, a VPC with a NAT gateway) long before it is expensive.

## Looking at the production database

```powershell
aws s3 cp s3://<StateBucketName>/jobagent.db data/prod.db
$env:DB_PATH = "data/prod.db"; python -m jobagent top
```

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `AccessDenied` on the first run | The role needs `s3:ListBucket`; without it S3 answers 403 instead of "not found" for a missing object. The template grants it. |
| `StateConflict` error | Something else wrote `jobagent.db` during a run. Reserved concurrency 1 should prevent two cycles; check for manual uploads. The run refuses to overwrite (the database is safe), but it may already have sent its Telegram messages, so you can see duplicates. |
| I changed a parameter's *default* in `template.yaml` (for example `DigestMinScore`) and the function still uses the old value | `sam deploy` keeps the value a parameter had at the last deploy; a new default only applies to a new stack. Pass it explicitly: `--parameter-overrides ... DigestMinScore=55`, then check with `aws lambda get-function-configuration --query Environment.Variables`. |
| Deploy fails: "decreases account's UnreservedConcurrentExecution below its minimum value of [10]" | New AWS accounts have an account-wide limit of 10 concurrent executions and AWS will not let a reservation leave fewer than 10 unreserved. Deploy with `ReservedConcurrency=0`, request an increase in Service Quotas (Lambda, "Concurrent executions"), then redeploy with `ReservedConcurrency=1`. |
| Two runs at once right after the first deploy | The schedule fires about a minute after the stack is created. Do not invoke by hand during the first minutes; upload the seed database only after checking the logs. |
| `Judge paused` in Telegram | Anthropic credits ran out or the key is invalid. Alerts continue with rule-based scores. |
| Sources failing (HTTP 429) | A career site rate-limited us. It is retried with backoff and reported in Telegram after 3 failed cycles. |

## Tear down

```powershell
sam delete --stack-name jobagent
# the bucket is retained on purpose: empty and delete it by hand if you really want the history gone
```
