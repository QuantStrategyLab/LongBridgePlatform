import json
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
import pytest

from longbridge_platform.application.account_snapshot import (
    begin_natural_cycle_history,
    cycle_history_observation,
    end_natural_cycle_history,
    read_cycle_account_balance,
    read_cycle_stock_positions,
    project_cycle_stock_positions,
)


def _balance(currency, net_assets, cash):
    return SimpleNamespace(
        currency=currency,
        net_assets=Decimal(net_assets),
        total_cash=Decimal("12.25"),
        cash_infos=[SimpleNamespace(currency=c, available_cash=Decimal(a), frozen_cash=Decimal("0"), settling_cash=Decimal("0")) for c, a in cash],
    )


def test_capture_reuses_the_same_native_balance_and_preserves_currencies():
    token = begin_natural_cycle_history()
    calls = []
    response = [_balance("USD", "100.10", [("USD", "50"), ("HKD", "3")]), _balance("HKD", "600", [("SGD", "4")])]
    try:
        first = read_cycle_account_balance(lambda: calls.append(1) or response)
        second = read_cycle_account_balance(lambda: calls.append(2) or [])
        observed = cycle_history_observation()
        assert first is response and second is response
        assert len(calls) == 1
        assert observed["projection"]["broker_reported_balances"] == [
            {"currency": "HKD", "net_assets": "600", "total_cash": "12.25"},
            {"currency": "USD", "net_assets": "100.1", "total_cash": "12.25"},
        ]
        assert {row["currency"] for row in observed["projection"]["cash"]} == {"USD", "HKD", "SGD"}
        assert observed["started"].tzinfo is timezone.utc and observed["finished"].tzinfo is timezone.utc
    finally:
        end_natural_cycle_history(token)
    assert cycle_history_observation() is None






def test_capture_failure_is_not_retried_and_context_is_reset():
    token = begin_natural_cycle_history()
    calls = []
    try:
        try:
            read_cycle_account_balance(lambda: calls.append(1) or (_ for _ in ()).throw(ValueError("offline")))
        except ValueError:
            pass
        try:
            read_cycle_account_balance(lambda: calls.append(2) or [])
        except RuntimeError:
            pass
        assert calls == [1]
    finally:
        end_natural_cycle_history(token)
    assert read_cycle_account_balance(lambda: calls.append(3) or []) == []
    assert calls == [1, 3]


def test_stock_capture_keeps_full_inventory_once_and_discards_private_fields():
    response = SimpleNamespace(channels=[SimpleNamespace(account_channel="private-channel", positions=[
        SimpleNamespace(symbol="EXAMPLE.US", currency="USD", quantity=Decimal("3.250"), cost_price="123", account_id="private"),
        SimpleNamespace(symbol="OTHER.HK", currency="HKD", quantity=Decimal("7")),
    ])])
    calls = []
    token = begin_natural_cycle_history()
    try:
        read_cycle_account_balance(lambda: [_balance("USD", "100", [("USD", "2")])])
        assert read_cycle_stock_positions(lambda: calls.append(1) or response) is response
        assert read_cycle_stock_positions(lambda: calls.append(2)) is response
        rows = cycle_history_observation()["projection"]["broker_reported_positions"]
        assert rows == [
            {"symbol": "OTHER.HK", "currency": "HKD", "quantity": "7", "market_value": None},
            {"symbol": "EXAMPLE.US", "currency": "USD", "quantity": "3.25", "market_value": None,
             "broker_cost_price": "123", "broker_cost_method": "broker_configured"},
        ]
        assert calls == [1]
        assert "private" not in json.dumps(rows) and "avg_cost" not in json.dumps(rows)
    finally:
        end_natural_cycle_history(token)


def test_stock_read_failure_is_reused_without_losing_balance_or_claiming_empty():
    token = begin_natural_cycle_history()
    calls = []
    try:
        read_cycle_account_balance(lambda: [_balance("USD", "100", [("USD", "2")])])
        def fail():
            calls.append(1)
            raise ValueError("synthetic unavailable")
        for _ in range(2):
            with pytest.raises(ValueError):
                read_cycle_stock_positions(fail)
        observed = cycle_history_observation()
        assert "broker_reported_positions" not in observed["projection"]
        assert observed["projection"]["broker_reported_balances"]
        assert calls == [1]
    finally:
        end_natural_cycle_history(token)


@pytest.mark.parametrize("response", [None, SimpleNamespace(channels=None), SimpleNamespace(channels=[SimpleNamespace()]),
    SimpleNamespace(channels=[SimpleNamespace(positions=[SimpleNamespace(symbol="BAD", currency="USD", quantity="NaN")])]),
    SimpleNamespace(channels=[SimpleNamespace(positions=[SimpleNamespace(symbol="BAD", currency="USD", quantity="1")]*2)]),
])
def test_malformed_stock_inventory_is_unknown(response):
    assert project_cycle_stock_positions(response) is None


def test_native_empty_stock_inventory_is_proven_empty():
    assert project_cycle_stock_positions(SimpleNamespace(channels=[])) == []
    assert project_cycle_stock_positions(SimpleNamespace(channels=[SimpleNamespace(positions=[])])) == []






