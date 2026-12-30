"""Send the balances of one LongBridge account to the console. Run as python -m scripts.report_account."""

from datetime import datetime, timedelta, timezone

from quant_platform_kit.portfolio_book import job, report

from longbridge_platform.application import oauth2_readonly as oauth
from longbridge_platform.application.account_snapshot import (
    project_cycle_history_balances, project_cycle_stock_positions,
)
from longbridge_platform.application.external_flow_sync import build_longbridge_external_flow_payload
from scripts.start_portfolio import trade

DAYS = 30


def _readonly(cfg):
    """The read-only login. The client renews its stored token and never holds a right to trade."""
    settings = oauth.LongBridgeOAuthConfig(cfg.adapter["client_id"], cfg.login, base_url=cfg.adapter.get("base_url"))
    store = oauth.GcsOAuthTokenStore(settings.token_gcs_uri)
    return oauth.OAuth2ReadOnlyTradeContext(oauth.OAuthTokenManager(settings, store), base_url=settings.base_url)


def _movements(client, cfg, today):
    first = today - timedelta(days=DAYS)
    rows = client.cash_flow(start_time=int(datetime(first.year, first.month, first.day, tzinfo=timezone.utc).timestamp()),
                            end_time=int(job.now().timestamp()))
    return build_longbridge_external_flow_payload(
        rows, target_id=cfg.target, source_binding_id=cfg.binding["id"], account_scope=cfg.scope,
        period_start=str(first), period_end=str(today), default_currency=cfg.adapter["currency"])["externalFlow"]


def read(cfg):
    """An account with a client id has a read-only login. The simulated account has none and no real movements."""
    real = "client_id" in cfg.adapter
    client = _readonly(cfg) if real else trade(cfg.login)[0]
    started = job.now()
    # The simulator converts at a fixed rate of its own, so ask it for the currency of the account.
    balance = client.account_balance() if real else client.account_balance(currency=cfg.adapter["currency"])
    facts = project_cycle_history_balances(balance)
    holdings = project_cycle_stock_positions(client.stock_positions())
    if facts is None or holdings is None:
        raise ValueError("balances")
    facts.update(broker_reported_positions=holdings, broker_reported_positions_scope="stocks_only",
                 broker_reported_positions_complete=True)
    return report.Reading(facts, started, job.now(),
                          lambda: _movements(client, cfg, started.date()) if real else None)


if __name__ == "__main__":
    report.main("longbridge", read)
