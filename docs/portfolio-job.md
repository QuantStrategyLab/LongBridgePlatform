# Portfolio SHADOW job

The job runs the shared portfolio book on a LongBridge login and sends no
orders. Settings, operation and access rights are described in the
[portfolio job of QuantPlatformKit](https://github.com/QuantStrategyLab/QuantPlatformKit/blob/main/docs/portfolio-job.md).
The kit pin must contain `portfolio_book.job`. This page has only what is
special here.

- Deploy with [Deploy portfolio SHADOW job](../.github/workflows/deploy-portfolio.yml)
  on `main`. `PORTFOLIO_IMAGE` is the repository path of the image without
  host and project.
- `login` selects the LongPort secrets. The approval names the broker
  `longbridge`.
- Example for `adapter`:
  `{"currency": "USD", "suffix": ".US", "source": "longport", "trade_calls": 8}`.
- LongPort allows 30 trade calls in 30 seconds for one login. The intraday
  jobs use up to 28 of them, so give the book 8 and start it away from the
  intraday decisions at minutes 0 and 30. A call then waits for its share.
  The approval must accept account facts that are 90 seconds old.
- The simulator keeps old sale proceeds as unsettled for ever. On the
  simulated account settled cash is therefore the available cash less the
  gross value of today's sales. A real account uses the broker's fields.
- `echoes_tag` stays off until the probe has shown that the remark of an
  order comes back.

## Daily account report

[Deploy account reports](../.github/workflows/deploy-account-report.yml) on
`main` installs one read-only job per entry of `PORTFOLIO_REPORTS`, runs it
and schedules it. The format is in the portfolio job page of the kit.

- A real account uses its read-only login: `login` is the object with the
  token and `adapter` is `{"client_id": "<client id>", "currency": "HKD"}`.
  The client renews that token, so the job needs to read and write the object.
- The simulated account has no read-only login: `login` is `paper` and
  `adapter` is `{"currency": "USD"}`. It reports no deposits or withdrawals.
  Its balance is read in that currency, because the simulator converts at a
  fixed rate of its own.
- `currency` is used when a period has no deposit or withdrawal.
