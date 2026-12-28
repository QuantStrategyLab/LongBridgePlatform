# Read-only account snapshots

`GET /account-snapshot` requires `LONGBRIDGE_ACCOUNT_SNAPSHOT_ENABLED=true`.
The endpoint reads cash by currency, broker balances, positions and a
bounded seven-day order and execution history. A successful response is
partial. The reads are non-atomic and cannot establish complete order
history, a unique writer or permission to trade. A blocked or failed read
returns HTTP 503. Keep the service behind its access controls.

## Source identity

The default `deployment_scope_token_version` binding changes with the
service revision or token version. With
`LONGBRIDGE_ACCOUNT_SNAPSHOT_STABLE_BINDING=true`, the service uses
`deployment_scope_stable` and binds the project, service, account scope
and optional region. Switching modes changes the expected binding ID.
The Python history readers validate the ID for either kind.

The [internal snapshot verifier](../config/hk_snapshot_verification.workflow.yaml)
uses OIDC and requires the versioned binding. It defaults to HK and also
accepts `SNAPSHOT_VERIFICATION_SCOPE=SG`. Each scope needs its own protected
origin and binding. With the archive settings supplied, it writes a digest
candidate with equity and holdings. It cannot infer trades from positions.

## Daily collection

The [heartbeat](../.github/workflows/execution-report-heartbeat.yml) calls
[the recorder](../scripts/record_daily_account_snapshot.py) when
`ACCOUNT_HISTORY_RECORDING_ENABLED=true`. Collection has a separate switch
from strategy execution. `ACCOUNT_HISTORY_OBSERVATION_MODE` selects the path.

- `scheduler_archive` (default) validates and triggers the probe job, then checks its
  archived observation. A temporary resume of a paused probe requires
  schedule checks and restoration of the pause.
- `archived_only` reads existing history and checks freshness and source.
- `independent_get` verifies the project, region, URL and single serving
  revision before sending the audience token. Internal ingress requires
  an internal observer. Never open ingress to make collection work.

Keep `ACCOUNT_HISTORY_SERVICE_URL` and
`ACCOUNT_HISTORY_EXPECTED_SOURCE_BINDING_ID` in protected settings.
`ACCOUNT_FACTS_SYNC_ENABLED=true` allows publication to the configured
`ACCOUNT_FACTS_SYNC_URL` with a dedicated token. A stored observation and
an acknowledged sync are separate outcomes. Preserve original timestamps
and currencies. Never replace missing facts with zero.

## Paper observation

The `scripts.paper_observation` collector reads the authenticated snapshot
and writes create-only daily records. Its `verify` command writes a health
receipt only. The watchdog checks for missing snapshots and heartbeats and
can send Telegram alerts. Both roles use the bundled trading calendar.
The internal HTTP entry point accepts `POST /tick` for the configured role.
