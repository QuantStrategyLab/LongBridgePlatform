import sys
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
PLATFORM_KIT_SRC = ROOT.parent / "QuantPlatformKit" / "src"
if str(PLATFORM_KIT_SRC) not in sys.path:
    sys.path.insert(0, str(PLATFORM_KIT_SRC))

from longbridge_platform.application.runtime_broker_adapters import build_runtime_broker_adapters
from quant_platform_kit.common.models import ExecutionReport, OrderIntent
from quant_platform_kit.execution import SessionGuardedExecutionPort, SessionGuardRejected


def test_broker_capital_survives_portfolio_mapping_without_replacing_sizing_equity():
    capital = {"net_assets": 5000.0, "currency": "HKD", "observed_at": datetime.now(timezone.utc)}
    adapters = build_runtime_broker_adapters(
        strategy_symbols=("00700",), account_hash="account-scope",
        fetch_last_price_fn=lambda *_args: None,
        fetch_strategy_account_state_fn=lambda *_args: {
            "available_cash": 100.0, "total_strategy_equity": 200.0,
            "market_values": {"00700": 100.0}, "quantities": {"00700": 1},
            "broker_capital": capital,
        },
        submit_order_fn=lambda *_args: None, currency="HKD", symbol_suffix=".HK",
    )
    snapshot = adapters.build_portfolio_port(None, None).get_portfolio_snapshot()
    assert snapshot.total_equity == 200.0
    assert snapshot.buying_power == 100.0
    assert snapshot.positions[0].quantity == 1
    assert snapshot.metadata["broker_capital"] == capital
    assert snapshot.metadata["account_hash"] == "account-scope"


def test_build_market_data_port_normalizes_symbols_and_caches_quotes():
    observed = {"quotes": [], "history": []}
    openapi_module = types.ModuleType("longport.openapi")
    openapi_module.Period = types.SimpleNamespace(Day="day")
    openapi_module.AdjustType = types.SimpleNamespace(ForwardAdjust="forward")

    class QuoteContext:
        def candlesticks(self, symbol, period, lookback, adjust_type):
            observed["history"].append((symbol, period, lookback, adjust_type))
            return [
                types.SimpleNamespace(close=123.45, high=124.0, low=122.0, timestamp="2026-04-18T00:00:00Z"),
                types.SimpleNamespace(close=125.67, high=126.0, low=124.0, timestamp="2026-04-21T00:00:00Z"),
            ]

    adapters = build_runtime_broker_adapters(
        strategy_symbols=("SOXL",),
        account_hash="HK",
        fetch_last_price_fn=lambda _quote_context, symbol: (
            observed["quotes"].append(symbol),
            125.67,
        )[-1],
        fetch_strategy_account_state_fn=lambda *_args, **_kwargs: {},
        submit_order_fn=lambda *_args, **_kwargs: None,
        clock=lambda: datetime(2026, 4, 21, tzinfo=timezone.utc),
    )

    original_openapi_module = sys.modules.get("longport.openapi")
    sys.modules["longport.openapi"] = openapi_module
    try:
        market_data_port = adapters.build_market_data_port(QuoteContext())
        quote_a = market_data_port.get_quote("soxl")
        quote_b = market_data_port.get_quote("SOXL.US")
        series = market_data_port.get_price_series("soxl")
    finally:
        if original_openapi_module is None:
            sys.modules.pop("longport.openapi", None)
        else:
            sys.modules["longport.openapi"] = original_openapi_module

    assert quote_a.symbol == "SOXL.US"
    assert quote_a.last_price == 125.67
    assert quote_a == quote_b
    assert observed["quotes"] == ["SOXL.US"]
    assert observed["history"] == [("SOXL.US", "day", 420, "forward")]
    assert series.symbol == "SOXL.US"
    assert [point.close for point in series.points] == [123.45, 125.67]


