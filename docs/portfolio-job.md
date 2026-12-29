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
- `echoes_tag` stays off until the probe has shown that the remark of an
  order comes back.
