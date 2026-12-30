# Intraday shadow and paper jobs

[Deploy intraday PAPER jobs](../.github/workflows/deploy-intraday-paper.yml)
runs from main. Changes require a reviewed commit on that branch and a
time outside 09:15–16:15 New York time. The two jobs share an image digest.
The primary starts at 09:20 and the exit job at 09:22 on weekdays.

Start in `shadow` on a flat, idle simulator. Shadow records observations
without placing or cancelling orders. Switching to `paper` requires both
roles to show the same full trading day, readiness by 09:25, fresh broker
reads and flat receipts at the close and five minutes later. Resolve open
attempts and review flags first. The default `keep` mode updates an existing
deployment and requires a previously recorded mode.

## Protected settings

The workflow reads `INTRADAY_DEPLOY`, `INTRADAY_ACCOUNT`,
`INTRADAY_IMAGE_REPOSITORY`, `INTRADAY_IMAGE_NAME`, `INTRADAY_DEPLOY_PROVIDER`
and `INTRADAY_DEPLOYER` from environment secrets. Supply the numeric project
number in `GCP_PROJECT_NUMBER`.

`INTRADAY_DEPLOY` contains `zone` (`America/New_York`), `settings`, `primary`
and `exit`. Each role has a distinct job, scheduler, runtime identity and
invoker. The [deployment script](../scripts/deploy_intraday.py) checks the
cron expressions and account binding. The account label must match
`settings.account` and stay stable across releases. The credential reference
selects the simulator.

## Entry and exit controls

The image runs `python -m scripts.start_intraday` with role `provision`,
`primary` or `exit_only`. Provisioning checks orders from the previous
US trading session through today. It requires a flat account, no open
orders and no orders, executions or cash flows today.

The journal records `account.settlement` as `paper_t1`. PAPER buys can use
available cash less today's net sale proceeds, including manual sales.
An unknown fee reserves the gross proceeds. A fill today in any other
security reserves its full value, bought or sold. Frozen cash counts toward
equity only. Both roles read
`<root>/control/<account-id>/permit.json`. A pause survives deployment.
Keep both schedules running for exits. Monitor progress (`at`) separately
from the last broker read (`broker_at`).

The [quote probe](../.github/workflows/probe-intraday-quotes.yml) reads
paper quotes without submitting orders. Its summary compares two windows
with post-close replay. A null verdict means the evidence was incomplete.
