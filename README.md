# LongBridgePlatform

LongBridgePlatform runs US equity profiles from `UsEquityStrategies` through
LongBridge broker connectivity and regional dry-run and live controls.
It also reads balances, positions and account facts for the HK, SG and paper
accounts and publishes daily reports.

> Investing involves risk. This project does not provide investment advice and is for education, research, and engineering review only.

## What this repository is

LongBridgePlatform is QuantStrategyLab's LongBridge execution layer for US equities. It consumes strategy profiles and snapshot artifacts published by the strategy and snapshot repositories and translates them into LongBridge-compatible orders, notifications, and reconciliation reports.

Strategy research and eligibility decisions live outside this repository.

## QSL architecture role

- **Layer**: `runtime-platform`.
- **Responsibility**: LongBridge US equity execution and account reporting.
- **Owns**: LongBridge connectivity, regional runtime settings, dry-run/live controls.
- **Consumes**: UsEquityStrategies, snapshot artifacts, QuantPlatformKit, QuantRuntimeSettings.
- **Must not**: own strategy research logic or store credentials in Git.

## Runtime boundary

- Loads only runtime-enabled strategy profiles exposed by the strategy packages.
- Handles broker/API connectivity, dry-run checks, notifications, and deployment settings.
- Must keep credentials in GitHub Secrets, cloud secret stores, or the broker-specific secret system, never in Git.
- Should start with dry-run or paper mode before any live order path is enabled.
- The account new-risk gate consumes an explicit account snapshot first and the
  current portfolio status second. It does not derive production drift from a
  shared research PerformanceStore: absent optional drift is not fabricated,
  while missing required account inputs and review, critical, or invalid
  evidence remain fail-closed for new buys.

`GET /account-snapshot` is a separate, read-only diagnostic and stays disabled
unless `LONGBRIDGE_ACCOUNT_SNAPSHOT_ENABLED=true` is set exactly. It returns
currency-specific cash, broker-reported balance rows (`currency`, `net_assets`,
`total_cash`), quantity-only positions, redacted known non-terminal
orders from the bounded seven-day read, and a known recent-execution count.
Order statuses are normalized from SDK enums to uppercase names. Only known
working states (including pending submission, replacement, cancellation and
partially filled orders) enter `known_non_terminal_orders_7d`; filled, canceled,
rejected, expired, partially withdrawn and unknown statuses are excluded. The
response is always partial: the SDK read is non-atomic and does not prove a
stable broker account ID, a unique account writer, complete open orders or
executions, fees, market value, or independently reconciled equity. Balance rows
come from the same existing `account_balance` read, apply to SG/HK/paper, and
are not summed across currencies or used in stable reconciliation digests.
Missing or non-finite balance values reject the snapshot without affecting the
separate reconciliation endpoint. The endpoint grants no recovery,
live-trading, order, token-refresh, notification, or reporting authority.
Access retains the service's existing Cloud Run IAM and internal ingress
protection; deploying and enabling this endpoint is a separate operational step.
Set `LONGBRIDGE_ACCOUNT_SNAPSHOT_STABLE_BINDING=true` to emit a
`deployment_scope_stable` binding hashed only from immutable `project_id`,
`service`, `account_scope`, and optional `region`. Revision rolls and Secret
`:latest` rotations then keep the same binding ID; an empty revision or token
version is accepted in this mode, while a missing immutable field fails closed
to `unavailable`. The default (unset, malformed, or anything other than
`true`, case-insensitive after trimming whitespace) keeps `deployment_scope_token_version` and its existing rotation
behavior; switching modes changes the binding ID and requires updating
downstream binding pins once. When collection fails, the endpoint still returns
the redacted `account_snapshot_collection_failed` 503, and logs only `scope`, a
closed category (`snapshot_data_invalid`, `broker_token_expired`,
`broker_auth_rejected`, `broker_upstream_timeout`, `collection_error`), and the
exception type name.

## Intraday PAPER jobs

Dispatch **Deploy intraday PAPER jobs** on protected main with a reviewed
full commit and `mode=shadow`. Run outside 09:15–16:15 New York time. Repeat
with `mode=paper` after both roles were ready by 09:25 on the same full
trading day with fresh broker reads, no unresolved review or attempt and
flat receipts at close and five minutes later. The workflow provisions
each mode once on an idle, verified flat simulator. Both roles share a
digest and read the account permit at `<root>/control/<account-id>/permit.json`.
A pause survives a deployment. Keep both schedules running for exits.
For a later code update, dispatch without inputs: this keeps the deployed
mode and uses the head of main. It fails before the first deployment.

