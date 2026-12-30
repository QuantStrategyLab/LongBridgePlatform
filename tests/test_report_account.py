"""The LongBridge account report on synthetic broker answers."""

from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace as Row

import pytest

report = pytest.importorskip("quant_platform_kit.portfolio_book.report")
from longbridge_platform.application import oauth2_readonly as oauth
from scripts import report_account
from test_portfolio_broker import NOW, cash

BINDING = dict(kind="deployment_scope_stable", id="a" * 64)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(report_account.job, "now", lambda: NOW)


def test_real_account_uses_the_read_only_login(monkeypatch):
    answers = {
        "/v1/asset/account": {"list": [dict(currency="HKD", net_assets="100", total_cash="40", buy_power="80", cash_infos=[
            dict(currency="HKD", available_cash="40", frozen_cash="0", settling_cash="0")])]},
        "/v1/asset/stock": {"list": [dict(account_channel="x", stock_info=[
            dict(symbol="TEST.US", currency="USD", quantity="3")])]},
        "/v1/asset/cashflow": {"list": [
            dict(transaction_flow_name="Deposit", currency="HKD", balance="5", business_time=str(int(NOW.timestamp()))),
            dict(transaction_flow_name="Dividend", currency="USD", balance="1", business_time=str(int(NOW.timestamp())))]}}
    monkeypatch.setattr(oauth.OAuth2ReadOnlyTradeContext, "_get_json", lambda self, path, params=None: answers[path])
    monkeypatch.setattr(report_account, "trade", lambda login: pytest.fail("login with trading rights"))
    reading = report_account.read(Row(login="gs://example-bucket/token.json", target="hk", scope="HK", binding=BINDING,
                                      adapter=dict(client_id="example", currency="HKD")))
    assert reading.facts == dict(
        broker_reported_balances=[dict(currency="HKD", net_assets="100", total_cash="40")],
        cash=[dict(currency="HKD", available_cash="40", frozen_cash="0", settling_cash="0")],
        financing=[dict(currency="HKD", buy_power="80")],
        broker_reported_positions=[dict(symbol="TEST.US", currency="USD", quantity="3", market_value=None)],
        broker_reported_positions_scope="stocks_only", broker_reported_positions_complete=True)
    window, = reading.movements()["windows"]
    assert (window["currency"], window["period_start"], window["period_end"]) == ("HKD", "2026-11-08", "2026-12-08")
    assert [r["amount"] for r in window["records"]] == ["5"]


def test_simulated_account_reports_no_movements(monkeypatch):
    rate = dict(USD=1, HKD=7)
    client = Row(account_balance=lambda currency="HKD": [Row(currency=currency, net_assets=D(10 * rate[currency]),
                                                             total_cash=D(10 * rate[currency]), cash_infos=[cash(10)])],
                 stock_positions=lambda: Row(channels=[]))
    monkeypatch.setattr(report_account, "trade", lambda login: (client, None))
    cfg = Row(login="paper", target="paper", scope="PAPER", binding=BINDING, adapter=dict(currency="USD"))
    reading = report_account.read(cfg)
    assert reading.facts["broker_reported_balances"] == [dict(currency="USD", net_assets="10", total_cash="10")]
    assert reading.facts["cash"][0]["available_cash"] == "10" and reading.facts["broker_reported_positions"] == []
    assert reading.movements() is None
    client.stock_positions = lambda: Row(channels=None)
    with pytest.raises(ValueError, match="balances"):
        report_account.read(cfg)


def test_only_manual_main_can_deploy():
    workflow = Path(".github/workflows/deploy-account-report.yml").read_text()
    assert workflow.split("on:\n", 1)[1].split("permissions:", 1)[0].strip() == "workflow_dispatch:"
    for item in ("github.ref == 'refs/heads/main'", "environment: longbridge-paper", "MODE: report",
                 "SOURCE_COMMIT: ${{ github.sha }}", "persist-credentials: false"):
        assert item in workflow
