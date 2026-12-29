"""LongBridge session of the portfolio job. Run as python -m scripts.start_portfolio ROLE."""

from datetime import datetime
from types import SimpleNamespace

from longport import openapi as sdk
from quant_platform_kit.portfolio_book import job

from longbridge_platform.application.intraday_broker import NY, require
from longbridge_platform.application.portfolio_broker import PortfolioBroker, Settings, closes
from scripts.probe_portfolio_broker import probe
from scripts.refresh_longport_access_token import (
    APP_KEY_SECRETS, APP_SECRET_SECRETS, TARGET_SECRETS, decode_token_expiry_unix,
)

READS = ("account_balance", "stock_positions", "history_orders", "today_orders", "history_executions",
         "today_executions", "cash_flow", "order_detail")


def adapter(cfg):
    return Settings(simulated_account=TARGET_SECRETS[cfg.login] == TARGET_SECRETS["paper"], **cfg.adapter)


def trade(login):
    """The configuration of the login and the reads of its trade side."""
    token = job.secret(TARGET_SECRETS[login])
    at = job.now().astimezone(NY)
    require(datetime.fromtimestamp(decode_token_expiry_unix(token), NY)
            > max(at, at.replace(hour=16, minute=10, second=0, microsecond=0)), "expiry")
    config = sdk.Config(job.secret(APP_KEY_SECRETS[login]), job.secret(APP_SECRET_SECRETS[login]), token,
                        enable_print_quote_packages=False)
    context = sdk.TradeContext(config)
    return SimpleNamespace(**{name: getattr(context, name) for name in READS}), config


def session(login):
    reads, config = trade(login)
    return reads, sdk.QuoteContext(config)


def connect(cfg, settings, state):
    return PortfolioBroker(*session(cfg.login), settings, now=job.now, state=state)


def check(cfg, settings, funds, report):
    probe(*session(cfg.login), settings, funds, {}, None, report)


if __name__ == "__main__":
    job.main(job.Platform("longbridge", adapter, connect, closes, check))