def test_build_market_data_port_supports_hk_suffix_and_currency():
    observed = {"quotes": [], "history": []}
    openapi_module = types.ModuleType("longport.openapi")
    openapi_module.Period = types.SimpleNamespace(Day="day")
    openapi_module.AdjustType = types.SimpleNamespace(ForwardAdjust="forward")

    class QuoteContext:
        def candlesticks(self, symbol, period, lookback, adjust_type):
            observed["history"].append((symbol, period, lookback, adjust_type))
            return [types.SimpleNamespace(close=321.0, timestamp="2026-04-21T00:00:00Z")]

    adapters = build_runtime_broker_adapters(
        strategy_symbols=("00700",),
        account_hash="HK",
        fetch_last_price_fn=lambda _quote_context, symbol: (
            observed["quotes"].append(symbol),
            321.0,
        )[-1],
        fetch_strategy_account_state_fn=lambda *_args, **_kwargs: {},
        submit_order_fn=lambda *_args, **_kwargs: None,
        clock=lambda: datetime(2026, 4, 21, tzinfo=timezone.utc),
        symbol_suffix=".HK",
        currency="HKD",
    )

    original_openapi_module = sys.modules.get("longport.openapi")
    sys.modules["longport.openapi"] = openapi_module
    try:
        market_data_port = adapters.build_market_data_port(QuoteContext())
        quote = market_data_port.get_quote("00700")
        series = market_data_port.get_price_series("00700")
    finally:
        if original_openapi_module is None:
            sys.modules.pop("longport.openapi", None)
        else:
            sys.modules["longport.openapi"] = original_openapi_module

    assert quote.symbol == "00700.HK"
    assert quote.currency == "HKD"
    assert series.symbol == "00700.HK"
    assert series.currency == "HKD"
    assert observed["quotes"] == ["00700.HK"]
    assert observed["history"] == [("00700.HK", "day", 420, "forward")]


def test_build_portfolio_and_execution_ports_adapt_runtime_calls():
    observed = {"account_reads": [], "orders": []}
    adapters = build_runtime_broker_adapters(
        strategy_symbols=("SOXL", "BOXX"),
        account_hash="HK-001",
        fetch_last_price_fn=lambda *_args, **_kwargs: 0.0,
        fetch_strategy_account_state_fn=lambda quote_context, trade_context: (
            observed["account_reads"].append((quote_context, trade_context)),
            {
                "market_values": {"SOXL": 1200.0, "BOXX": 800.0},
                "quantities": {"SOXL": 10, "BOXX": 7},
                "available_cash": 500.0,
                "total_strategy_equity": 2500.0,
                "cash_by_currency": {"USD": 500.0},
                "position_currency_by_symbol": {"SOXL": "USD", "BOXX": None},
                "sellable_quantities": {"SOXL": 10, "BOXX": 7},
            },
        )[-1],
        submit_order_fn=lambda trade_context, symbol, **kwargs: (
            observed["orders"].append((trade_context, symbol, kwargs)),
            ExecutionReport(
                symbol=symbol,
                side=kwargs["side"],
                quantity=kwargs["quantity"],
                status="submitted",
                broker_order_id="order-1",
            ),
        )[-1],
        clock=lambda: datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc),
    )

    portfolio_port = adapters.build_portfolio_port("quote-context", "trade-context")
    snapshot = portfolio_port.get_portfolio_snapshot()
    execution_port = adapters.build_execution_port("trade-context")
    report = execution_port.submit_order(
        OrderIntent(
            symbol="SOXL.US",
            side="buy",
            quantity=3,
            order_type="limit",
            limit_price=126.5,
        )
    )

    assert observed["account_reads"] == [("quote-context", "trade-context")]
    assert snapshot.total_equity == 2500.0
    assert snapshot.buying_power == 500.0
    assert snapshot.metadata["account_hash"] == "HK-001"
    assert snapshot.metadata["cash_by_currency"] == {"USD": 500.0}
    assert snapshot.metadata["position_currency_by_symbol"] == {"SOXL": "USD", "BOXX": None}
    assert observed["orders"] == [
        (
            "trade-context",
            "SOXL.US",
            {
                "order_kind": "limit",
                "side": "buy",
                "quantity": 3,
                "submitted_price": 126.5,
            },
        )
    ]
    assert report.broker_order_id == "order-1"


def _guard_order_intent() -> OrderIntent:
    return OrderIntent(
        symbol="SOXL.US",
        side="buy",
        quantity=1,
        order_type="market",
    )