Set these secrets in the protected `longbridge-paper` environment:

| Secret | Content |
| --- | --- |
| `INTRADAY_DEPLOY` | The JSON below |
| `INTRADAY_ACCOUNT` | Path-safe label of the simulator, letters, digits, `.`, `_` and `-` only. It equals `account` in the JSON and in the control repository |
| `INTRADAY_IMAGE_REPOSITORY`, `INTRADAY_IMAGE_NAME` | Dedicated image repository, and the image name below `longbridgeplatform/` |
| `INTRADAY_DEPLOY_PROVIDER`, `INTRADAY_DEPLOYER` | Identity provider and deployer used by this workflow only |

The label only names storage folders and must stay the same. The credential
reference selects the real simulator. This synthetic deployment uses USD
cents and seconds. Supply the numeric Secret Manager project as
`GCP_PROJECT_NUMBER`.

```json
{
  "zone": "America/New_York",
  "settings": {
    "root": "gs://<bucket>/demo", "account": "<account-id>", "credential": "<paper-token-reference>",
    "cap": 2000, "daily_limit": 40, "reserve": 100, "round_trip": 2, "last_trade": 60, "window": 60
  },
  "primary": {
    "job": "demo-primary", "scheduler": "demo-open", "cron": "20 9 * * 1-5",
    "runtime": "<primary-identity>", "invoker": "<primary-invoker>"
  },
  "exit": {
    "job": "demo-exit", "scheduler": "demo-backup", "cron": "22 9 * * 1-5",
    "runtime": "<exit-identity>", "invoker": "<exit-invoker>"
  }
}
```

The image runs `python -m scripts.start_intraday` with `provision`, `primary`
or `exit_only`. Each job receives `INTRADAY_SCOPE=PAPER`, the numeric
`GCP_PROJECT_ID`, `LONGBRIDGE_PHYSICAL_ACCOUNT_ID` and `INTRADAY_SETTINGS`
including the mode, revision and permit URI. Without a URI the launcher
uses the mode-local permit. Give each identity read access to the PAPER
secrets, permit and both status objects, create-only journal writes with
read and list, and replacement rights only on its status. Monitor progress
(`at`) separately from complete reads (`broker_at`). Shadow sends no
orders or cancellations. Missing permission blocks entries.

The deployer needs only these rights:

| Resource | Rights |
| --- | --- |
| Both jobs | Get, create, update, run with overrides, read and set the access policy, list and read executions and operations |
| Both timers | List, get, create, update, pause, enable |
| Image repository | Read and write |
| Four job and timer identities | Act as |
| `control/<account-id>/permit.json` and `release.json` | Read, create, replace |
| `shadow/`, `watch/` and the first journal entries | Read |

Every identity that reads storage also needs to list object names in the
bucket. Without it a missing object looks like a refused read.

## Runtime notification policy

Runtime-composed cycles keep healthy no-order success and successful dry-run
previews quiet, including previews whose existing `action_done` is true. Real
pending/submitted/filled order facts keep their current delivery. Explicit
blocked/rejected/unknown states, reconciliation or data errors, and plugin-load
errors remain attention-worthy in both live and dry-run cycles. A bare unknown
`no_execute` is not a healthy result; the explicit research
`no_order=true` + `execution_authorized=false` contract remains non-executing.
Only a known queued command plus `waiting_window` explains the normal durable
command wait. The existing explicit `notify_no_trade_cycles` opt-in on manually
constructed configs is retained for compatibility; the runtime composer sets it
false. It does not opt successful previews back into delivery.

The classifier reads structured facts and an appended, default-empty notification
reason tuple. Existing small-account, negative-cash, and pending-sell-release
blocks supply that tuple without changing execution. Account-new-risk attention
keeps its existing transition-key dedup path instead of gaining another cycle
message. Order hooks, issue notifications, execution markers/claims, strategy
and risk decisions, quantity/state, and scanner alerts-only policy are unchanged.

