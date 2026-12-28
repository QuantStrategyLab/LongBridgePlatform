# Runtime targets and write controls

[The manifest](../config/runtime_targets.manifest.json) lists targets for
deployment and monitoring. A row identifies a service, region, environment,
profile and account scope. Secret references identify settings. Keep values
in protected configuration.

## Check a target offline

Run from the repository root to validate the inventory and render the paper
heartbeat matrix. Keep the output private.

```bash
uv run --no-sync python scripts/render_runtime_target_matrix.py --profile heartbeat --target paper
```

The matrix profiles are `heartbeat`, `guard`, `lifecycle` and `sync`.
They include disabled rows and omit the manifest's `enabled` flag.
With `--target all`, the optional `--mode` filter selects paper, live or
shadow rows. The manifest cannot start a strategy.

The [runtime guard](../.github/workflows/runtime-guard.yml) checks for
drift against environment settings. The service loads `QSL_RUNTIME_TARGET_JSON`
or `RUNTIME_TARGET_JSON`. Supply one consistent definition. It must identify
the LongBridge platform, strategy profile and `dry_run_only` setting.
`LONGBRIDGE_DRY_RUN_ONLY=false` cannot override a dry-run target.
Keep broker identity separate from the target's execution mode.

## Deployment and pauses

[Deploy Cloud Run](../.github/workflows/sync-cloud-run-env.yml) separates
image and environment changes from traffic and scheduler changes.

- The legacy path stages updates without traffic. A traffic shift requires
  `shift_traffic_to_commit=true` and admission checks.
- `scheduler_enabled_action` defaults to `preserve`. Explicit `pause` and
  `resume` actions read back the managed jobs. With the default action,
  new jobs are paused. Keep older strategy schedules paused.
- Image-only staging targets one service. The notification overlay path
  verifies the [pinned patch](../release-overlays/daily-notification/runtime.patch)
  and build provenance. The SG snapshot path has separate checks.
- The console can dispatch [candidate application](../.github/workflows/apply-paper-candidate.yml).
  It keeps the V7 paper target paused. `GET /v7-paper-application-loaded`
  reads the loaded binding. Legacy sync refuses to overwrite that binding.

## Paper verification

`POST /paper-command-consumer` requires an isolated paper target with
dry-run enabled and `LONGBRIDGE_DURABLE_EXECUTION_COMMAND_PAPER_CONSUMER_ENABLED`.
The consumer checks release identity, risk receipts, holdings and quotes.
It simulates accepted proposals without submitting broker orders.
Keep `LONGBRIDGE_EXECUTION_COMMAND_CLOUD_URI` separate from report storage.

`LONGBRIDGE_STRATEGY_RISK_STATE_PAPER_ENABLED` enables persistence of a
strategy's risk transition only in dry-run mode. The transition must match
the account scope and profile. Keep its state store separate from commands.