def _guarded_adapters(*, instant, submitted):
    return build_runtime_broker_adapters(
        strategy_symbols=("SOXL",),
        account_hash="session-guard-test",
        fetch_last_price_fn=lambda *_args, **_kwargs: 100.0,
        fetch_strategy_account_state_fn=lambda *_args, **_kwargs: {},
        submit_order_fn=lambda trade_context, symbol, **kwargs: (
            submitted.append((trade_context, symbol, kwargs)),
            ExecutionReport(
                symbol=symbol,
                side=kwargs["side"],
                quantity=kwargs["quantity"],
                status="submitted",
                broker_order_id="unexpected-order",
            ),
        )[-1],
        clock=lambda: instant,
        market_calendar="NYSE",
        market_timezone="America/New_York",
    )


@pytest.mark.parametrize(
    "instant",
    [
        datetime.fromisoformat("2026-12-07T16:00:05-05:00"),
        datetime.fromisoformat("2026-11-27T13:00:05-05:00"),
        datetime.fromisoformat("2026-12-07T20:30:00-05:00"),
    ],
    ids=["regular-close", "half-day-close", "night-session"],
)
def test_execution_port_refuses_submission_outside_regular_session(instant):
    submitted = []
    port = _guarded_adapters(instant=instant, submitted=submitted).build_execution_port(
        "trade-context"
    )

    assert isinstance(port, SessionGuardedExecutionPort)
    assert port.calendar_name == "NYSE"
    assert port.timezone_name == "America/New_York"
    with pytest.raises(SessionGuardRejected) as caught:
        port.submit_order(_guard_order_intent())

    assert caught.value.reason == "FUSE_SESSION_BLOCKED"
    assert submitted == []


class _CancellableBrokerDouble:
    def __init__(self):
        self.submitted = []
        self.cancels = []

    def submit_order(self, order):
        self.submitted.append(order)
        return ExecutionReport(
            symbol=order.symbol,
            side=order.side,
            quantity=order.quantity,
            status="submitted",
            broker_order_id="order-1",
        )

    def cancel_order(self, order_id):
        self.cancels.append(order_id)
        return f"cancelled:{order_id}"


def test_cancel_after_close_passes_through_production_factory():
    delegate = _CancellableBrokerDouble()
    adapters = build_runtime_broker_adapters(
        strategy_symbols=("SOXL",),
        account_hash="session-guard-test",
        fetch_last_price_fn=lambda *_args, **_kwargs: 100.0,
        fetch_strategy_account_state_fn=lambda *_args, **_kwargs: {},
        submit_order_fn=lambda *_args, **_kwargs: pytest.fail(
            "submission must not reach the broker outside the session"
        ),
        clock=lambda: datetime.fromisoformat("2026-12-07T16:30:00-05:00"),
        market_calendar="NYSE",
        market_timezone="America/New_York",
    )
    port = adapters.build_execution_port(delegate)

    assert isinstance(port, SessionGuardedExecutionPort)
    assert port.cancel_order("order-1") == "cancelled:order-1"
    assert delegate.cancels == ["order-1"]

    with pytest.raises(SessionGuardRejected):
        port.submit_order(_guard_order_intent())

    assert delegate.submitted == []