Final execution-report persistence failures in `src/longbridge_platform/http_routes.py`
(re-exported by `src/longbridge_platform/main.py`) are logged rather than
sent through a dedicated issue notification. Marker and durable-command
persistence failures have their existing issue notifications. Explicit
`validation_only` callers already request a silent cycle sink, and V7 validation
also mutes issue notifications. These isolated validation paths keep their existing behavior;
attention classification here is not proof that those sinks deliver errors.

When a runtime target is intentionally paused (`RUNTIME_TARGET_ENABLED=false`),
`emit_archived` returns `status="target_disabled"` without reading reports or uploading
by default. Setting `LONGBRIDGE_EMIT_PAUSED_RECEIPT=true` opts into writing a single
explicit paused candidate row (`schema_version="qsl.digest_candidates.v1"`,
`actually_ran=false`, `execution_status="not_run"`, `reason_code="paused"`,
`order_count=null`, `fill_count=null`, `cycle_count=0`, `field_status` marking orders
and fills `"unknown"`) for the previous SGT window date and returning `status="paused"`
with zero broker or archive-report reads. It fails closed if `RUNTIME_TARGET_ENABLED` is
not `"false"`, if candidate or marker store prefixes are missing, or if candidate state
already records real runs (`notification_paused_contradicts_runs`); conversely,
`persist_candidate` refuses to record runs on top of a paused receipt for the same window
(`candidate_non_execution_conflict`). Residual limitation: because the paused path
deliberately performs zero `EXECUTION_REPORT_GCS_URI` archive reads, it cannot detect an
out-of-band execution report whose candidate-state write previously failed; only enable
`LONGBRIDGE_EMIT_PAUSED_RECEIPT=true` on targets whose scheduler and runtime execution
are confirmed disabled.

## Direct vs snapshot-backed profiles

Direct runtime profiles can usually run from market history or portfolio state. Snapshot-backed profiles need a current artifact bundle from the matching snapshot pipeline before this platform should execute them. The platform should not invent strategy eligibility; it should consume the status and artifacts published by the strategy and snapshot repositories.

## Deploy safely

1. Configure secrets and runtime variables outside Git.
2. Run the workflow or service in dry-run mode.
3. Review generated orders, logs, notifications, and reconciliation output.
4. Confirm rollback steps and artifact versions.
5. Enable scheduled or live execution only after the above checks are clear.

## Repository layout

- `src/longbridge_platform/`: installable runtime package (`application/`, `entrypoints/`, `notifications/`, `strategy/`, `main.py`, and strategy and runtime policy modules).
- `config/`: public non-sensitive runtime-target manifest.
- `tests/`: unit, contract, and regression tests.
- `docs/`: runbooks, design notes, evidence, and integration contracts.
- `.github/workflows/`: CI, scheduled jobs, release, or deployment workflows.
- `scripts/`: operator scripts and local helpers.
- `research/`: research configs and non-live candidate artifacts.

## Quick start

```bash
uv sync --frozen --extra test
uv pip check
uv run --no-sync ruff check --exclude external .
uv run --no-sync python scripts/check_qpk_pin_consistency.py
uv run --no-sync python -m pytest -q
```

The [intraday quote probe](.github/workflows/probe-intraday-quotes.yml) observes PAPER quotes on a regular US session. It reads the existing PAPER credentials and never submits orders. Each window runs `scripts/probe_intraday_quotes.py --from HH:MM --until HH:MM --checkout <engine-checkout>` in New York time and prints `intraday-summary.json`. The job summary compares both windows with post-close replay. A null verdict means the evidence was incomplete.

## Useful docs

- [Documentation index](docs/README.md)
- [`docs/runtime-target-manifest.md`](docs/runtime-target-manifest.md): public runtime-target manifest contract, dynamic workflow matrix rendering, and Environment enablement boundary
- [Configurable display names](docs/display-names.md)

## Community and security

- See [CONTRIBUTING.md](CONTRIBUTING.md) for pull request scope, local verification, and documentation expectations.
- Follow [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) for maintainer and contributor conduct.
- Report credential, automation, broker, exchange, or cloud-resource vulnerabilities through [SECURITY.md](SECURITY.md); do not open public issues for secrets or live-execution risk.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). AI assistants and maintainers follow [AGENTS.md](AGENTS.md).

## License

See [LICENSE](LICENSE).
