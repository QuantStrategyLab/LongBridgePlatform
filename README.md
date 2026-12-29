# LongBridgePlatform

LongBridgePlatform connects one automated US equity portfolio to LongBridge.
It reads balances and positions, checks orders against account limits,
reconciles broker activity and supplies facts for the daily digest.

## Architecture

The portfolio has three parts.

- **Core** uses frozen rules for monthly fund allocation. The code calls it V2.
- **Intraday** uses leveraged ETFs to go long or short the Nasdaq 100.
  It has a small fixed share and closes positions each evening.
- **Trend** holds one trend-following fund with a small fixed share.

Each part can be off, in shadow (records only), in paper (the broker's
practice account) or live. A deterministic gate decides what may run.
AI review is advisory. Cloud Scheduler runs trading schedules. People
follow the portfolio in the web console and on Telegram.

QuantRuntimeSettings provides settings and the console. QuantPlatformKit
supplies shared controls, UsEquityStrategies supplies strategy logic and
UsEquitySnapshotPipelines supplies research and shadow records. Each broker
has its own adapter. The [intraday jobs](docs/intraday-jobs.md) support shadow
and paper. The [portfolio job](docs/portfolio-job.md) runs in shadow.

Older LongBridge services still report balances and positions daily.
Their strategy schedules are paused. Keep their deployment, settings sync,
account reads and digest feeds available, including HK reporting.

## Quick start

Use Python 3.12, Git and uv. Run these commands from the repository root.
The lockfile pins the shared packages. The tests use simulated transports.

```bash
uv sync --frozen --extra test
uv run --no-sync ruff check --exclude external .
uv run --no-sync python -m pytest -q tests
```

## Configuration and local run

For a local health check, use a clean shell without broker credentials,
notification settings or cloud access. The example selects a supported
profile to load the HTTP service. It does not start a scheduler.

```bash
export RUNTIME_TARGET_JSON='{"platform_id":"longbridge","strategy_profile":"soxl_soxx_trend_income","execution_mode":"paper","dry_run_only":true,"account_scope":"PAPER"}'
export ACCOUNT_REGION=PAPER LONGBRIDGE_DRY_RUN_ONLY=true
uv run --no-sync gunicorn --bind 127.0.0.1:8080 --workers 1 --threads 1 longbridge_platform.main:app
```

In another terminal, run `curl --fail http://127.0.0.1:8080/healthz`.
This checks imports. It cannot establish broker connectivity or permission
to trade. Stop the server with Ctrl+C. Even `/dry-run` can read the broker
and write reports. Keep operational routes private.

## Security and operating limits

- Never infer live permission from a region, profile or account label.
  A dry run alone cannot establish that credentials belong to a simulator.
- Never bypass a pause, loss limit, reconciliation check or new-risk gate.
  Keep exit monitoring available when entries are paused.
- Never share command journals, risk state or execution records between accounts.
- Keep credentials, resource identifiers and account records out of Git and
  public logs. Use protected settings. Report issues through [SECURITY.md](SECURITY.md).

## Repository layout

The [runtime package](src/longbridge_platform/) contains the HTTP and job
entry points. [Scripts](scripts/) support reporting and deployment.
See the [operator guides](docs/README.md) for controls and data flows.

## Contributing

Read [CONTRIBUTING.md](CONTRIBUTING.md), the [code of conduct](CODE_OF_CONDUCT.md)
and [repository instructions](AGENTS.md) before making changes.

## License

[MIT](LICENSE)