def test_last_moment_session_check_refuses_when_risk_read_crosses_the_close(monkeypatch):
    from types import SimpleNamespace

    from longbridge_platform.application import longbridge_execution

    class _Clock:
        def __init__(self, instant):
            self.instant = instant

        def now(self):
            return self.instant

        def set(self, instant):
            self.instant = instant

    clock = _Clock(datetime.fromisoformat("2026-12-07T15:59:59-05:00"))
    submitted = []
    received_checks = []

    def fake_qpk_submit(_trade_context, symbol, **kwargs):
        submitted.append((symbol, kwargs))
        return ExecutionReport(
            symbol=symbol,
            side=kwargs["side"],
            quantity=kwargs["quantity"],
            status="submitted",
            broker_order_id="unexpected-order",
        )

    def risk_read_crosses_the_close():
        clock.set(datetime.fromisoformat("2026-12-07T16:00:05-05:00"))
        return SimpleNamespace(reason_codes=(), live_authority_granted=True)

    monkeypatch.setattr(longbridge_execution, "_qpk_submit_order", fake_qpk_submit)
    monkeypatch.setattr(
        longbridge_execution,
        "is_effective_new_risk_gate_enabled",
        lambda **_kwargs: True,
    )
    monkeypatch.setattr(
        longbridge_execution,
        "evaluate_cycle_new_risk_admission",
        risk_read_crosses_the_close,
    )
    monkeypatch.setattr(
        longbridge_execution,
        "new_risk_buy_prohibited",
        lambda _admission: False,
    )

    def profile_like_submit_order(
        _trade_context, symbol, *, pre_place_check=None, **kwargs
    ):
        # Mirror ``runtime_wiring._profile_submit_order``: the production
        # submit function declares and forwards the keyword callback.
        received_checks.append(pre_place_check)
        return longbridge_execution.submit_order(
            object(), symbol, pre_place_check=pre_place_check, **kwargs
        )

    adapters = build_runtime_broker_adapters(
        strategy_symbols=("SOXL",),
        account_hash="session-guard-test",
        fetch_last_price_fn=lambda *_args, **_kwargs: 100.0,
        fetch_strategy_account_state_fn=lambda *_args, **_kwargs: {},
        submit_order_fn=profile_like_submit_order,
        clock=clock.now,
        market_calendar="NYSE",
        market_timezone="America/New_York",
    )
    port = adapters.build_execution_port("trade-context")

    with pytest.raises(SessionGuardRejected) as caught:
        port.submit_order(_guard_order_intent())

    assert caught.value.reason == "FUSE_SESSION_BLOCKED"
    assert submitted == []
    # The keyword callback itself must be the port-bound check, not a no-op.
    assert len(received_checks) == 1
    assert received_checks[0] == port.require_open_now

    # The keyword alone is authoritative for a caller that does not go through
    # the port's context scope; dropping it in the forwarding wrapper must fail
    # this test rather than reach the broker.
    clock.set(datetime.fromisoformat("2026-12-07T15:59:59-05:00"))
    with pytest.raises(SessionGuardRejected):
        profile_like_submit_order(
            "trade-context",
            "SOXL.US",
            pre_place_check=port.require_open_now,
            order_kind="market",
            side="buy",
            quantity=1,
        )

    assert submitted == []


def test_caller_supplied_noop_check_cannot_bypass_the_port_bound_check(monkeypatch):
    from types import SimpleNamespace

    from longbridge_platform.application import longbridge_execution

    class _Clock:
        def __init__(self, instant):
            self.instant = instant

        def now(self):
            return self.instant

        def set(self, instant):
            self.instant = instant

    clock = _Clock(datetime.fromisoformat("2026-12-07T15:59:59-05:00"))
    submitted = []

    def fake_qpk_submit(_trade_context, symbol, **kwargs):
        submitted.append((symbol, kwargs))
        return ExecutionReport(
            symbol=symbol,
            side=kwargs["side"],
            quantity=kwargs["quantity"],
            status="submitted",
            broker_order_id="unexpected-order",
        )

    def risk_read_crosses_the_close():
        clock.set(datetime.fromisoformat("2026-12-07T16:00:05-05:00"))
        return SimpleNamespace(reason_codes=(), live_authority_granted=True)

    monkeypatch.setattr(longbridge_execution, "_qpk_submit_order", fake_qpk_submit)
    monkeypatch.setattr(
        longbridge_execution,
        "is_effective_new_risk_gate_enabled",
        lambda **_kwargs: True,
    )
    monkeypatch.setattr(
        longbridge_execution,
        "evaluate_cycle_new_risk_admission",
        risk_read_crosses_the_close,
    )
    monkeypatch.setattr(
        longbridge_execution,
        "new_risk_buy_prohibited",
        lambda _admission: False,
    )

    def submit_with_caller_noop(_trade_context, symbol, **kwargs):
        # A delegate/caller that supplies its own no-op check must not replace
        # the check bound by the port (the coordinator fix).
        return longbridge_execution.submit_order(
            object(), symbol, pre_place_check=lambda: None, **kwargs
        )

    adapters = build_runtime_broker_adapters(
        strategy_symbols=("SOXL",),
        account_hash="session-guard-test",
        fetch_last_price_fn=lambda *_args, **_kwargs: 100.0,
        fetch_strategy_account_state_fn=lambda *_args, **_kwargs: {},
        submit_order_fn=submit_with_caller_noop,
        clock=clock.now,
        market_calendar="NYSE",
        market_timezone="America/New_York",
    )
    port = adapters.build_execution_port("trade-context")

    with pytest.raises(SessionGuardRejected) as caught:
        port.submit_order(_guard_order_intent())

    assert caught.value.reason == "FUSE_SESSION_BLOCKED"
    assert submitted == []


