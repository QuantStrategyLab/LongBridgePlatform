# Daily reporting and alerts

The [execution report heartbeat](../.github/workflows/execution-report-heartbeat.yml)
checks recent reports and prepares records for the QuantRuntimeSettings
daily digest. Account snapshots can run separately from strategy checks.
The HK and SG paths also support read-only external cash flow sync.

## From reports to the digest

[The heartbeat wrapper](../scripts/with_heartbeat_digest_binding.py) runs
the heartbeat check or the digest exporter. For an enabled single target
with missing digest settings, it checks the revision serving all traffic.
It rejects identity conflicts and changes in traffic during the read.
Keep account and destination bindings private.

The exporter reads `EXECUTION_REPORT_GCS_URI` for the completed window
ending at 06:00 Singapore time. It writes candidates to
`DIGEST_CANDIDATES_GCS_URI`. A missing report for a due session is an
error. Unknown order and fill counts stay unknown.

Disabled targets normally skip export. With
`LONGBRIDGE_EMIT_PAUSED_RECEIPT=true`, a disabled target can record
`actually_ran=false` and `reason_code=paused` without reading the broker
or reports. Use this only when execution is paused. Conflicting stored
runs block the receipt.

The heartbeat also calls `scripts.publish_daily_runtime_projection`.
Paper publication requires both `RUNTIME_DAILY_PROJECTION_ENABLED` and
`RUNTIME_DAILY_SYNC_ENABLED`. HK and SG publication uses the first attempt
with `as_schedule` enabled. These records do not trigger trading.

## Monitoring

[Runtime Target Lifecycle](../.github/workflows/runtime-target-lifecycle.yml)
checks service and scheduler health. For an enabled paper target with
`RUNTIME_CYCLE_HEALTH_ENABLED=true`, it publishes cycle observations to
the configured `/api/internal/runtime-cycle-health-source` endpoint.

Order uncertainty, risk escalation and authentication failures need prompt
attention. A stored digest candidate cannot confirm Telegram delivery.
Display names come from the bundled [mapping](../src/longbridge_platform/notifications/display_names.json)
with optional `QSL_DISPLAY_NAMES_JSON` overrides. Never use a display label
as an account identifier, execution key or deduplication key.
