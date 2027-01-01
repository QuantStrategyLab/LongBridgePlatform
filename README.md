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
supplies shared controls, QuantStrategies supplies strategy logic and
QuantResearch supplies research and shadow records. Each broker
has its own adapter. The [intraday jobs](docs/intraday-jobs.md) support shadow
and paper. The [portfolio job](docs/portfolio-job.md) runs in shadow.

A read-only job reports the balances and positions of each account daily,
including Hong Kong accounts.

## Quick start

Use Python 3.12, Git and uv. Run these commands from the repository root.
The lockfile pins the shared packages. The tests use simulated transports.

```bash
uv sync --frozen --extra test
uv run --no-sync ruff check --exclude external .
uv run --no-sync python -m pytest -q tests
```

## Configuration

Each job reads its settings from one JSON environment variable. The guides
list the fields. Running a job can contact the broker or write private data.
Use the offline tests for local checks.

## Security and operating limits

- Never infer live permission from a region, profile or account label.
  A dry run alone cannot establish that credentials belong to a simulator.
- Never bypass a pause, loss limit, reconciliation check or new-risk gate.
  Keep exit monitoring available when entries are paused.
- Never share command journals, risk state or execution records between accounts.
- Keep credentials, resource identifiers and account records out of Git and
  public logs. Use protected settings. Report issues through [SECURITY.md](SECURITY.md).

## Repository layout

The [runtime package](src/longbridge_platform/) contains the broker adapters
and the intraday job. [Scripts](scripts/) start, deploy and check the jobs.
See the [operator guides](docs/README.md) for controls and data flows.

## Contributing

Read [CONTRIBUTING.md](CONTRIBUTING.md), the [code of conduct](CODE_OF_CONDUCT.md)
and [repository instructions](AGENTS.md) before making changes.

## License

[MIT](LICENSE)