def test_last_moment_session_check_submits_once_in_session(monkeypatch):
    from types import SimpleNamespace

    from longbridge_platform.application import longbridge_execution

    clock = datetime.fromisoformat("2026-12-07T12:00:00-05:00")
    submitted = []

    def fake_qpk_submit(_trade_context, symbol, **kwargs):
        submitted.append((symbol, kwargs))
        return ExecutionReport(
            symbol=symbol,
            side=kwargs["side"],
            quantity=kwargs["quantity"],
            status="submitted",
            broker_order_id="order-1",
        )

    def permitted_admission():
        return SimpleNamespace(reason_codes=(), live_authority_granted=True)

    monkeypatch.setattr(longbridge_execution, "_qpk_submit_order", fake_qpk_submit)
    monkeypatch.setattr(
        longbridge_execution,
        "is_effective_new_risk_gate_enabled",
        lambda **_kwargs: True,
    )
    monkeypatch.setattr(
        longbridge_execution,
        "evaluate_cycle_new_risk_admission",
        permitted_admission,
    )
    monkeypatch.setattr(
        longbridge_execution,
        "new_risk_buy_prohibited",
        lambda _admission: False,
    )

    adapters = build_runtime_broker_adapters(
        strategy_symbols=("SOXL",),
        account_hash="session-guard-test",
        fetch_last_price_fn=lambda *_args, **_kwargs: 100.0,
        fetch_strategy_account_state_fn=lambda *_args, **_kwargs: {},
        submit_order_fn=lambda _trade_context, symbol, **kwargs: (
            longbridge_execution.submit_order(object(), symbol, **kwargs)
        ),
        clock=lambda: clock,
        market_calendar="NYSE",
        market_timezone="America/New_York",
    )
    port = adapters.build_execution_port("trade-context")

    report = port.submit_order(_guard_order_intent())

    assert report.status == "submitted"
    assert len(submitted) == 1


def test_execution_port_passes_the_last_moment_check_to_a_declaring_submit_fn():
    checked = []

    def submit_order(_trade_context, symbol, *, pre_place_check=None, **kwargs):
        assert callable(pre_place_check)
        pre_place_check()
        checked.append(symbol)
        return ExecutionReport(
            symbol=symbol,
            side=kwargs["side"],
            quantity=kwargs["quantity"],
            status="submitted",
            broker_order_id="order-1",
        )

    adapters = build_runtime_broker_adapters(
        strategy_symbols=("SOXL",),
        account_hash="session-guard-test",
        fetch_last_price_fn=lambda *_args, **_kwargs: 100.0,
        fetch_strategy_account_state_fn=lambda *_args, **_kwargs: {},
        submit_order_fn=submit_order,
        clock=lambda: datetime.fromisoformat("2026-12-07T12:00:00-05:00"),
        market_calendar="NYSE",
        market_timezone="America/New_York",
    )

    report = adapters.build_execution_port("trade-context").submit_order(
        _guard_order_intent()
    )

    assert report.status == "submitted"
    assert checked == ["SOXL.US"]


def test_direct_submit_without_any_session_check_is_refused(monkeypatch):
    from quant_platform_kit.execution import SessionGuardRejected

    from longbridge_platform.application import longbridge_execution

    submitted = []
    monkeypatch.setattr(
        longbridge_execution,
        "_qpk_submit_order",
        lambda *args, **kwargs: submitted.append((args, kwargs)),
    )
    monkeypatch.setattr(
        longbridge_execution, "is_effective_new_risk_gate_enabled", lambda **_kwargs: False
    )

    with pytest.raises(SessionGuardRejected) as caught:
        longbridge_execution.submit_order(
            object(), "QQQ.US", order_kind="market", side="sell", quantity=1
        )

    assert caught.value.reason == "SESSION_GUARD_MISSING"
    assert submitted == []


def test_validation_port_never_forwards_cancel_to_the_broker():
    from types import SimpleNamespace

    from longbridge_platform.application import validation_cycle_observation as vco

    cancels = []
    live_port = SimpleNamespace(
        submit_order=lambda intent: None,
        cancel_order=lambda order_id: cancels.append(order_id),
    )
    observation = vco.ValidationCycleObservation()
    port = vco._GuardRefusalCountingPort(live_port, observation)

    with pytest.raises(vco.ValidationSubmitBlocked):
        port.cancel_order("OID-1")
    assert cancels == []
