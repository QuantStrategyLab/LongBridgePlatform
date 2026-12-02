import json
import os
import sys
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
PLATFORM_KIT_SRC = ROOT.parent / "QuantPlatformKit" / "src"
if (PLATFORM_KIT_SRC / "quant_platform_kit" / "common" / "quantity.py").exists() and str(PLATFORM_KIT_SRC) not in sys.path:
    sys.path.insert(0, str(PLATFORM_KIT_SRC))
US_EQUITY_STRATEGIES_SRC = ROOT.parent / "UsEquityStrategies" / "src"
if (US_EQUITY_STRATEGIES_SRC / "us_equity_strategies").exists() and str(US_EQUITY_STRATEGIES_SRC) not in sys.path:
    sys.path.insert(0, str(US_EQUITY_STRATEGIES_SRC))

import types


requests_stub = types.ModuleType("requests")
requests_stub.post = lambda *args, **kwargs: None

_original_requests_module = sys.modules.get("requests")
sys.modules["requests"] = requests_stub
try:
    from longbridge_platform.application import rebalance_service
    from longbridge_platform.application.execution_service import execute_rebalance_cycle
    from longbridge_platform.application.execution_state import ExecutionMarkerStore
    from longbridge_platform.application.longbridge_execution import submit_order
    from longbridge_platform.application.longbridge_portfolio import fetch_strategy_account_state
    from longbridge_platform.application.runtime_dependencies import LongBridgeRebalanceConfig, LongBridgeRebalanceRuntime
    from quant_platform_kit.common.account_identity import BrokerAccountIdentity
    from quant_platform_kit.common.execution_commands import ExecutionCommandState, ExecutionCommandStore
    from longbridge_platform.notifications.telegram import build_translator
    from longbridge_platform.decision_mapper import map_strategy_decision_to_plan
    from quant_platform_kit.common.strategy_contracts import PositionTarget, StrategyDecision
    from quant_platform_kit.common.models import ExecutionReport, PortfolioSnapshot, Position, QuoteSnapshot
    from quant_platform_kit.common.port_adapters import CallableExecutionPort, CallableMarketDataPort, CallableNotificationPort, CallablePortfolioPort
    from quant_platform_kit.execution import SessionGuardedExecutionPort
finally:
    if _original_requests_module is None:
        sys.modules.pop("requests", None)
    else:
        sys.modules["requests"] = _original_requests_module


def _build_plan(
    *,
    strategy_profile="soxl_soxx_trend_income",
    strategy_symbols,
    risk_symbols=(),
    income_symbols=(),
    safe_haven_symbols=(),
    targets,
    market_values,
    quantities,
    sellable_quantities,
    current_min_trade,
    trade_threshold_value,
    investable_cash,
    market_status,
    deploy_ratio_text,
    income_ratio_text,
    income_locked_ratio_text,
    signal_message,
    available_cash,
    total_strategy_equity,
    portfolio_rows,
    dashboard_text=None,
    benchmark_symbol="",
    benchmark_price=0.0,
    long_trend_value=0.0,
    exit_line=0.0,
    cash_by_currency=None,
    signal_date="2026-04-21",
    effective_date="2026-04-21",
    execution_timing_contract="next_trading_day",
):
    if dashboard_text is None:
        dashboard_lines = [
            "📌 策略账户概览",
            f"  - 总资产（策略标的+现金）: ${float(total_strategy_equity):,.2f}",
            f"  - 可用现金: ${float(available_cash):.2f} | 可投资现金: ${float(investable_cash):.2f}",
        ]
        nonzero_cash = {
            currency: amount
            for currency, amount in dict(cash_by_currency or {}).items()
            if float(amount) != 0.0
        }
        if nonzero_cash and (len(nonzero_cash) > 1 or "USD" not in nonzero_cash):
            formatted_cash = ", ".join(
                f"{currency} {float(nonzero_cash[currency]):,.2f}"
                for currency in sorted(nonzero_cash, key=lambda value: (value != "USD", value))
            )
            dashboard_lines.append(f"  - 各币种现金: {formatted_cash}")
        dashboard_lines.append("💼 策略持仓")
        for row in portfolio_rows:
            for symbol in row:
                dashboard_lines.append(
                    f"  - {symbol}: ${float(market_values[symbol]):,.2f} / {quantities.get(symbol, 0)}股"
                )
        dashboard_text = "\n".join(dashboard_lines)
    return {
        "strategy_profile": strategy_profile,
        "allocation": {
            "target_mode": "value",
            "strategy_symbols": tuple(strategy_symbols),
            "risk_symbols": tuple(risk_symbols),
            "income_symbols": tuple(income_symbols),
            "safe_haven_symbols": tuple(safe_haven_symbols),
            "targets": dict(targets),
        },
        "portfolio": {
            "account_new_risk_snapshot": {
                "observation_status": "COMPLETE",
                "reconciliation_status": "VERIFIED",
                "circuit_breaker_state": "CLOSED",
            },
            "strategy_symbols": tuple(strategy_symbols),
            "portfolio_rows": tuple(portfolio_rows),
            "market_values": dict(market_values),
            "quantities": dict(quantities),
            "sellable_quantities": dict(sellable_quantities),
            "total_equity": float(total_strategy_equity),
            "liquid_cash": float(available_cash),
            "cash_sweep_symbol": (safe_haven_symbols[0] if safe_haven_symbols else None),
            "cash_by_currency": dict(cash_by_currency or {}),
        },
        "execution": {
            "risk_gate": "APPROVE",
            "risk_flags": ("risk_gate:passed",),
            "trade_threshold_value": float(trade_threshold_value),
            "status_display": market_status,
            "signal_display": signal_message,
            "deploy_ratio_text": deploy_ratio_text,
            "income_ratio_text": income_ratio_text,
            "income_locked_ratio_text": income_locked_ratio_text,
            "investable_cash": float(investable_cash),
            "current_min_trade": float(current_min_trade),
            "dashboard_text": dashboard_text,
            "benchmark_symbol": benchmark_symbol,
            "benchmark_price": float(benchmark_price),
            "long_trend_value": float(long_trend_value),
            "exit_line": float(exit_line),
            "signal_date": signal_date,
            "effective_date": effective_date,
            "execution_timing_contract": execution_timing_contract,
        },
    }


def _build_snapshot(plan, *, phase=""):
    portfolio = dict(plan["portfolio"])
    metadata = {"cash_by_currency": dict(portfolio.get("cash_by_currency") or {})}
    if phase:
        metadata["phase"] = phase
    return PortfolioSnapshot(
        as_of="2026-04-21",
        total_equity=float(portfolio["total_equity"]),
        buying_power=float(portfolio["liquid_cash"]),
        cash_balance=float(portfolio["liquid_cash"]),
        positions=tuple(
            Position(
                symbol=symbol,
                quantity=float(portfolio["quantities"].get(symbol, 0)),
                market_value=float(portfolio["market_values"].get(symbol, 0.0)),
            )
            for symbol in portfolio["strategy_symbols"]
        ),
        metadata=metadata,
    )


class RebalanceServiceNotificationTests(unittest.TestCase):
    def setUp(self):
        # Business-only cases run with a source-bound in-memory CAS store, so
        # suppressing routine delivery still requires a successful candidate write.
        from longbridge_platform.notifications import unified
        from test_daily_policy_offline import Memory, setup

        env, report = setup()
        store = Memory()
        persist = unified.persist_candidate
        self.enterContext(patch.dict(os.environ, env))
        self.enterContext(unified.bind_report(report))
        self.enterContext(patch.object(
            unified, "persist_candidate",
            side_effect=lambda event, **kwargs: persist(event, env=env, store=store, **kwargs),
        ))

    def test_research_no_order_plan_reaches_cycle_without_broker_or_external_writes(self):
        snapshot = PortfolioSnapshot(
            as_of="2026-09-13",
            total_equity=5000.0,
            buying_power=5000.0,
            cash_balance=5000.0,
            positions=(Position(symbol="SOXL", quantity=0, market_value=0.0),),
            metadata={"cash_by_currency": {"USD": 5000.0}},
        )
        plan = map_strategy_decision_to_plan(
            StrategyDecision(
                positions=(PositionTarget(symbol="SOXL", target_value=1000.0),),
                diagnostics={
                    "trade_threshold_value": 100.0,
                    "no_order": True,
                    "execution_authorized": False,
                },
            ),
            snapshot=snapshot,
            strategy_profile="soxl_soxx_trend_income",
        )
        observed = {"submit": 0, "owner": 0, "marker": 0, "command": 0, "notify": 0}

        class NoWriteMarkerStore:
            def has_marker(self, _key):
                observed["marker"] += 1
                return False

            def record_marker(self, *_args, **_kwargs):
                observed["marker"] += 1
                raise AssertionError("blocked research plan must not write execution marker")

        runtime = LongBridgeRebalanceRuntime(
            bootstrap=lambda: ("quote", "trade", {}),
            resolve_rebalance_plan=lambda **_kwargs: plan,
            market_data_port_factory=lambda _quote: CallableMarketDataPort(
                quote_loader=lambda symbol: QuoteSnapshot(
                    symbol=symbol,
                    as_of="2026-09-13",
                    last_price=80.0,
                )
            ),
            execution_port_factory=lambda _trade: CallableExecutionPort(
                lambda _order: (
                    observed.__setitem__("submit", observed["submit"] + 1),
                    (_ for _ in ()).throw(AssertionError("research plan must not submit")),
                )[1]
            ),
            estimate_max_purchase_quantity=lambda *_args, **_kwargs: 0,
            notifications=CallableNotificationPort(
                lambda _message: observed.__setitem__("notify", observed["notify"] + 1)
            ),
            notify_issue=lambda *_args, **_kwargs: observed.__setitem__("notify", observed["notify"] + 1),
            portfolio_port_factory=lambda *_args: CallablePortfolioPort(lambda: snapshot),
        )
        config = LongBridgeRebalanceConfig(
            strategy_profile="soxl_soxx_trend_income",
            dry_run_only=True,
            execution_dedup_enabled=True,
            execution_state_store=NoWriteMarkerStore(),
            durable_execution_command_paper_enabled=False,
            limit_sell_discount=1.0,
            limit_buy_premium=1.0,
            separator="-",
            translator=build_translator("en"),
            with_prefix=lambda message: message,
            notify_no_trade_cycles=False,
        )

        with patch(
            "quant_platform_kit.risk.production_drift_new_risk.resolve_production_drift_status_from_store"
        ) as resolver:
            result = rebalance_service.run_strategy(runtime=runtime, config=config)

        resolver.assert_not_called()
        self.assertEqual(result.dry_run_orders, ())
        self.assertEqual(observed["submit"], 0)
        self.assertEqual(observed["notify"], 0)

    def test_account_identity_gate_marks_mismatch_for_pre_execution_block(self):
        runtime = LongBridgeRebalanceRuntime(
            bootstrap=lambda: None,
            resolve_rebalance_plan=lambda **_kwargs: {},
            market_data_port_factory=lambda _value: None,
            estimate_max_purchase_quantity=lambda *_args, **_kwargs: 0,
            notifications=CallableNotificationPort(lambda _message: None),
            notify_issue=lambda _title, _detail: None,
            portfolio_port_factory=lambda *_args: None,
            execution_port_factory=lambda _value: None,
            account_identity_observer=lambda _trade_context: BrokerAccountIdentity(
                platform_id="longbridge",
                account_types=("margin",),
            ),
        )
        config = LongBridgeRebalanceConfig(
            physical_account_id="lb-test-001",
            limit_sell_discount=1.0,
            limit_buy_premium=1.0,
            separator="-",
            translator=build_translator("en"),
            with_prefix=lambda message: message,
            account_identity_policy={
                "enforcement": "enforce",
                "expected_account_types": ["cash"],
            },
        )

        decision = rebalance_service._evaluate_execution_account_identity(
            runtime=runtime,
            config=config,
            trade_context=object(),
        )

        self.assertIsNotNone(decision)
        self.assertFalse(decision.broker_write_allowed)
        self.assertIn("account_identity_type_mismatch", decision.findings)

    def test_submitted_broker_order_is_recorded_as_pending_reconciliation(self):
        submitted_orders = []
        plan = _build_plan(
            strategy_symbols=("SOXL",),
            risk_symbols=("SOXL",),
            targets={"SOXL": 400.0},
            market_values={"SOXL": 0.0},
            sellable_quantities={"SOXL": 0},
            quantities={"SOXL": 0},
            current_min_trade=10.0,
            trade_threshold_value=10.0,
            investable_cash=500.0,
            market_status="Risk on",
            deploy_ratio_text="70.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXL target",
            available_cash=500.0,
            total_strategy_equity=500.0,
            portfolio_rows=(("SOXL",),),
        )

        result = execute_rebalance_cycle(
            trade_context=object(),
            plan=plan,
            portfolio=plan["portfolio"],
            execution=plan["execution"],
            allocation=plan["allocation"],
            fetch_replanned_state=lambda: (
                plan,
                plan["portfolio"],
                plan["execution"],
                plan["allocation"],
            ),
            market_data_port=CallableMarketDataPort(
                quote_loader=lambda symbol: QuoteSnapshot(
                    symbol=symbol,
                    as_of="2026-08-24",
                    last_price=100.0,
                )
            ),
            estimate_max_purchase_quantity=lambda *_args, **_kwargs: 5,
            execution_port=CallableExecutionPort(
                lambda order_intent: (
                    submitted_orders.append(order_intent),
                    ExecutionReport(
                        symbol=order_intent.symbol,
                        side=order_intent.side,
                        quantity=order_intent.quantity,
                        status="submitted",
                        broker_order_id="lb-order-pending",
                    ),
                )[-1]
            ),
            notify_issue=lambda _title, _detail: None,
            translator=build_translator("zh"),
            with_prefix=lambda message: message,
            limit_sell_discount=0.995,
            limit_buy_premium=1.0,
        )

        self.assertTrue(result.action_done)
        self.assertEqual(len(submitted_orders), 1)
        self.assertEqual(len(result.pending_orders), 1)
        self.assertEqual(result.pending_orders[0]["status"], "pending_reconciliation")
        self.assertIn("等待最终成交", result.logs[0])

    def test_submit_time_session_guard_halts_cycle_and_records_reason(self):
        submitted_orders = []
        attempted_orders = []
        plan = _build_plan(
            strategy_symbols=("SOXL", "TQQQ"),
            risk_symbols=("SOXL", "TQQQ"),
            targets={"SOXL": 200.0, "TQQQ": 200.0},
            market_values={"SOXL": 0.0, "TQQQ": 0.0},
            sellable_quantities={"SOXL": 0, "TQQQ": 0},
            quantities={"SOXL": 0, "TQQQ": 0},
            current_min_trade=10.0,
            trade_threshold_value=10.0,
            investable_cash=500.0,
            market_status="Risk on",
            deploy_ratio_text="70.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXL and TQQQ targets",
            available_cash=500.0,
            total_strategy_equity=500.0,
            portfolio_rows=(("SOXL", "TQQQ"),),
        )
        guarded_port = SessionGuardedExecutionPort(
            CallableExecutionPort(submitted_orders.append),
            calendar_name="NYSE",
            timezone_name="America/New_York",
            now=lambda: datetime(2026, 12, 7, 21, 0, 5, tzinfo=timezone.utc),
        )

        class _CountingPort:
            def submit_order(self, order_intent):
                attempted_orders.append(order_intent)
                return guarded_port.submit_order(order_intent)

        execution_port = _CountingPort()

        result = execute_rebalance_cycle(
            trade_context=object(),
            plan=plan,
            portfolio=plan["portfolio"],
            execution=plan["execution"],
            allocation=plan["allocation"],
            fetch_replanned_state=lambda: (
                plan,
                plan["portfolio"],
                plan["execution"],
                plan["allocation"],
            ),
            market_data_port=CallableMarketDataPort(
                quote_loader=lambda symbol: QuoteSnapshot(
                    symbol=symbol,
                    as_of="2026-12-07",
                    last_price=100.0,
                )
            ),
            estimate_max_purchase_quantity=lambda *_args, **_kwargs: 5,
            execution_port=execution_port,
            notify_issue=lambda _title, _detail: None,
            translator=build_translator("en"),
            with_prefix=lambda message: message,
            limit_sell_discount=0.995,
            limit_buy_premium=1.0,
        )

        self.assertFalse(result.action_done)
        self.assertEqual(submitted_orders, [])
        # Two buy candidates exist, but the first guard refusal must halt the
        # cycle before the second order is attempted.
        self.assertEqual(len(attempted_orders), 1, attempted_orders)
        self.assertEqual(attempted_orders[0].symbol, "SOXL.US")
        self.assertEqual(result.execution["execution_status"], "blocked")
        self.assertEqual(
            result.execution["session_guard_reason_code"], "FUSE_SESSION_BLOCKED"
        )
        self.assertEqual(result.execution["blocked_reason"], "FUSE_SESSION_BLOCKED")
        self.assertTrue(
            any("session guard" in note for note in result.note_logs),
            result.note_logs,
        )

    def test_live_command_rejection_records_session_guard_reason(self):
        class _EventStore:
            def __init__(self):
                self.events = []

            def append_event(self, command, *, next_state, details):
                self.events.append((command, next_state, dict(details)))
                return object()

        for reason in ("FUSE_SESSION_BLOCKED", "calendar_unresolved", "SESSION_CLOCK_INVALID"):
            with self.subTest(reason=reason):
                store = _EventStore()
                result = types.SimpleNamespace(
                    action_done=False,
                    pending_orders=(),
                    execution={
                        "execution_status": "blocked",
                        "blocked_reason": reason,
                        "session_guard_reason_code": reason,
                    },
                )

                rebalance_service._record_live_command_outcome(
                    command=object(), store=store, result=result
                )

                self.assertEqual(len(store.events), 1)
                _command, next_state, details = store.events[0]
                self.assertIs(next_state, ExecutionCommandState.REJECTED)
                self.assertFalse(details["action_done"])
                self.assertEqual(details["execution_status"], "blocked")
                self.assertEqual(details["blocked_reason"], reason)
                self.assertEqual(details["session_guard_reason_code"], reason)
                self.assertIn(reason, details["reason_codes"])

    def test_small_account_warning_blocks_new_buys_but_not_sells(self):
        submitted_orders = []
        plan = _build_plan(
            strategy_symbols=("SOXL",),
            risk_symbols=("SOXL",),
            targets={"SOXL": 400.0},
            market_values={"SOXL": 0.0},
            sellable_quantities={"SOXL": 0},
            quantities={"SOXL": 0},
            current_min_trade=10.0,
            trade_threshold_value=10.0,
            investable_cash=500.0,
            market_status="Risk on",
            deploy_ratio_text="70.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXL target",
            available_cash=500.0,
            total_strategy_equity=500.0,
            portfolio_rows=(("SOXL",),),
        )
        plan["execution"].update(
            {
                "small_account_warning": True,
                "portfolio_total_equity": 500.0,
                "min_recommended_equity_usd": 1000.0,
            }
        )

        result = execute_rebalance_cycle(
            trade_context=object(),
            plan=plan,
            portfolio=plan["portfolio"],
            execution=plan["execution"],
            allocation=plan["allocation"],
            fetch_replanned_state=lambda: (
                plan,
                plan["portfolio"],
                plan["execution"],
                plan["allocation"],
            ),
            market_data_port=CallableMarketDataPort(
                quote_loader=lambda symbol: QuoteSnapshot(
                    symbol=symbol,
                    as_of="2026-08-24",
                    last_price=100.0,
                )
            ),
            estimate_max_purchase_quantity=lambda *_args, **_kwargs: 5,
            execution_port=CallableExecutionPort(submitted_orders.append),
            notify_issue=lambda _title, _detail: None,
            translator=build_translator("zh"),
            with_prefix=lambda message: message,
            limit_sell_discount=0.995,
            limit_buy_premium=1.0,
        )

        self.assertFalse(result.action_done)
        self.assertEqual(submitted_orders, [])
        self.assertTrue(any("禁止新增买入或加仓" in note for note in result.note_logs))
        self.assertEqual(result.notification_attention_reason_codes, ("small_account_below_recommended_equity",))

    def test_safe_haven_target_below_cash_substitute_threshold_stays_cash(self):
        submitted_orders = []
        plan = _build_plan(
            strategy_symbols=("BOXX",),
            safe_haven_symbols=("BOXX",),
            targets={"BOXX": 750.0},
            market_values={"BOXX": 0.0},
            sellable_quantities={"BOXX": 0},
            quantities={"BOXX": 0},
            current_min_trade=10.0,
            trade_threshold_value=10.0,
            investable_cash=750.0,
            market_status="Cash substitute",
            deploy_ratio_text="0.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="Small safe-haven sleeve",
            available_cash=750.0,
            total_strategy_equity=750.0,
            portfolio_rows=(("BOXX",),),
        )

        result = execute_rebalance_cycle(
            trade_context=object(),
            plan=plan,
            portfolio=plan["portfolio"],
            execution=plan["execution"],
            allocation=plan["allocation"],
            fetch_replanned_state=lambda: (
                plan,
                plan["portfolio"],
                plan["execution"],
                plan["allocation"],
            ),
            market_data_port=CallableMarketDataPort(
                quote_loader=lambda symbol: QuoteSnapshot(
                    symbol=symbol,
                    as_of="2026-04-21",
                    last_price=100.0,
                )
            ),
            estimate_max_purchase_quantity=lambda *_args, **_kwargs: 10,
            execution_port=CallableExecutionPort(lambda order_intent: submitted_orders.append(order_intent)),
            notify_issue=lambda _title, _detail: None,
            translator=build_translator("zh"),
            with_prefix=lambda message: message,
            limit_sell_discount=0.995,
            limit_buy_premium=1.0,
            safe_haven_cash_substitute_threshold_usd=1000.0,
        )

        self.assertFalse(result.action_done)
        self.assertEqual(submitted_orders, [])
        self.assertEqual(result.allocation["targets"]["BOXX"], 0.0)


    def test_risk_reject_no_execute_skips_cash_substitution_and_submit(self):
        submitted_orders = []
        plan = _build_plan(
            strategy_symbols=("BOXX",),
            safe_haven_symbols=("BOXX",),
            targets={"BOXX": 750.0},
            market_values={"BOXX": 750.0},
            sellable_quantities={"BOXX": 5},
            quantities={"BOXX": 5},
            current_min_trade=10.0,
            trade_threshold_value=10.0,
            investable_cash=0.0,
            market_status="Risk rejected",
            deploy_ratio_text="0.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="Rejected by risk gate",
            available_cash=0.0,
            total_strategy_equity=750.0,
            portfolio_rows=(("BOXX",),),
        )
        plan["execution"]["risk_gate"] = "REJECT"
        plan["execution"]["risk_flags"] = ("rejected:capital_base", "no_execute")
        plan["execution"]["no_execute"] = True

        result = execute_rebalance_cycle(
            trade_context=object(),
            plan=plan,
            portfolio=plan["portfolio"],
            execution=plan["execution"],
            allocation=plan["allocation"],
            fetch_replanned_state=lambda: (
                plan,
                plan["portfolio"],
                plan["execution"],
                plan["allocation"],
            ),
            market_data_port=CallableMarketDataPort(
                quote_loader=lambda symbol: QuoteSnapshot(
                    symbol=symbol,
                    as_of="2026-04-21",
                    last_price=150.0,
                )
            ),
            estimate_max_purchase_quantity=lambda *_args, **_kwargs: 10,
            execution_port=CallableExecutionPort(
                lambda order_intent: (
                    submitted_orders.append(order_intent),
                    ExecutionReport(
                        symbol=order_intent.symbol,
                        side=order_intent.side,
                        quantity=order_intent.quantity,
                        status="submitted",
                        broker_order_id="reject-should-not-submit",
                    ),
                )[-1]
            ),
            notify_issue=lambda _title, _detail: None,
            translator=build_translator("zh"),
            with_prefix=lambda message: message,
            limit_sell_discount=0.995,
            limit_buy_premium=1.0,
            safe_haven_cash_substitute_threshold_usd=1000.0,
        )

        self.assertFalse(result.action_done)
        self.assertEqual(submitted_orders, [])
        self.assertEqual(result.allocation["targets"]["BOXX"], 750.0)
        self.assertTrue(result.execution.get("no_execute"))

    def test_min_order_notional_skips_small_buy(self):
        submitted_orders = []
        plan = _build_plan(
            strategy_symbols=("SOXL",),
            risk_symbols=("SOXL",),
            targets={"SOXL": 90.0},
            market_values={"SOXL": 0.0},
            sellable_quantities={"SOXL": 0},
            quantities={"SOXL": 0},
            current_min_trade=10.0,
            trade_threshold_value=10.0,
            investable_cash=90.0,
            market_status="Risk on",
            deploy_ratio_text="90.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="Small buy",
            available_cash=90.0,
            total_strategy_equity=100.0,
            portfolio_rows=(("SOXL",),),
        )

        result = execute_rebalance_cycle(
            trade_context=object(),
            plan=plan,
            portfolio=plan["portfolio"],
            execution=plan["execution"],
            allocation=plan["allocation"],
            fetch_replanned_state=lambda: (
                plan,
                plan["portfolio"],
                plan["execution"],
                plan["allocation"],
            ),
            market_data_port=CallableMarketDataPort(
                quote_loader=lambda symbol: QuoteSnapshot(
                    symbol=symbol,
                    as_of="2026-06-12",
                    last_price=10.0,
                )
            ),
            estimate_max_purchase_quantity=lambda *_args, **_kwargs: 20,
            execution_port=CallableExecutionPort(lambda order_intent: submitted_orders.append(order_intent)),
            notify_issue=lambda _title, _detail: None,
            translator=build_translator("zh"),
            with_prefix=lambda message: message,
            limit_sell_discount=1.0,
            limit_buy_premium=1.0,
            min_order_notional_usd=100.0,
        )

        self.assertFalse(result.action_done)
        self.assertEqual(submitted_orders, [])

    def test_fractional_buy_execution_submits_sub_share_market_buy(self):
        submitted_orders = []
        plan = _build_plan(
            strategy_profile="nasdaq_sp500_smart_dca",
            strategy_symbols=("QQQM",),
            risk_symbols=("QQQM",),
            targets={"QQQM": 50.0},
            market_values={"QQQM": 0.0},
            sellable_quantities={"QQQM": 0},
            quantities={"QQQM": 0},
            current_min_trade=1.0,
            trade_threshold_value=1.0,
            investable_cash=50.0,
            market_status="DCA buy",
            deploy_ratio_text="100.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="Smart DCA",
            available_cash=50.0,
            total_strategy_equity=50.0,
            portfolio_rows=(("QQQM",),),
        )

        result = execute_rebalance_cycle(
            trade_context=object(),
            plan=plan,
            portfolio=plan["portfolio"],
            execution=plan["execution"],
            allocation=plan["allocation"],
            fetch_replanned_state=lambda: (
                plan,
                plan["portfolio"],
                plan["execution"],
                plan["allocation"],
            ),
            market_data_port=CallableMarketDataPort(
                quote_loader=lambda symbol: QuoteSnapshot(
                    symbol=symbol,
                    as_of="2026-06-12",
                    last_price=500.0,
                )
            ),
            estimate_max_purchase_quantity=lambda *_args, **_kwargs: 0.2,
            execution_port=CallableExecutionPort(
                lambda order_intent: (
                    submitted_orders.append(order_intent),
                    ExecutionReport(
                        symbol=order_intent.symbol,
                        side=order_intent.side,
                        quantity=order_intent.quantity,
                        status="accepted",
                        broker_order_id=f"order-{len(submitted_orders)}",
                    ),
                )[-1]
            ),
            notify_issue=lambda _title, _detail: None,
            translator=build_translator("zh"),
            with_prefix=lambda message: message,
            limit_sell_discount=1.0,
            limit_buy_premium=1.0,
            min_order_notional_usd=100.0,
            fractional_buy_execution=True,
            buy_quantity_step=0.0001,
        )

        self.assertTrue(result.action_done)
        self.assertEqual(len(submitted_orders), 1)
        order = submitted_orders[0]
        self.assertEqual(order.side, "buy")
        self.assertEqual(order.symbol, "QQQM.US")
        self.assertEqual(order.order_type, "market")
        self.assertAlmostEqual(float(order.quantity), 0.1, places=4)

    def test_min_order_notional_does_not_block_zero_target_risk_sell(self):
        submitted_orders = []
        plan = _build_plan(
            strategy_symbols=("SOXL",),
            risk_symbols=("SOXL",),
            targets={"SOXL": 0.0},
            market_values={"SOXL": 80.0},
            sellable_quantities={"SOXL": 1},
            quantities={"SOXL": 1},
            current_min_trade=10.0,
            trade_threshold_value=10.0,
            investable_cash=0.0,
            market_status="Risk off",
            deploy_ratio_text="0.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="Risk exit",
            available_cash=0.0,
            total_strategy_equity=80.0,
            portfolio_rows=(("SOXL",),),
        )
        refreshed_plan = _build_plan(
            strategy_symbols=("SOXL",),
            risk_symbols=("SOXL",),
            targets={"SOXL": 0.0},
            market_values={"SOXL": 0.0},
            sellable_quantities={"SOXL": 0},
            quantities={"SOXL": 0},
            current_min_trade=10.0,
            trade_threshold_value=10.0,
            investable_cash=80.0,
            market_status="Risk off",
            deploy_ratio_text="0.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="Risk exit",
            available_cash=80.0,
            total_strategy_equity=80.0,
            portfolio_rows=(("SOXL",),),
        )

        result = execute_rebalance_cycle(
            trade_context=object(),
            plan=plan,
            portfolio=plan["portfolio"],
            execution=plan["execution"],
            allocation=plan["allocation"],
            fetch_replanned_state=lambda: (
                refreshed_plan,
                refreshed_plan["portfolio"],
                refreshed_plan["execution"],
                refreshed_plan["allocation"],
            ),
            market_data_port=CallableMarketDataPort(
                quote_loader=lambda symbol: QuoteSnapshot(
                    symbol=symbol,
                    as_of="2026-06-12",
                    last_price=80.0,
                )
            ),
            estimate_max_purchase_quantity=lambda *_args, **_kwargs: 0,
            execution_port=CallableExecutionPort(
                lambda order_intent: (
                    submitted_orders.append(order_intent),
                    ExecutionReport(
                        symbol=order_intent.symbol,
                        side=order_intent.side,
                        quantity=order_intent.quantity,
                        status="accepted",
                        broker_order_id=f"order-{len(submitted_orders)}",
                    ),
                )[-1]
            ),
            notify_issue=lambda _title, _detail: None,
            translator=build_translator("zh"),
            with_prefix=lambda message: message,
            limit_sell_discount=1.0,
            limit_buy_premium=1.0,
            min_order_notional_usd=100.0,
        )

        self.assertTrue(result.action_done)
        self.assertEqual(
            [(order.symbol, order.side, order.quantity) for order in submitted_orders],
            [("SOXL.US", "sell", 1)],
        )

    def test_sell_fill_bridge_can_top_up_existing_position_after_stale_refresh(self):
        submitted_orders = []
        stale_plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX"),
            risk_symbols=("SOXL", "SOXX"),
            targets={"SOXL": 0.0, "SOXX": 260.0},
            market_values={"SOXL": 120.0, "SOXX": 200.0},
            sellable_quantities={"SOXL": 3, "SOXX": 0},
            quantities={"SOXL": 3, "SOXX": 2},
            current_min_trade=10.0,
            trade_threshold_value=10.0,
            investable_cash=10.0,
            market_status="rotation",
            deploy_ratio_text="",
            income_ratio_text="",
            income_locked_ratio_text="",
            signal_message="sell then top up",
            available_cash=10.0,
            total_strategy_equity=330.0,
            portfolio_rows=(("SOXL", "SOXX"),),
        )

        result = execute_rebalance_cycle(
            trade_context=object(),
            plan=stale_plan,
            portfolio=stale_plan["portfolio"],
            execution=stale_plan["execution"],
            allocation=stale_plan["allocation"],
            fetch_replanned_state=lambda: (
                stale_plan,
                stale_plan["portfolio"],
                stale_plan["execution"],
                stale_plan["allocation"],
            ),
            market_data_port=CallableMarketDataPort(
                quote_loader=lambda symbol: QuoteSnapshot(
                    symbol=symbol,
                    as_of="2026-07-10",
                    last_price={"SOXL.US": 40.0, "SOXX.US": 100.0}[symbol],
                )
            ),
            estimate_max_purchase_quantity=lambda *_args, **_kwargs: 10,
            execution_port=CallableExecutionPort(
                lambda order_intent: (
                    submitted_orders.append(order_intent),
                    ExecutionReport(
                        symbol=order_intent.symbol,
                        side=order_intent.side,
                        quantity=order_intent.quantity,
                        status="accepted",
                        broker_order_id=f"order-{len(submitted_orders)}",
                    ),
                )[-1]
            ),
            fetch_order_status=lambda _ctx, order_id: {
                "status": "Filled",
                "executed_qty": "3",
                "executed_price": "40",
            }
            if order_id == "order-1"
            else None,
            notify_issue=lambda _title, _detail: None,
            translator=build_translator("zh"),
            with_prefix=lambda message: message,
            limit_sell_discount=0.995,
            limit_buy_premium=1.0,
        )

        self.assertTrue(result.action_done)
        self.assertEqual(
            [(order.symbol, order.side, order.quantity) for order in submitted_orders],
            [("SOXL.US", "sell", 3), ("SOXX.US", "buy", 1)],
        )

    def test_small_account_whole_share_layer_sells_unbuyable_soxx_sleeve(self):
        submitted_orders = []
        prices = {"SOXL": 191.15, "SOXX": 536.88, "BOXX": 100.0}
        plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX", "BOXX"),
            risk_symbols=("SOXL", "SOXX"),
            safe_haven_symbols=("BOXX",),
            targets={"SOXL": 541.58, "SOXX": 154.74, "BOXX": 77.37},
            market_values={"SOXL": 0.0, "SOXX": 536.88, "BOXX": 0.0},
            sellable_quantities={"SOXL": 0, "SOXX": 1, "BOXX": 0},
            quantities={"SOXL": 0, "SOXX": 1, "BOXX": 0},
            current_min_trade=7.74,
            trade_threshold_value=7.74,
            investable_cash=213.60,
            market_status="Risk on",
            deploy_ratio_text="90.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXX above gate",
            available_cash=236.81,
            total_strategy_equity=773.69,
            portfolio_rows=(("SOXL", "SOXX"), ("BOXX",)),
        )
        refreshed_plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX", "BOXX"),
            risk_symbols=("SOXL", "SOXX"),
            safe_haven_symbols=("BOXX",),
            targets={"SOXL": 541.58, "SOXX": 154.74, "BOXX": 77.37},
            market_values={"SOXL": 0.0, "SOXX": 0.0, "BOXX": 0.0},
            sellable_quantities={"SOXL": 0, "SOXX": 0, "BOXX": 0},
            quantities={"SOXL": 0, "SOXX": 0, "BOXX": 0},
            current_min_trade=7.74,
            trade_threshold_value=7.74,
            investable_cash=750.48,
            market_status="Risk on",
            deploy_ratio_text="90.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXX above gate",
            available_cash=773.69,
            total_strategy_equity=773.69,
            portfolio_rows=(("SOXL", "SOXX"), ("BOXX",)),
        )

        result = execute_rebalance_cycle(
            trade_context=object(),
            plan=plan,
            portfolio=plan["portfolio"],
            execution=plan["execution"],
            allocation=plan["allocation"],
            fetch_replanned_state=lambda: (
                refreshed_plan,
                refreshed_plan["portfolio"],
                refreshed_plan["execution"],
                refreshed_plan["allocation"],
            ),
            market_data_port=CallableMarketDataPort(
                quote_loader=lambda symbol: QuoteSnapshot(
                    symbol=symbol,
                    as_of="2026-05-22",
                    last_price=prices[str(symbol).replace(".US", "")],
                )
            ),
            estimate_max_purchase_quantity=lambda *_args, **_kwargs: 10,
            execution_port=CallableExecutionPort(
                lambda order_intent: (
                    submitted_orders.append(order_intent),
                    ExecutionReport(
                        symbol=order_intent.symbol,
                        side=order_intent.side,
                        quantity=order_intent.quantity,
                        status="accepted",
                        broker_order_id=f"order-{len(submitted_orders)}",
                    ),
                )[-1]
            ),
            notify_issue=lambda _title, _detail: None,
            translator=build_translator("zh"),
            with_prefix=lambda message: message,
            limit_sell_discount=1.0,
            limit_buy_premium=1.0,
            safe_haven_cash_substitute_threshold_usd=1000.0,
        )

        self.assertTrue(result.action_done)
        self.assertEqual(result.allocation["targets"]["SOXX"], 0.0)
        self.assertEqual(
            result.allocation["small_account_whole_share_substituted_symbols"],
            ("SOXX",),
        )
        self.assertEqual([(order.symbol, order.side, order.quantity) for order in submitted_orders], [
            ("SOXX.US", "sell", 1),
            ("SOXL.US", "buy", 2),
        ])

    def test_small_account_whole_share_layer_retains_near_one_share_soxx_delever_target(self):
        prices = {"SOXL": 232.99, "SOXX": 605.17, "BOXX": 117.06}
        plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX", "BOXX"),
            risk_symbols=("SOXL", "SOXX"),
            safe_haven_symbols=("BOXX",),
            targets={"SOXL": 357.21, "SOXX": 561.33, "BOXX": 102.06},
            market_values={"SOXL": 0.0, "SOXX": 605.17, "BOXX": 0.0},
            sellable_quantities={"SOXL": 0, "SOXX": 1, "BOXX": 0},
            quantities={"SOXL": 0, "SOXX": 1, "BOXX": 0},
            current_min_trade=11.71,
            trade_threshold_value=11.71,
            investable_cash=369.54,
            market_status="Risk reduced",
            deploy_ratio_text="90.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXX volatility delever",
            available_cash=519.54,
            total_strategy_equity=1170.60,
            portfolio_rows=(("SOXL", "SOXX"), ("BOXX",)),
        )

        result = execute_rebalance_cycle(
            trade_context=object(),
            plan=plan,
            portfolio=plan["portfolio"],
            execution=plan["execution"],
            allocation=plan["allocation"],
            fetch_replanned_state=lambda: (plan, plan["portfolio"], plan["execution"], plan["allocation"]),
            market_data_port=CallableMarketDataPort(
                quote_loader=lambda symbol: QuoteSnapshot(
                    symbol=symbol,
                    as_of="2026-06-24",
                    last_price=prices[str(symbol).replace(".US", "")],
                )
            ),
            estimate_max_purchase_quantity=lambda *_args, **_kwargs: 10,
            execution_port=CallableExecutionPort(
                lambda _order_intent: (_ for _ in ()).throw(
                    AssertionError("dry run should not submit")
                )
            ),
            notify_issue=lambda _title, _detail: None,
            translator=build_translator("zh"),
            with_prefix=lambda message: message,
            limit_sell_discount=1.0,
            limit_buy_premium=1.005,
            safe_haven_cash_substitute_threshold_usd=1000.0,
            dry_run_only=True,
        )

        self.assertEqual(result.allocation["small_account_existing_whole_share_retained_symbols"], ("SOXX",))
        self.assertNotIn("small_account_whole_share_substituted_symbols", result.allocation)
        self.assertNotIn(("SOXX.US", "sell"), [(order["symbol"], order["side"]) for order in result.dry_run_orders])
        self.assertIn(
            {
                "symbol": "SOXL.US",
                "side": "buy",
                "quantity": 1.0,
                "order_type": "limit",
                "status": "dry_run",
                "price": 234.15,
                "limit_price": 234.15,
            },
            result.dry_run_orders,
        )

    def test_small_account_bootstraps_close_to_one_share_core_target(self):
        prices = {"SOXL": 229.73, "SOXX": 603.00, "BOXX": 100.0}
        plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX", "BOXX"),
            risk_symbols=("SOXL", "SOXX"),
            safe_haven_symbols=("BOXX",),
            targets={"SOXL": 218.19, "SOXX": 342.86, "BOXX": 62.34},
            market_values={"SOXL": 0.0, "SOXX": 0.0, "BOXX": 0.0},
            sellable_quantities={"SOXL": 0, "SOXX": 0, "BOXX": 0},
            quantities={"SOXL": 0, "SOXX": 0, "BOXX": 0},
            current_min_trade=6.23,
            trade_threshold_value=6.23,
            investable_cash=473.39,
            market_status="Risk on",
            deploy_ratio_text="90.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXX above gate",
            available_cash=623.39,
            total_strategy_equity=623.39,
            portfolio_rows=(("SOXL", "SOXX"), ("BOXX",)),
        )

        result = execute_rebalance_cycle(
            trade_context=object(),
            plan=plan,
            portfolio=plan["portfolio"],
            execution=plan["execution"],
            allocation=plan["allocation"],
            fetch_replanned_state=lambda: (plan, plan["portfolio"], plan["execution"], plan["allocation"]),
            market_data_port=CallableMarketDataPort(
                quote_loader=lambda symbol: QuoteSnapshot(
                    symbol=symbol,
                    as_of="2026-06-24",
                    last_price=prices[str(symbol).replace(".US", "")],
                )
            ),
            estimate_max_purchase_quantity=lambda *_args, **_kwargs: 10,
            execution_port=CallableExecutionPort(
                lambda _order_intent: (_ for _ in ()).throw(
                    AssertionError("dry run should not submit")
                )
            ),
            notify_issue=lambda _title, _detail: None,
            translator=build_translator("zh"),
            with_prefix=lambda message: message,
            limit_sell_discount=1.0,
            limit_buy_premium=1.005,
            limit_buy_premium_by_symbol={"SOXL": 1.015},
            dry_run_only=True,
            safe_haven_cash_substitute_threshold_usd=1000.0,
        )

        self.assertTrue(result.action_done)
        self.assertEqual(result.allocation["small_account_whole_share_bootstrap_symbols"], ("SOXL",))
        self.assertEqual(result.allocation["small_account_whole_share_substituted_symbols"], ("SOXX",))
        self.assertTrue(any("SOXL.US 目标金额接近 1 股" in log for log in result.note_logs))
        self.assertTrue(any("整数股偏离" in log and "SOXX.US 预计 0.0%" in log for log in result.note_logs))
        self.assertIn(
            {
                "symbol": "SOXL.US",
                "side": "buy",
                "quantity": 1.0,
                "order_type": "limit",
                "status": "dry_run",
                "price": 233.18,
                "limit_price": 233.18,
            },
            result.dry_run_orders,
        )
        self.assertNotIn(("SOXX.US", "buy"), [(order["symbol"], order["side"]) for order in result.dry_run_orders])

    def test_symbol_specific_limit_buy_premium_applies_to_buy_limit(self):
        plan = _build_plan(
            strategy_symbols=("SOXL",),
            risk_symbols=("SOXL",),
            targets={"SOXL": 1000.0},
            market_values={"SOXL": 0.0},
            sellable_quantities={"SOXL": 0},
            quantities={"SOXL": 0},
            current_min_trade=10.0,
            trade_threshold_value=10.0,
            investable_cash=1000.0,
            market_status="Risk on",
            deploy_ratio_text="100.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="buy SOXL",
            available_cash=1000.0,
            total_strategy_equity=1000.0,
            portfolio_rows=(("SOXL",),),
        )

        result = execute_rebalance_cycle(
            trade_context=object(),
            plan=plan,
            portfolio=plan["portfolio"],
            execution=plan["execution"],
            allocation=plan["allocation"],
            fetch_replanned_state=lambda: (plan, plan["portfolio"], plan["execution"], plan["allocation"]),
            market_data_port=CallableMarketDataPort(
                quote_loader=lambda symbol: QuoteSnapshot(
                    symbol=symbol,
                    as_of="2026-06-24",
                    last_price=100.0,
                )
            ),
            estimate_max_purchase_quantity=lambda *_args, **_kwargs: 10,
            execution_port=CallableExecutionPort(
                lambda _order_intent: (_ for _ in ()).throw(
                    AssertionError("dry run should not submit")
                )
            ),
            notify_issue=lambda _title, _detail: None,
            translator=build_translator("zh"),
            with_prefix=lambda message: message,
            limit_sell_discount=1.0,
            limit_buy_premium=1.005,
            limit_buy_premium_by_symbol={"SOXL": 1.015},
            safe_haven_cash_substitute_threshold_usd=1000.0,
            dry_run_only=True,
        )

        self.assertIn(
            {
                "symbol": "SOXL.US",
                "side": "buy",
                "quantity": 9.0,
                "order_type": "limit",
                "status": "dry_run",
                "price": 101.5,
                "limit_price": 101.5,
            },
            result.dry_run_orders,
        )

    def test_execute_rebalance_cycle_hk_dry_run_uses_hk_suffix_without_broker_submit(self):
        submitted_orders = []
        quoted_symbols = []
        estimated_symbols = []
        prices = {"02800.HK": 30.0, "03033.HK": 20.0}
        plan = _build_plan(
            strategy_profile="hk_global_etf_tactical_rotation",
            strategy_symbols=("02800", "03033"),
            risk_symbols=("02800", "03033"),
            targets={"02800": 90000.0, "03033": 70000.0},
            market_values={"02800": 0.0, "03033": 0.0},
            sellable_quantities={"02800": 0, "03033": 0},
            quantities={"02800": 0, "03033": 0},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=196000.0,
            market_status="Risk on",
            deploy_ratio_text="80.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="HK ETF rotation dry-run",
            available_cash=200000.0,
            total_strategy_equity=200000.0,
            portfolio_rows=(("02800", "03033"),),
            cash_by_currency={"HKD": 200000.0},
        )

        def quote_loader(symbol):
            quoted_symbols.append(symbol)
            return QuoteSnapshot(
                symbol=symbol,
                as_of="2026-06-01",
                last_price=prices[symbol],
            )

        def estimate_max_purchase_quantity(_trade_context, symbol, **_kwargs):
            estimated_symbols.append(symbol)
            return 10000

        result = execute_rebalance_cycle(
            trade_context=object(),
            plan=plan,
            portfolio=plan["portfolio"],
            execution=plan["execution"],
            allocation=plan["allocation"],
            fetch_replanned_state=lambda: (
                plan,
                plan["portfolio"],
                plan["execution"],
                plan["allocation"],
            ),
            market_data_port=CallableMarketDataPort(quote_loader=quote_loader),
            estimate_max_purchase_quantity=estimate_max_purchase_quantity,
            execution_port=CallableExecutionPort(lambda order_intent: submitted_orders.append(order_intent)),
            notify_issue=lambda _title, _detail: None,
            translator=build_translator("zh"),
            with_prefix=lambda message: message,
            limit_sell_discount=1.0,
            limit_buy_premium=1.0,
            dry_run_only=True,
            symbol_suffix=".HK",
            safe_haven_cash_substitute_threshold_usd=1000.0,
        )

        joined_logs = "\n".join(result.logs + result.skip_logs + result.note_logs)
        self.assertTrue(result.action_done)
        self.assertEqual(submitted_orders, [])
        self.assertTrue(quoted_symbols)
        self.assertTrue(estimated_symbols)
        self.assertTrue(all(symbol.endswith(".HK") for symbol in quoted_symbols))
        self.assertTrue(all(symbol.endswith(".HK") for symbol in estimated_symbols))
        self.assertIn("02800.HK", joined_logs)
        self.assertIn("03033.HK", joined_logs)
        self.assertNotIn(".US", joined_logs)
        self.assertGreaterEqual(len(result.dry_run_orders), 1)
        self.assertTrue(all(order["status"] == "dry_run" for order in result.dry_run_orders))
        self.assertTrue(all(order["symbol"].endswith(".HK") for order in result.dry_run_orders))
        self.assertTrue(result.quote_snapshots)
        self.assertTrue(all(snapshot["symbol"].endswith(".HK") for snapshot in result.quote_snapshots))

    def test_run_strategy_prefers_portfolio_port_runtime_path(self):
        sent_messages = []
        observed = {}
        snapshot = PortfolioSnapshot(
            as_of="2026-04-21",
            total_equity=60000.0,
            buying_power=101.95,
            cash_balance=101.95,
            positions=(
                Position(symbol="SOXX", quantity=0, market_value=0.0),
            ),
            metadata={"cash_by_currency": {"USD": 101.95}},
        )
        plan = _build_plan(
            strategy_symbols=("SOXX",),
            risk_symbols=("SOXX",),
            targets={"SOXX": 34718.05},
            market_values={"SOXX": 0.0},
            sellable_quantities={"SOXX": 0},
            quantities={"SOXX": 0},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=101.95,
            market_status="🛡️ DE-LEVER (SOXX)",
            deploy_ratio_text="57.9%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="38.3%",
            signal_message="SOXX 跌破门槛线，防守持有 SOXX 57.9%",
            available_cash=101.95,
            total_strategy_equity=60000.0,
            portfolio_rows=(("SOXX",),),
        )

        rebalance_service.run_strategy(
            runtime=LongBridgeRebalanceRuntime(
                bootstrap=lambda: ("quote-context", "trade-context", {"soxl": {"price": 1.0}}),
                resolve_rebalance_plan=lambda *, indicators, snapshot=None, account_state=None: (
                    observed.setdefault("indicators", indicators),
                    observed.setdefault("snapshot", snapshot),
                    observed.setdefault("account_state", account_state),
                    plan,
                )[-1],
                market_data_port_factory=lambda _quote_context: CallableMarketDataPort(
                    quote_loader=lambda symbol: QuoteSnapshot(
                        symbol=symbol,
                        as_of="2026-04-21",
                        last_price=322.74,
                    )
                ),
                estimate_max_purchase_quantity=lambda *args, **kwargs: 0,
                notifications=CallableNotificationPort(sent_messages.append),
                notify_issue=lambda title, detail: sent_messages.append(f"{title}\n{detail}"),
                portfolio_port_factory=lambda _quote_context, _trade_context: CallablePortfolioPort(
                    lambda: snapshot
                ),
                execution_port_factory=lambda _trade_context: CallableExecutionPort(
                    lambda _order_intent: (_ for _ in ()).throw(AssertionError("unexpected order submit"))
                ),
            ),
            config=LongBridgeRebalanceConfig(
            physical_account_id="lb-test-001",
                limit_sell_discount=0.995,
                limit_buy_premium=1.005,
                separator="━━━━━━━━━━━━━━━━━━",
                translator=build_translator("zh"),
                with_prefix=lambda message: f"[HK/fake-project] {message}",
                strategy_display_name="SOXL/SOXX 半导体趋势收益",
                notify_no_trade_cycles=False,
            ),
        )

        self.assertIs(observed["snapshot"], snapshot)
        self.assertIsNone(observed["account_state"])
        self.assertEqual(observed["indicators"], {"soxl": {"price": 1.0}})
        self.assertEqual(sent_messages, [])

    def test_run_strategy_supports_execution_port_runtime_path(self):
        sent_messages = []
        observed_orders = []
        observed_post_submit = []
        snapshot = PortfolioSnapshot(
            as_of="2026-04-21",
            total_equity=60000.0,
            buying_power=50000.0,
            cash_balance=50000.0,
            positions=(Position(symbol="SOXX", quantity=0, market_value=0.0),),
            metadata={"cash_by_currency": {"USD": 50000.0}},
        )
        plan = _build_plan(
            strategy_symbols=("SOXX",),
            risk_symbols=("SOXX",),
            targets={"SOXX": 34718.05},
            market_values={"SOXX": 0.0},
            sellable_quantities={"SOXX": 0},
            quantities={"SOXX": 0},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=50000.0,
            market_status="🛡️ DE-LEVER (SOXX)",
            deploy_ratio_text="57.9%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="38.3%",
            signal_message="SOXX 跌破门槛线，防守持有 SOXX 57.9%",
            available_cash=50000.0,
            total_strategy_equity=60000.0,
            portfolio_rows=(("SOXX",),),
        )

        rebalance_service.run_strategy(
            runtime=LongBridgeRebalanceRuntime(
                bootstrap=lambda: ("quote-context", "trade-context", {"soxl": {"price": 1.0}}),
                resolve_rebalance_plan=lambda *, indicators, snapshot=None: plan,
                market_data_port_factory=lambda _quote_context: CallableMarketDataPort(
                    quote_loader=lambda symbol: QuoteSnapshot(
                        symbol=symbol,
                        as_of="2026-04-21",
                        last_price=322.74,
                    )
                ),
                estimate_max_purchase_quantity=lambda *args, **kwargs: 200,
                notifications=CallableNotificationPort(sent_messages.append),
                notify_issue=lambda title, detail: sent_messages.append(f"{title}\n{detail}"),
                portfolio_port_factory=lambda _quote_context, _trade_context: CallablePortfolioPort(
                    lambda: snapshot
                ),
                execution_port_factory=lambda _trade_context: CallableExecutionPort(
                    lambda order_intent: (
                        observed_orders.append(order_intent),
                        ExecutionReport(
                            symbol=order_intent.symbol,
                            side=order_intent.side,
                            quantity=order_intent.quantity,
                            status="submitted",
                            broker_order_id="lb-order-1",
                        ),
                    )[-1]
                ),
                post_submit_order=lambda trade_context, order_intent, report: observed_post_submit.append(
                    (trade_context, order_intent.symbol, report.broker_order_id)
                ),
            ),
            config=LongBridgeRebalanceConfig(
            physical_account_id="lb-test-001",
                limit_sell_discount=0.995,
                execution_dedup_enabled=True,
                execution_state_store=ExecutionMarkerStore(local_dir=self.enterContext(TemporaryDirectory())),
                limit_buy_premium=1.005,
                separator="━━━━━━━━━━━━━━━━━━",
                translator=build_translator("zh"),
                with_prefix=lambda message: f"[HK/fake-project] {message}",
                strategy_display_name="SOXL/SOXX 半导体趋势收益",
            ),
        )

        self.assertEqual(len(observed_orders), 1)
        self.assertEqual(observed_orders[0].symbol, "SOXX.US")
        self.assertEqual(observed_orders[0].order_type, "limit")
        self.assertEqual(observed_post_submit, [("trade-context", "SOXX.US", "lb-order-1")])
        self.assertEqual(len(sent_messages), 1)
        self.assertIn("【订单待券商最终确认】", sent_messages[0])

    def test_run_strategy_does_not_submit_with_incomplete_position_valuation(self):
        submitted_orders = []

        class QuoteContext:
            def quote(self, _symbols):
                return []

        class TradeContext:
            def account_balance(self):
                return []

            def stock_positions(self):
                return types.SimpleNamespace(
                    channels=[types.SimpleNamespace(positions=[types.SimpleNamespace(
                        symbol="SOXL.US",
                        quantity=3,
                        available_quantity=3,
                    )])]
                )

        runtime = LongBridgeRebalanceRuntime(
            bootstrap=lambda: (QuoteContext(), TradeContext(), {"trend": "ok"}),
            resolve_rebalance_plan=lambda **_kwargs: (_ for _ in ()).throw(
                AssertionError("incomplete portfolio must not reach planning")
            ),
            market_data_port_factory=lambda _quote_context: CallableMarketDataPort(
                quote_loader=lambda _symbol: (_ for _ in ()).throw(AssertionError("quote should not load"))
            ),
            estimate_max_purchase_quantity=lambda *_args, **_kwargs: (_ for _ in ()).throw(
                AssertionError("buy estimate should not run")
            ),
            notifications=CallableNotificationPort(lambda _message: None),
            notify_issue=lambda _title, _detail: None,
            portfolio_port_factory=lambda quote_context, trade_context: CallablePortfolioPort(
                lambda: fetch_strategy_account_state(quote_context, trade_context, ["SOXL"])
            ),
            execution_port_factory=lambda _trade_context: CallableExecutionPort(
                lambda order_intent: submitted_orders.append(order_intent)
            ),
        )
        config = LongBridgeRebalanceConfig(
            physical_account_id="lb-test-001",
            limit_sell_discount=0.995,
            limit_buy_premium=1.0,
            separator="-",
            translator=build_translator("en"),
            with_prefix=lambda message: message,
            notify_no_trade_cycles=False,
        )

        with self.assertRaisesRegex(RuntimeError, "position valuation incomplete"):
            rebalance_service.run_strategy(runtime=runtime, config=config)

        self.assertEqual(submitted_orders, [])

    def test_unknown_submission_error_keeps_execution_claim_and_does_not_retry(self):
        broker_attempts = []
        claims = set()
        payloads = {}
        plan = _build_plan(
            strategy_symbols=("SOXL",),
            risk_symbols=("SOXL",),
            targets={"SOXL": 400.0},
            market_values={"SOXL": 0.0},
            sellable_quantities={"SOXL": 0},
            quantities={"SOXL": 0},
            current_min_trade=10.0,
            trade_threshold_value=10.0,
            investable_cash=500.0,
            market_status="Risk on",
            deploy_ratio_text="70.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXL target",
            available_cash=500.0,
            total_strategy_equity=500.0,
            portfolio_rows=(("SOXL",),),
        )

        class FakeStore:
            def has_marker(self, marker_key):
                return marker_key in claims

            def claim_marker(self, marker_key, **kwargs):
                if marker_key in claims:
                    return False
                claims.add(marker_key)
                metadata = dict(kwargs.get("metadata") or {})
                payloads[marker_key] = {"metadata": metadata}
                return True

            def read_marker(self, marker_key):
                return payloads.get(marker_key)

            def record_marker(self, *_args, **_kwargs):
                raise AssertionError("unknown submission must retain its original claim")

        def fake_submit_order(*_args, **_kwargs):
            broker_attempts.append("possibly_accepted")
            error = RuntimeError("internal server error")
            error.code = 603203
            raise error

        runtime = LongBridgeRebalanceRuntime(
            bootstrap=lambda: ("quote-context", "trade-context", {"trend": "ok"}),
            resolve_rebalance_plan=lambda *, indicators, snapshot=None: plan,
            market_data_port_factory=lambda _quote_context: CallableMarketDataPort(
                quote_loader=lambda symbol: QuoteSnapshot(
                    symbol=symbol,
                    as_of="2026-04-21",
                    last_price=100.0,
                )
            ),
            estimate_max_purchase_quantity=lambda *_args, **_kwargs: 5,
            notifications=CallableNotificationPort(lambda _message: None),
            notify_issue=lambda _title, _detail: None,
            portfolio_port_factory=lambda _quote_context, _trade_context: CallablePortfolioPort(
                lambda: _build_snapshot(plan)
            ),
            execution_port_factory=lambda trade_context: CallableExecutionPort(
                lambda order_intent: submit_order(
                    trade_context,
                    order_intent.symbol,
                    order_kind=order_intent.order_type,
                    side=order_intent.side,
                    quantity=order_intent.quantity,
                    submitted_price=order_intent.limit_price,
                    pre_place_check=lambda: None,
                )
            ),
        )
        config = LongBridgeRebalanceConfig(
            physical_account_id="lb-test-001",
            limit_sell_discount=0.995,
            limit_buy_premium=1.0,
            separator="-",
            translator=build_translator("en"),
            with_prefix=lambda message: message,
            strategy_profile="soxl_soxx_trend_income",
            execution_dedup_enabled=True,
            execution_state_store=FakeStore(),
            execution_state_account_scope="PAPER",
            notify_no_trade_cycles=False,
        )

        with patch("longbridge_platform.application.longbridge_execution._qpk_submit_order", fake_submit_order):
            result = rebalance_service.run_strategy(runtime=runtime, config=config)
            rebalance_service.run_strategy(runtime=runtime, config=config)

        self.assertFalse(result.action_done)
        self.assertEqual(broker_attempts, ["possibly_accepted"])
        # account-owner fence + execution claim
        self.assertEqual(len(claims), 2)

    def test_run_strategy_blocks_live_next_session_decision_without_routing(self):
        alerts = []
        plan = _build_plan(
            strategy_symbols=("SOXL",),
            risk_symbols=("SOXL",),
            targets={"SOXL": 400.0},
            market_values={"SOXL": 0.0},
            sellable_quantities={"SOXL": 0},
            quantities={"SOXL": 0},
            current_min_trade=10.0,
            trade_threshold_value=10.0,
            investable_cash=500.0,
            market_status="Risk on",
            deploy_ratio_text="70.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXL target",
            available_cash=500.0,
            total_strategy_equity=500.0,
            portfolio_rows=(("SOXL",),),
            signal_date="2026-07-17",
            effective_date="2026-07-20",
        )
        result = rebalance_service.run_strategy(
            runtime=LongBridgeRebalanceRuntime(
                bootstrap=lambda: ("quote-context", "trade-context", {"trend": "ok"}),
                resolve_rebalance_plan=lambda *, indicators, snapshot=None: plan,
                market_data_port_factory=lambda _quote_context: CallableMarketDataPort(
                    quote_loader=lambda _symbol: (_ for _ in ()).throw(AssertionError("quote should not load"))
                ),
                estimate_max_purchase_quantity=lambda *args, **kwargs: (_ for _ in ()).throw(
                    AssertionError("buy estimate should not run")
                ),
                notifications=CallableNotificationPort(lambda _message: None),
                notify_issue=lambda title, detail: alerts.append((title, detail)),
                portfolio_port_factory=lambda _quote_context, _trade_context: CallablePortfolioPort(
                    lambda: _build_snapshot(plan)
                ),
                execution_port_factory=lambda _trade_context: CallableExecutionPort(
                    lambda _order_intent: (_ for _ in ()).throw(AssertionError("order should not submit"))
                ),
            ),
            config=LongBridgeRebalanceConfig(
            physical_account_id="lb-test-001",
                limit_sell_discount=0.995,
                limit_buy_premium=1.005,
                separator="━━━━━━━━━━━━━━━━━━",
                translator=build_translator("en"),
                with_prefix=lambda message: f"[SG/fake-project] {message}",
                strategy_profile="soxl_soxx_trend_income",
                strategy_display_name="SOXL/SOXX Semiconductor Trend Income",
                dry_run_only=False,
                notify_no_trade_cycles=False,
            ),
        )

        self.assertFalse(result.action_done)
        self.assertTrue(result.execution["direct_live_routing_blocked"])
        self.assertEqual(result.execution["direct_live_routing_block_reason"], "durable_execution_command_required")
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0][0], "Next-session execution blocked")
        self.assertIn("signal_date=2026-07-17", alerts[0][1])
        self.assertIn("effective_date=2026-07-20", alerts[0][1])

    def test_live_commands_continue_daily_and_block_old_unknown_orders(self):
        plan = _build_plan(
            strategy_symbols=("SOXL",), risk_symbols=("SOXL",),
            targets={"SOXL": 400.0}, market_values={"SOXL": 0.0},
            sellable_quantities={"SOXL": 0}, quantities={"SOXL": 0},
            current_min_trade=10.0, trade_threshold_value=10.0,
            investable_cash=500.0, available_cash=500.0, total_strategy_equity=500.0,
            market_status="Risk on", deploy_ratio_text="70.0%", income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%", signal_message="SOXL target",
            portfolio_rows=(("SOXL",),), signal_date="2026-07-17", effective_date="2026-07-20",
        )
        command_store = ExecutionCommandStore(local_dir=self.enterContext(TemporaryDirectory()))
        marker_store = ExecutionMarkerStore(local_dir=self.enterContext(TemporaryDirectory()))
        clock = {"day": "2026-07-17", "status": "New"}
        next_days = {"2026-07-17": "2026-07-20", "2026-07-20": "2026-07-21", "2026-07-21": "2026-07-22", "2026-07-22": "2026-07-23"}
        targets = {"2026-07-17": 400.0, "2026-07-20": 300.0, "2026-07-21": 200.0, "2026-07-22": 200.0}
        resolved_new_signals, orders, alerts, frozen_targets, messages = [], [], [], [], []

        def new_plan(**_kwargs):
            resolved_new_signals.append(clock["day"])
            return {**plan, "allocation": {**plan["allocation"], "targets": {"SOXL": targets[clock["day"]]}},
                    "execution": {**plan["execution"], "signal_date": clock["day"], "effective_date": clock["day"] if clock["day"] == "2026-07-22" else next_days[clock["day"]]}}

        def frozen_plan(*, allocation, execution, snapshot):
            frozen_targets.append(allocation["targets"]["SOXL"])
            return {**plan, "allocation": dict(allocation), "execution": dict(execution)}

        runtime = LongBridgeRebalanceRuntime(
            bootstrap=lambda: ("quote", "trade", {"trend": "ok"}),
            resolve_rebalance_plan=new_plan, resolve_frozen_rebalance_plan=frozen_plan,
            market_data_port_factory=lambda _context: CallableMarketDataPort(
                quote_loader=lambda symbol: QuoteSnapshot(symbol=symbol, as_of=clock["day"], last_price=100.0)),
            estimate_max_purchase_quantity=lambda *_args, **_kwargs: 5,
            notifications=CallableNotificationPort(messages.append),
            notify_issue=lambda title, detail: alerts.append((title, detail)),
            portfolio_port_factory=lambda *_contexts: CallablePortfolioPort(
                lambda: replace(_build_snapshot(plan), as_of=clock["day"])),
            execution_port_factory=lambda _context: CallableExecutionPort(
                lambda intent: (orders.append(intent), ExecutionReport(
                    symbol=intent.symbol, side=intent.side, quantity=intent.quantity,
                    status="accepted", broker_order_id=f"broker-{len(orders)}"))[1]),
            fetch_order_status=lambda _context, _order_id: {"status": clock["status"]},
        )
        config = LongBridgeRebalanceConfig(
            limit_sell_discount=0.995, limit_buy_premium=1.005, separator="-",
            translator=build_translator("en"), with_prefix=lambda message: message,
            strategy_profile="russell_top50_leader_rotation", execution_state_account_scope="SG",
            physical_account_id="lb-sg-001", dry_run_only=False, notify_no_trade_cycles=True,
            execution_dedup_enabled=True, execution_state_store=marker_store,
            durable_execution_command_live_enabled=True, execution_command_store=command_store,
            durable_live_execution_session_authorized=True,
            durable_execution_runtime_identity_digest="a" * 64,
        )
        first = rebalance_service.run_strategy(runtime=runtime, config=config)
        self.assertEqual(first.execution["heartbeat_execution_state"], "waiting_window")
        self.assertEqual(messages, [])  # A proven queued command belongs in the digest.
        self.assertEqual(orders, [])
        self.assertIs(command_store.current_state(command_store.list_due("2026-07-20")[0]), ExecutionCommandState.QUEUED)
        rebalance_service.run_strategy(runtime=runtime, config=config)
        self.assertFalse(first.action_done)
        self.assertEqual(first.execution["durable_live_execution_command"]["status"], "QUEUED")
        self.assertEqual(alerts, [])
        self.assertEqual(resolved_new_signals, ["2026-07-17"])
        monday = command_store.list_due("2026-07-20")[0]
        clock["day"] = "2026-07-20"
        consumed = rebalance_service.run_strategy(runtime=runtime, config=config)
        self.assertTrue(consumed.action_done)
        self.assertEqual(consumed.allocation["targets"]["SOXL"], 400.0)
        self.assertEqual(len(command_store.list_due("2026-07-21")), 1)
        self.assertEqual(len(orders), 1)
        clock["day"] = "2026-07-21"
        blocked = rebalance_service.run_strategy(runtime=runtime, config=config)
        self.assertFalse(blocked.action_done)
        self.assertEqual(blocked.execution["heartbeat_execution_state"], "blocked")
        self.assertEqual(len(orders), 1)  # Yesterday's unresolved order blocks today's due command.
        clock["status"] = "Filled"
        resumed = rebalance_service.run_strategy(runtime=runtime, config=config)
        self.assertTrue(resumed.action_done)
        self.assertEqual(resumed.allocation["targets"]["SOXL"], 300.0)
        self.assertEqual(len(orders), 2)
        self.assertIs(command_store.current_state(monday), ExecutionCommandState.FILLED)
        self.assertEqual(resolved_new_signals, list(next_days)[:-1])
        self.assertEqual(len(command_store.list_due("2026-07-22")), 1)
        duplicate = command_store.list_due("2026-07-22")[0]
        command_store.append_event(duplicate, next_state=ExecutionCommandState.CANCELLED)
        from longbridge_platform.application.durable_execution_commands import build_live_execution_command
        dedup_command = build_live_execution_command(
            platform="longbridge", account_scope="SG", strategy_profile=config.strategy_profile,
            physical_account_id=config.physical_account_id,
            runtime_identity_digest=config.durable_execution_runtime_identity_digest,
            execution={**duplicate.intent["execution"], "signal_date": "2026-07-22", "effective_date": "2026-07-22"},
            allocation=duplicate.intent["allocation"],
        )
        command_store.enqueue(dedup_command)
        clock["day"] = "2026-07-22"
        with patch.object(type(marker_store), "has_marker", return_value=True):
            deduplicated = rebalance_service.run_strategy(runtime=runtime, config=config)
        self.assertFalse(deduplicated.action_done)
        generated = [
            command for command in rebalance_service.list_live_execution_commands(command_store)
            if command.command_id == dedup_command.command_id
        ]
        self.assertEqual(len(generated), 1)
        self.assertEqual(command_store.current_state(generated[0]), ExecutionCommandState.CANCELLED)
        self.assertEqual(len(orders), 2)
        read_error_command = build_live_execution_command(
            platform="longbridge", account_scope="SG", strategy_profile=config.strategy_profile,
            physical_account_id=config.physical_account_id,
            runtime_identity_digest=config.durable_execution_runtime_identity_digest,
            execution={**duplicate.intent["execution"], "signal_date": "2026-07-23", "effective_date": "2026-07-23"},
            allocation=duplicate.intent["allocation"],
        )
        command_store.enqueue(read_error_command)
        clock["day"] = "2026-07-23"
        with patch.object(type(marker_store), "has_marker", side_effect=RuntimeError("marker unavailable")):
            read_error = rebalance_service.run_strategy(runtime=runtime, config=config)
        self.assertFalse(read_error.action_done)
        self.assertEqual(command_store.current_state(read_error_command), ExecutionCommandState.CLAIMED)
        self.assertEqual(len(orders), 2)

    def test_terminal_stale_live_command_is_ignored_before_current_cycle(self):
        from longbridge_platform.application.durable_execution_commands import build_live_execution_command

        plan = _build_plan(
            strategy_symbols=("SOXL",), risk_symbols=("SOXL",),
            targets={"SOXL": 400.0}, market_values={"SOXL": 0.0},
            sellable_quantities={"SOXL": 0}, quantities={"SOXL": 0},
            current_min_trade=10.0, trade_threshold_value=10.0,
            investable_cash=500.0, available_cash=500.0, total_strategy_equity=500.0,
            market_status="Risk on", deploy_ratio_text="70.0%", income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%", signal_message="SOXL target",
            portfolio_rows=(("SOXL",),), signal_date="2026-04-21", effective_date="2026-04-22",
        )
        command_store = ExecutionCommandStore(local_dir=self.enterContext(TemporaryDirectory()))
        stale = build_live_execution_command(
            platform="longbridge", account_scope="SG", strategy_profile="russell_top50_leader_rotation",
            physical_account_id="lb-sg-001", runtime_identity_digest="b" * 64,
            execution={**plan["execution"], "signal_date": "2026-04-20", "effective_date": "2026-04-21"},
            allocation=plan["allocation"],
        )
        self.assertTrue(command_store.enqueue(stale))
        command_store.append_event(stale, next_state=ExecutionCommandState.CANCELLED)
        orders = []
        runtime = LongBridgeRebalanceRuntime(
            bootstrap=lambda: ("quote", "trade", {"trend": "ok"}),
            resolve_rebalance_plan=lambda **_kwargs: plan,
            market_data_port_factory=lambda _context: CallableMarketDataPort(
                quote_loader=lambda symbol: QuoteSnapshot(symbol=symbol, as_of="2026-04-21", last_price=100.0)),
            estimate_max_purchase_quantity=lambda *_args, **_kwargs: 5,
            notifications=CallableNotificationPort(lambda _message: None),
            notify_issue=lambda *_args: None,
            portfolio_port_factory=lambda *_contexts: CallablePortfolioPort(lambda: _build_snapshot(plan)),
            execution_port_factory=lambda _context: CallableExecutionPort(lambda order: orders.append(order)),
            resolve_frozen_rebalance_plan=lambda **_kwargs: plan,
        )
        config = LongBridgeRebalanceConfig(
            limit_sell_discount=0.995, limit_buy_premium=1.005, separator="-",
            translator=build_translator("en"), with_prefix=lambda message: message,
            strategy_profile="russell_top50_leader_rotation", execution_state_account_scope="SG",
            physical_account_id="lb-sg-001", dry_run_only=False, notify_no_trade_cycles=False,
            durable_execution_command_live_enabled=True, execution_command_store=command_store,
            durable_live_execution_session_authorized=True,
            durable_execution_runtime_identity_digest="a" * 64,
        )

        result = rebalance_service.run_strategy(runtime=runtime, config=config)

        self.assertFalse(result.action_done)
        self.assertEqual(orders, [])
        self.assertIs(command_store.current_state(stale), ExecutionCommandState.CANCELLED)
        self.assertEqual(len(rebalance_service.list_live_execution_commands(command_store)), 2)


    def test_same_day_terminal_live_command_prevents_duplicate_command_or_submit(self):
        from longbridge_platform.application.durable_execution_commands import build_live_execution_command

        plan = _build_plan(
            strategy_symbols=("SOXL",), risk_symbols=("SOXL",),
            targets={"SOXL": 400.0}, market_values={"SOXL": 0.0},
            sellable_quantities={"SOXL": 0}, quantities={"SOXL": 0},
            current_min_trade=10.0, trade_threshold_value=10.0,
            investable_cash=500.0, available_cash=500.0, total_strategy_equity=500.0,
            market_status="Risk on", deploy_ratio_text="70.0%", income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%", signal_message="SOXL target",
            portfolio_rows=(("SOXL",),), signal_date="2026-04-21", effective_date="2026-04-22",
        )
        command_store = ExecutionCommandStore(local_dir=self.enterContext(TemporaryDirectory()))
        terminal = build_live_execution_command(
            platform="longbridge", account_scope="SG", strategy_profile="russell_top50_leader_rotation",
            physical_account_id="lb-sg-001", runtime_identity_digest="b" * 64,
            execution=plan["execution"], allocation=plan["allocation"],
        )
        self.assertTrue(command_store.enqueue(terminal))
        command_store.append_event(terminal, next_state=ExecutionCommandState.CANCELLED)
        orders = []
        runtime = LongBridgeRebalanceRuntime(
            bootstrap=lambda: ("quote", "trade", {"trend": "ok"}),
            resolve_rebalance_plan=lambda **_kwargs: plan,
            market_data_port_factory=lambda _context: CallableMarketDataPort(
                quote_loader=lambda symbol: QuoteSnapshot(symbol=symbol, as_of="2026-04-21", last_price=100.0)),
            estimate_max_purchase_quantity=lambda *_args, **_kwargs: 5,
            notifications=CallableNotificationPort(lambda _message: None),
            notify_issue=lambda *_args: None,
            portfolio_port_factory=lambda *_contexts: CallablePortfolioPort(lambda: _build_snapshot(plan)),
            execution_port_factory=lambda _context: CallableExecutionPort(lambda order: orders.append(order)),
            resolve_frozen_rebalance_plan=lambda **_kwargs: plan,
        )
        config = LongBridgeRebalanceConfig(
            limit_sell_discount=0.995, limit_buy_premium=1.005, separator="-",
            translator=build_translator("en"), with_prefix=lambda message: message,
            strategy_profile="russell_top50_leader_rotation", execution_state_account_scope="SG",
            physical_account_id="lb-sg-001", dry_run_only=False, notify_no_trade_cycles=False,
            durable_execution_command_live_enabled=True, execution_command_store=command_store,
            durable_live_execution_session_authorized=True,
            durable_execution_runtime_identity_digest="a" * 64,
        )

        result = rebalance_service.run_strategy(runtime=runtime, config=config)

        self.assertFalse(result.action_done)
        self.assertTrue(result.execution["direct_live_routing_blocked"])
        self.assertEqual(orders, [])
        self.assertEqual(rebalance_service.list_live_execution_commands(command_store), (terminal,))
        self.assertIs(command_store.current_state(terminal), ExecutionCommandState.CANCELLED)

    def test_queued_stale_live_command_blocks_without_store_or_broker_writes(self):
        from longbridge_platform.application.durable_execution_commands import build_live_execution_command

        plan = _build_plan(
            strategy_symbols=("SOXL",), risk_symbols=("SOXL",),
            targets={"SOXL": 400.0}, market_values={"SOXL": 0.0},
            sellable_quantities={"SOXL": 0}, quantities={"SOXL": 0},
            current_min_trade=10.0, trade_threshold_value=10.0,
            investable_cash=500.0, available_cash=500.0, total_strategy_equity=500.0,
            market_status="Risk on", deploy_ratio_text="70.0%", income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%", signal_message="SOXL target",
            portfolio_rows=(("SOXL",),), signal_date="2026-04-21", effective_date="2026-04-22",
        )
        command_store = ExecutionCommandStore(local_dir=self.enterContext(TemporaryDirectory()))
        stale = build_live_execution_command(
            platform="longbridge", account_scope="SG", strategy_profile="russell_top50_leader_rotation",
            physical_account_id="lb-sg-001", runtime_identity_digest="b" * 64,
            execution=plan["execution"], allocation=plan["allocation"],
        )
        valid = build_live_execution_command(
            platform="longbridge", account_scope="SG", strategy_profile="russell_top50_leader_rotation",
            physical_account_id="lb-sg-001", runtime_identity_digest="a" * 64,
            execution=plan["execution"], allocation=plan["allocation"],
        )
        self.assertTrue(command_store.enqueue(valid))
        self.assertTrue(command_store.enqueue(stale))
        issues = []
        messages = []
        runtime = LongBridgeRebalanceRuntime(
            bootstrap=lambda: ("quote", "trade", {"trend": "ok"}),
            resolve_rebalance_plan=lambda **_kwargs: (_ for _ in ()).throw(AssertionError("must not evaluate")),
            market_data_port_factory=lambda _context: CallableMarketDataPort(
                quote_loader=lambda _symbol: (_ for _ in ()).throw(AssertionError("must not load quote"))),
            estimate_max_purchase_quantity=lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not estimate")),
            notifications=CallableNotificationPort(messages.append),
            notify_issue=lambda title, detail: issues.append((title, detail)),
            portfolio_port_factory=lambda *_contexts: CallablePortfolioPort(
                lambda: (_ for _ in ()).throw(AssertionError("must not load snapshot"))),
            execution_port_factory=lambda _context: CallableExecutionPort(
                lambda _order: (_ for _ in ()).throw(AssertionError("must not submit"))),
        )
        config = LongBridgeRebalanceConfig(
            limit_sell_discount=0.995, limit_buy_premium=1.005, separator="-",
            translator=build_translator("en"), with_prefix=lambda message: message,
            strategy_profile="russell_top50_leader_rotation", execution_state_account_scope="SG",
            physical_account_id="lb-sg-001", dry_run_only=False, notify_no_trade_cycles=False,
            durable_execution_command_live_enabled=True, execution_command_store=command_store,
            durable_live_execution_session_authorized=True,
            durable_execution_runtime_identity_digest="a" * 64,
        )

        with patch.object(rebalance_service, "list_live_execution_commands", return_value=(valid, stale)), patch.object(
            rebalance_service, "_reconcile_live_command"
        ) as reconcile:
            result = rebalance_service.run_strategy(runtime=runtime, config=config)

        self.assertFalse(result.action_done)
        self.assertEqual(result.execution["execution_status"], "blocked")
        self.assertEqual(result.execution["blocked_reason"], "durable_live_execution_command_binding_invalid")
        self.assertEqual(result.execution["durable_live_execution_command"]["status"], "BLOCKED_INVALID_BINDING")
        self.assertEqual(issues, [("Durable live execution blocked", "Durable live execution command binding is invalid; broker orders blocked")])
        self.assertEqual(len(messages), 1)
        self.assertIn("Execution blocked; no new orders submitted this cycle", messages[0])
        reconcile.assert_not_called()
        self.assertIs(command_store.current_state(valid), ExecutionCommandState.QUEUED)
        self.assertIs(command_store.current_state(stale), ExecutionCommandState.QUEUED)
        self.assertEqual(command_store.events(valid), ())
        self.assertEqual(command_store.events(stale), ())
        self.assertEqual(len(rebalance_service.list_live_execution_commands(command_store)), 2)

    def test_completed_session_soxl_consumes_today_once_and_blocks_unmarked_old_queue(self):
        from longbridge_platform.application.durable_execution_commands import build_live_execution_command

        plan = _build_plan(
            strategy_symbols=("SOXL",), risk_symbols=("SOXL",),
            targets={"SOXL": 400.0}, market_values={"SOXL": 0.0},
            sellable_quantities={"SOXL": 0}, quantities={"SOXL": 0},
            current_min_trade=10.0, trade_threshold_value=10.0,
            investable_cash=500.0, available_cash=500.0, total_strategy_equity=500.0,
            market_status="Risk on", deploy_ratio_text="70.0%", income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%", signal_message="SOXL target",
            portfolio_rows=(("SOXL",),), signal_date="2026-07-02", effective_date="2026-07-06",
        )
        plan["execution"].update(completed_session_date="2026-07-02", generated_at="2026-07-06T19:45:00+00:00")
        store = ExecutionCommandStore(local_dir=self.enterContext(TemporaryDirectory()))
        markers = ExecutionMarkerStore(local_dir=self.enterContext(TemporaryDirectory()))
        orders, plans = [], []
        runtime = LongBridgeRebalanceRuntime(
            bootstrap=lambda: ("quote", "trade", {"trend": "ok"}),
            resolve_rebalance_plan=lambda **_kwargs: (plans.append(True), plan)[1],
            resolve_frozen_rebalance_plan=lambda *, allocation, execution, snapshot: {
                **plan, "allocation": dict(allocation), "execution": dict(execution),
            },
            market_data_port_factory=lambda _context: CallableMarketDataPort(
                quote_loader=lambda symbol: QuoteSnapshot(symbol=symbol, as_of="2026-07-06", last_price=100.0)),
            estimate_max_purchase_quantity=lambda *_args, **_kwargs: 5,
            notifications=CallableNotificationPort(lambda _message: None), notify_issue=lambda *_args: None,
            portfolio_port_factory=lambda *_contexts: CallablePortfolioPort(
                lambda: replace(_build_snapshot(plan), as_of="2026-07-06")),
            execution_port_factory=lambda _context: CallableExecutionPort(
                lambda intent: (orders.append(intent), ExecutionReport(
                    symbol=intent.symbol, side=intent.side, quantity=intent.quantity,
                    status="accepted", broker_order_id="same-day"))[1]),
        )
        config = LongBridgeRebalanceConfig(
            limit_sell_discount=0.995, limit_buy_premium=1.005, separator="-",
            translator=build_translator("en"), with_prefix=lambda message: message,
            strategy_profile="soxl_soxx_trend_income", execution_state_account_scope="SG",
            physical_account_id="lb-sg-001", dry_run_only=False, notify_no_trade_cycles=False,
            execution_dedup_enabled=True, execution_state_store=markers,
            durable_execution_command_live_enabled=True, execution_command_store=store,
            durable_live_execution_session_authorized=True, durable_execution_runtime_identity_digest="a" * 64,
        )

        first = rebalance_service.run_strategy(runtime=runtime, config=config)
        second = rebalance_service.run_strategy(runtime=runtime, config=config)

        self.assertTrue(first.action_done)
        self.assertFalse(second.action_done)
        self.assertEqual(len(plans), 1)
        self.assertEqual(len(orders), 1)
        command = rebalance_service.list_live_execution_commands(store)[0]
        self.assertEqual((command.signal_date, command.effective_date), ("2026-07-02", "2026-07-06"))

        terminal_store = ExecutionCommandStore(local_dir=self.enterContext(TemporaryDirectory()))
        terminal = build_live_execution_command(
            platform="longbridge", account_scope="SG", strategy_profile="soxl_soxx_trend_income",
            physical_account_id="lb-sg-001", runtime_identity_digest="a" * 64,
            execution=plan["execution"], allocation=plan["allocation"],
        )
        self.assertTrue(terminal_store.enqueue(terminal))
        terminal_store.append_event(terminal, next_state=ExecutionCommandState.CANCELLED)
        plan["allocation"]["targets"] = {"SOXL": 999.0}  # A changed target must not create a same-day replacement.
        terminal_reentry = rebalance_service.run_strategy(
            runtime=runtime, config=replace(config, execution_command_store=terminal_store)
        )
        self.assertFalse(terminal_reentry.action_done)
        self.assertEqual(len(plans), 1)
        self.assertEqual(len(orders), 1)
        self.assertEqual(len(rebalance_service.list_live_execution_commands(terminal_store)), 1)
        self.assertEqual(terminal.intent["allocation"]["targets"], {"SOXL": 400.0})
        self.assertIs(terminal_store.current_state(terminal), ExecutionCommandState.CANCELLED)

        stale_marker = build_live_execution_command(
            platform="longbridge", account_scope="SG", strategy_profile="soxl_soxx_trend_income",
            physical_account_id="lb-sg-001", runtime_identity_digest="a" * 64,
            execution={**terminal.intent["execution"], "effective_date": "2026-07-07"},
            allocation=terminal.intent["allocation"],
        )
        self.assertFalse(rebalance_service._is_completed_session_soxl_command(stale_marker))

        old_store = ExecutionCommandStore(local_dir=self.enterContext(TemporaryDirectory()))
        old = build_live_execution_command(
            platform="longbridge", account_scope="SG", strategy_profile="soxl_soxx_trend_income",
            physical_account_id="lb-sg-001", runtime_identity_digest="a" * 64,
            execution={key: value for key, value in plan["execution"].items() if key != "completed_session_date"},
            allocation=plan["allocation"],
        )
        self.assertTrue(old_store.enqueue(old))
        blocked = rebalance_service.run_strategy(
            runtime=runtime, config=replace(config, execution_command_store=old_store)
        )
        self.assertFalse(blocked.action_done)
        self.assertTrue(blocked.execution["direct_live_routing_blocked"])
        self.assertEqual(len(plans), 1)
        self.assertEqual(len(orders), 1)

    def test_live_order_detail_normalizes_real_sdk_enum_and_checks_identity(self):
        from longbridge_platform.application.longbridge_execution import fetch_live_order_status
        from longport.openapi import OrderStatus
        context = types.SimpleNamespace(order_detail=Mock(return_value=types.SimpleNamespace(
            order_id="broker-1", status=OrderStatus.Filled,
            executed_quantity="3", executed_price="100", msg="")))
        self.assertEqual(fetch_live_order_status(context, "broker-1")["status"], "Filled")
        context.order_detail.assert_called_once_with("broker-1")
        context.order_detail.return_value.order_id = "different-order"
        self.assertIsNone(fetch_live_order_status(context, "broker-1"))
        context.order_detail.side_effect = RuntimeError("private broker failure")
        self.assertIsNone(fetch_live_order_status(context, "broker-1"))

    def test_run_strategy_skips_when_execution_marker_already_exists(self):
        sent_messages = []
        checked_keys = []
        plan = _build_plan(
            strategy_symbols=("SOXX",),
            risk_symbols=("SOXX",),
            targets={"SOXX": 500.0},
            market_values={"SOXX": 0.0},
            sellable_quantities={"SOXX": 0},
            quantities={"SOXX": 0},
            current_min_trade=10.0,
            trade_threshold_value=10.0,
            investable_cash=600.0,
            market_status="Risk on",
            deploy_ratio_text="100.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="duplicate signal",
            available_cash=600.0,
            total_strategy_equity=600.0,
            portfolio_rows=(("SOXX",),),
            signal_date="2026-06-01",
            effective_date="2026-06-02",
        )

        class FakeStore:
            def has_marker(self, marker_key):
                checked_keys.append(marker_key)
                return True

            def record_marker(self, *_args, **_kwargs):
                raise AssertionError("duplicate run must not record a new marker")

        rebalance_service.run_strategy(
            runtime=LongBridgeRebalanceRuntime(
                bootstrap=lambda: ("quote-context", "trade-context", {"trend": "ok"}),
                resolve_rebalance_plan=lambda *, indicators, snapshot=None, account_state=None: plan,
                market_data_port_factory=lambda _quote_context: CallableMarketDataPort(
                    quote_loader=lambda _symbol: (_ for _ in ()).throw(AssertionError("quote should not load"))
                ),
                estimate_max_purchase_quantity=lambda *args, **kwargs: (_ for _ in ()).throw(
                    AssertionError("buy estimate should not run")
                ),
                notifications=CallableNotificationPort(sent_messages.append),
                notify_issue=lambda title, detail: sent_messages.append(f"{title}\n{detail}"),
                portfolio_port_factory=lambda _quote_context, _trade_context: CallablePortfolioPort(
                    lambda: _build_snapshot(plan)
                ),
                execution_port_factory=lambda _trade_context: CallableExecutionPort(
                    lambda _order_intent: (_ for _ in ()).throw(AssertionError("order should not submit"))
                ),
            ),
            config=LongBridgeRebalanceConfig(
            physical_account_id="lb-test-001",
                limit_sell_discount=0.995,
                limit_buy_premium=1.005,
                separator="━━━━━━━━━━━━━━━━━━",
                translator=build_translator("zh"),
                with_prefix=lambda message: f"[PAPER/fake-project] {message}",
                strategy_profile="soxl_soxx_trend_income",
                strategy_display_name="SOXL/SOXX 半导体趋势收益",
                dry_run_only=True,
                execution_dedup_enabled=True,
                execution_state_store=FakeStore(),
                execution_state_account_scope="PAPER",
            ),
        )

        self.assertEqual(len(checked_keys), 1)
        self.assertIn("paper", checked_keys[0])
        self.assertEqual(sent_messages, [])

    def test_run_strategy_dry_run_bypasses_execution_marker_when_env_enabled(self):
        os.environ[rebalance_service.DRY_RUN_BYPASS_EXECUTION_MARKER_ENV] = "true"
        self.addCleanup(os.environ.pop, rebalance_service.DRY_RUN_BYPASS_EXECUTION_MARKER_ENV, None)

        sent_messages = []
        checked_keys = []
        recorded_markers = []
        plan = _build_plan(
            strategy_symbols=("SOXX",),
            risk_symbols=("SOXX",),
            targets={"SOXX": 500.0},
            market_values={"SOXX": 0.0},
            sellable_quantities={"SOXX": 0},
            quantities={"SOXX": 0},
            current_min_trade=10.0,
            trade_threshold_value=10.0,
            investable_cash=600.0,
            market_status="Risk on",
            deploy_ratio_text="100.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="duplicate signal",
            available_cash=600.0,
            total_strategy_equity=600.0,
            portfolio_rows=(("SOXX",),),
            signal_date="2026-06-01",
            effective_date="2026-06-02",
        )

        class FakeStore:
            def has_marker(self, marker_key):
                checked_keys.append(marker_key)
                return True

            def record_marker(self, *args, **kwargs):
                recorded_markers.append((args, kwargs))

        rebalance_service.run_strategy(
            runtime=LongBridgeRebalanceRuntime(
                bootstrap=lambda: ("quote-context", "trade-context", {"trend": "ok"}),
                resolve_rebalance_plan=lambda *, indicators, snapshot=None, account_state=None: plan,
                market_data_port_factory=lambda _quote_context: CallableMarketDataPort(
                    quote_loader=lambda symbol: QuoteSnapshot(
                        symbol=symbol,
                        as_of="2026-06-01",
                        last_price=100.0,
                    )
                ),
                estimate_max_purchase_quantity=lambda *args, **kwargs: 10,
                notifications=CallableNotificationPort(sent_messages.append),
                notify_issue=lambda title, detail: sent_messages.append(f"{title}\n{detail}"),
                portfolio_port_factory=lambda _quote_context, _trade_context: CallablePortfolioPort(
                    lambda: _build_snapshot(plan)
                ),
                execution_port_factory=lambda _trade_context: CallableExecutionPort(
                    lambda _order_intent: (_ for _ in ()).throw(AssertionError("dry-run should not submit"))
                ),
            ),
            config=LongBridgeRebalanceConfig(
                physical_account_id="lb-test-001",
                limit_sell_discount=0.995,
                limit_buy_premium=1.005,
                separator="━━━━━━━━━━━━━━━━━━",
                translator=build_translator("zh"),
                with_prefix=lambda message: f"[PAPER/fake-project] {message}",
                strategy_profile="soxl_soxx_trend_income",
                strategy_display_name="SOXL/SOXX 半导体趋势收益",
                dry_run_only=True,
                execution_dedup_enabled=True,
                execution_state_store=FakeStore(),
                execution_state_account_scope="PAPER",
            ),
        )

        # Bypass must skip the has_marker dedup read entirely and must not
        # write a marker for this dry-run cycle, even though the store would
        # report an existing marker.
        self.assertEqual(checked_keys, [])
        self.assertEqual(recorded_markers, [])
        self.assertEqual(sent_messages, [])

    def test_observed_paper_validation_requires_journal_before_bootstrap(self):
        from longbridge_platform.application.validation_cycle_observation import observe

        good_store = types.SimpleNamespace(has_marker=lambda _: False, has_prior_execution_report=lambda **_: False)
        bootstrap = Mock(side_effect=RuntimeError("bootstrap reached"))
        runtime = types.SimpleNamespace(bootstrap=bootstrap, notifications=types.SimpleNamespace(send_text=Mock()))
        base = dict(with_prefix=lambda message: message, dry_run_only=True,
                    execution_dedup_enabled=True, execution_state_store=good_store)
        cases = [
            ({"execution_dedup_enabled": False}, False),
            ({"execution_state_store": None}, False),
            ({"execution_state_store": types.SimpleNamespace(has_marker=lambda _: False)}, False),
            ({"execution_state_store": types.SimpleNamespace(has_prior_execution_report=lambda **_: False)}, False),
            ({}, True),
        ]
        for changes, bypass in cases:
            with self.subTest(changes=changes, bypass=bypass):
                bootstrap.reset_mock()
                config = types.SimpleNamespace(**(base | changes))
                with patch.dict(os.environ, {"DRY_RUN_BYPASS_EXECUTION_MARKER": "true" if bypass else "false"}), observe(None, None):
                    with self.assertRaisesRegex(RuntimeError, "^validation_journal_unavailable$"):
                        rebalance_service.run_strategy(runtime=runtime, config=config)
                bootstrap.assert_not_called()
        bootstrap.reset_mock()
        with patch.dict(os.environ, {"DRY_RUN_BYPASS_EXECUTION_MARKER": "false"}), observe(None, None):
            with self.assertRaisesRegex(RuntimeError, "^bootstrap reached$"):
                rebalance_service.run_strategy(runtime=runtime, config=types.SimpleNamespace(**base))
        bootstrap.assert_called_once()
        bootstrap.reset_mock()
        with self.assertRaisesRegex(RuntimeError, "^bootstrap reached$"):
            rebalance_service.run_strategy(runtime=runtime, config=types.SimpleNamespace(**(base | {"execution_dedup_enabled": False})))
        bootstrap.assert_called_once()

    def test_observed_paper_validation_rejects_enabled_writers_before_bootstrap(self):
        from longbridge_platform.application.validation_cycle_observation import observe

        store = types.SimpleNamespace(has_marker=lambda _: False, has_prior_execution_report=lambda **_: False)
        bootstrap = Mock(side_effect=RuntimeError("bootstrap reached"))
        runtime = types.SimpleNamespace(bootstrap=bootstrap, notifications=types.SimpleNamespace(send_text=Mock()))
        base = dict(with_prefix=lambda message: message, dry_run_only=True,
                    execution_dedup_enabled=True, execution_state_store=store)
        for field in ("strategy_risk_state_paper_enabled", "durable_execution_command_paper_enabled", "durable_execution_command_live_enabled"):
            with self.subTest(field=field), observe(None, None):
                config = types.SimpleNamespace(**(base | {field: True}))
                with self.assertRaisesRegex(RuntimeError, "^validation_side_effect_enabled$"):
                    rebalance_service.run_strategy(runtime=runtime, config=config)
                bootstrap.assert_not_called()
        bootstrap.reset_mock()
        with self.assertRaisesRegex(RuntimeError, "^bootstrap reached$"):
            rebalance_service.run_strategy(runtime=runtime, config=types.SimpleNamespace(**(base | {"strategy_risk_state_paper_enabled": True})))
        bootstrap.assert_called_once()

    def test_observed_paper_validation_rejects_unreadable_journal(self):
        from longbridge_platform.application.validation_cycle_observation import observe

        plan = _build_plan(
            strategy_symbols=("SOXX",), risk_symbols=("SOXX",), targets={"SOXX": 500.0},
            market_values={"SOXX": 0.0}, sellable_quantities={"SOXX": 0}, quantities={"SOXX": 0},
            current_min_trade=10.0, trade_threshold_value=10.0, investable_cash=600.0,
            market_status="Risk on", deploy_ratio_text="100.0%", income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%", signal_message="test", available_cash=600.0,
            total_strategy_equity=600.0, portfolio_rows=(("SOXX",),),
            signal_date="2026-06-01", effective_date="2026-06-02",
        )
        for failure in ("marker", "report", None):
            with self.subTest(failure=failure):
                store = Mock()
                store.has_marker.side_effect = RuntimeError("sensitive detail") if failure == "marker" else None
                store.has_marker.return_value = False
                store.has_prior_execution_report.side_effect = RuntimeError("sensitive detail") if failure == "report" else None
                store.has_prior_execution_report.return_value = True
                notify = Mock()
                execute = Mock(side_effect=AssertionError("execution must not run"))
                runtime = LongBridgeRebalanceRuntime(
                    bootstrap=lambda: ("quote", "trade", {}),
                    resolve_rebalance_plan=lambda **kwargs: plan,
                    market_data_port_factory=lambda _: CallableMarketDataPort(quote_loader=lambda _: None),
                    estimate_max_purchase_quantity=lambda *args, **kwargs: 0,
                    notifications=CallableNotificationPort(lambda _: None), notify_issue=notify,
                    portfolio_port_factory=lambda *_: CallablePortfolioPort(lambda: _build_snapshot(plan)),
                    execution_port_factory=lambda _: CallableExecutionPort(lambda _: None),
                )
                config = LongBridgeRebalanceConfig(
                    physical_account_id="lb-test-001", limit_sell_discount=0.995, limit_buy_premium=1.005,
                    separator="-", translator=build_translator("en"), with_prefix=lambda message: message,
                    strategy_profile="soxl_soxx_trend_income", dry_run_only=True,
                    execution_dedup_enabled=True, execution_state_store=store,
                    execution_state_account_scope="PAPER",
                )
                telemetry = Mock()
                with patch.object(rebalance_service, "execute_rebalance_cycle", execute), patch.object(rebalance_service, "_record_platform_execution_telemetry", telemetry), patch.object(rebalance_service.validation_cycle_observation, "strict_prior_report_exists", side_effect=lambda _store, **kwargs: store.has_prior_execution_report(**kwargs)), observe(None, None):
                    if failure:
                        with self.assertRaisesRegex(RuntimeError, "^validation_journal_read_failed$"):
                            rebalance_service.run_strategy(runtime=runtime, config=config)
                        notify.assert_not_called()
                    else:
                        rebalance_service.run_strategy(runtime=runtime, config=config)
                    execute.assert_not_called()
                    store.record_marker.assert_not_called()
                    store.record_outcome.assert_not_called()
                    telemetry.assert_not_called()

                if failure == "marker":
                    notify.reset_mock()
                    with patch.object(rebalance_service, "execute_rebalance_cycle", execute):
                        rebalance_service.run_strategy(runtime=runtime, config=config)
                    self.assertEqual(notify.call_count, 1)
                    execute.assert_not_called()
                elif failure == "report":
                    notify.reset_mock()
                    with patch.object(rebalance_service, "execute_rebalance_cycle", execute):
                        with self.assertRaisesRegex(AssertionError, "execution must not run"):
                            rebalance_service.run_strategy(runtime=runtime, config=config)
                    self.assertEqual(notify.call_count, 1)
                    execute.assert_called_once()

        with patch.object(rebalance_service, "_build_execution_marker_key", return_value=""), observe(None, None):
            with self.assertRaisesRegex(RuntimeError, "^validation_journal_unavailable$"):
                rebalance_service.run_strategy(runtime=runtime, config=config)
        store.has_marker.return_value = False
        store.has_prior_execution_report.return_value = False
        result = types.SimpleNamespace(dry_run_orders=(object(),), pending_orders=(), action_done=False)
        with patch.object(rebalance_service, "execute_rebalance_cycle", return_value=result), patch.object(rebalance_service.validation_cycle_observation, "strict_prior_report_exists", return_value=False), observe(None, None):
            with self.assertRaisesRegex(RuntimeError, "^validation_marker_write_blocked$"):
                rebalance_service.run_strategy(runtime=runtime, config=config)
        store.record_marker.assert_not_called()
        store.record_outcome.assert_not_called()

    def test_observed_cycle_without_dates_stops_before_execution_or_writes(self):
        from longbridge_platform.application.validation_cycle_observation import observe

        plan = _build_plan(
            strategy_symbols=("SOXX",), risk_symbols=("SOXX",), targets={"SOXX": 500.0},
            market_values={"SOXX": 0.0}, sellable_quantities={"SOXX": 0}, quantities={"SOXX": 0},
            current_min_trade=10.0, trade_threshold_value=10.0, investable_cash=600.0,
            market_status="Risk on", deploy_ratio_text="100.0%", income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%", signal_message="test", available_cash=600.0,
            total_strategy_equity=600.0, portfolio_rows=(("SOXX",),),
            signal_date=None, effective_date=None,
        )
        store = Mock()
        runtime = LongBridgeRebalanceRuntime(
            bootstrap=lambda: ("quote", "trade", {}), resolve_rebalance_plan=lambda **kwargs: plan,
            market_data_port_factory=lambda _: CallableMarketDataPort(quote_loader=lambda _: None),
            estimate_max_purchase_quantity=lambda *args, **kwargs: 0,
            notifications=CallableNotificationPort(lambda _: None), notify_issue=Mock(),
            portfolio_port_factory=lambda *_: CallablePortfolioPort(lambda: _build_snapshot(plan)),
            execution_port_factory=lambda _: CallableExecutionPort(lambda _: None),
        )
        config = LongBridgeRebalanceConfig(
            physical_account_id="lb-test-001", limit_sell_discount=0.995, limit_buy_premium=1.005,
            separator="-", translator=build_translator("en"), with_prefix=lambda message: message,
            strategy_profile="soxl_soxx_trend_income", dry_run_only=True, execution_dedup_enabled=True,
            execution_state_store=store, execution_state_account_scope="PAPER",
        )
        with patch.object(rebalance_service, "execute_rebalance_cycle") as execute, \
             patch.object(rebalance_service, "claim_account_owner") as claim, \
             patch.object(rebalance_service, "_record_platform_execution_telemetry") as telemetry, \
             patch.object(rebalance_service.validation_cycle_observation, "strict_prior_report_exists") as scan, \
             observe(None, None):
            with self.assertRaisesRegex(RuntimeError, "^validation_journal_unavailable$"):
                rebalance_service.run_strategy(runtime=runtime, config=config)
        execute.assert_not_called()
        claim.assert_not_called()
        telemetry.assert_not_called()
        scan.assert_not_called()
        store.has_marker.assert_not_called()
        store.has_prior_execution_report.assert_not_called()
        store.claim_marker.assert_not_called()
        store.record_marker.assert_not_called()
        store.record_outcome.assert_not_called()
        runtime.notify_issue.assert_not_called()

    def test_observed_cycle_consumes_strict_cloud_report_scan(self):
        from longbridge_platform.application.validation_cycle_observation import observe
        from quant_platform_kit.cloud.gcp_provider import GcpObjectStore

        plan = _build_plan(
            strategy_symbols=("SOXX",), risk_symbols=("SOXX",), targets={"SOXX": 500.0},
            market_values={"SOXX": 0.0}, sellable_quantities={"SOXX": 0}, quantities={"SOXX": 0},
            current_min_trade=10.0, trade_threshold_value=10.0, investable_cash=600.0,
            market_status="Risk on", deploy_ratio_text="100.0%", income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%", signal_message="test", available_cash=600.0,
            total_strategy_equity=600.0, portfolio_rows=(("SOXX",),),
            signal_date="2026-06-01", effective_date="2026-06-02",
        )
        class FakeGcp(GcpObjectStore):
            def __init__(self):
                self.contents = json.dumps({"platform": "longbridge", "strategy_profile": "soxl_soxx_trend_income",
                    "account_scope": "PAPER", "dry_run": True, "status": "ok", "summary": {
                        "signal_date": "2026-06-01", "effective_date": "2026-06-02", "action_done": False}})
                self.listed = []
                self.empty = False
                self._client = types.SimpleNamespace(bucket=lambda _bucket: self)
            def list_blobs(self, *, prefix, max_results):
                self.listed.append("gs://bucket/" + prefix)
                if self.empty:
                    return []
                return [types.SimpleNamespace(name=prefix + "2026-07/late.json")]
            def read_text(self, _uri):
                return self.contents

        local = TemporaryDirectory()
        self.addCleanup(local.cleanup)
        month = Path(local.name) / "longbridge/soxl_soxx_trend_income/PAPER/2025-01"
        month.mkdir(parents=True)
        (month / "prior.json").write_text(json.dumps({"platform": "longbridge", "strategy_profile": "soxl_soxx_trend_income",
            "account_scope": "PAPER", "dry_run": True, "status": "ok", "summary": {
                "signal_date": "2025-01-01", "effective_date": "2025-01-02", "action_done": False,
                "order_events_count": 0, "orders_previewed_count": 0, "orders_skipped_count": 0}}))
        cloud = FakeGcp()
        store = Mock(cloud_prefix_uri="gs://bucket/reports")
        store.has_marker.return_value = False
        store._object_store.return_value = cloud
        runtime = LongBridgeRebalanceRuntime(
            bootstrap=lambda: ("quote", "trade", {}), resolve_rebalance_plan=lambda **kwargs: plan,
            market_data_port_factory=lambda _: CallableMarketDataPort(quote_loader=lambda _: None),
            estimate_max_purchase_quantity=lambda *args, **kwargs: 0,
            notifications=CallableNotificationPort(lambda _: None), notify_issue=Mock(),
            portfolio_port_factory=lambda *_: CallablePortfolioPort(lambda: _build_snapshot(plan)),
            execution_port_factory=lambda _: CallableExecutionPort(lambda _: None),
        )
        config = LongBridgeRebalanceConfig(
            physical_account_id="lb-test-001", limit_sell_discount=0.995, limit_buy_premium=1.005,
            separator="-", translator=build_translator("en"), with_prefix=lambda message: message,
            strategy_profile="soxl_soxx_trend_income", dry_run_only=True, execution_dedup_enabled=True,
            execution_state_store=store, execution_state_account_scope="PAPER",
        )
        execute = Mock(side_effect=AssertionError("execution must not run"))
        with patch.object(rebalance_service, "execute_rebalance_cycle", execute), observe(None, None) as observation:
            observation.report_base_dir = local.name
            rebalance_service.run_strategy(runtime=runtime, config=config)
        execute.assert_not_called()
        store.has_prior_execution_report.assert_not_called()
        self.assertEqual(cloud.listed, ["gs://bucket/reports/longbridge/soxl_soxx_trend_income/PAPER/"])
        cloud.contents = "{"
        with patch.object(rebalance_service, "execute_rebalance_cycle", execute), observe(None, None) as observation:
            observation.report_base_dir = local.name
            with self.assertRaisesRegex(RuntimeError, "^validation_journal_read_failed$"):
                rebalance_service.run_strategy(runtime=runtime, config=config)
        execute.assert_not_called()
        store.record_marker.assert_not_called()
        store.record_outcome.assert_not_called()
        runtime.notify_issue.assert_not_called()
        cloud.empty = True
        with patch.object(rebalance_service, "execute_rebalance_cycle", execute), observe(None, None) as observation:
            observation.report_base_dir = local.name
            with self.assertRaisesRegex(RuntimeError, "^validation_journal_empty$"):
                rebalance_service.run_strategy(runtime=runtime, config=config)
        execute.assert_not_called()
        store.record_marker.assert_not_called()
        store.record_outcome.assert_not_called()

        from quant_platform_kit.common.runtime_reports import persist_runtime_report
        locally_archived = {"platform": "longbridge", "strategy_profile": "soxl_soxx_trend_income",
            "account_scope": "PAPER", "dry_run": True, "status": "ok", "run_id": "cloud-failed",
            "started_at": "2026-07-01T00:00:00+00:00", "summary": {
                "signal_date": "2026-06-01", "effective_date": "2026-06-02", "action_done": False}}
        with patch("quant_platform_kit.common.runtime_reports.upload_runtime_report_to_cloud",
                   side_effect=OSError("synthetic cloud write failure")):
            with self.assertRaises(OSError):
                persist_runtime_report(locally_archived, base_dir=local.name, cloud_prefix_uri="gs://bucket/reports")
        self.assertTrue((Path(local.name) / "longbridge/soxl_soxx_trend_income/PAPER/2026-07/cloud-failed.json").is_file())
        prior_lists = len(cloud.listed)
        with patch.object(rebalance_service, "execute_rebalance_cycle", execute), observe(None, None) as observation:
            observation.report_base_dir = local.name
            rebalance_service.run_strategy(runtime=runtime, config=config)
        self.assertEqual(len(cloud.listed), prior_lists)
        execute.assert_not_called()
        store.record_marker.assert_not_called()
        store.record_outcome.assert_not_called()

    def test_run_strategy_skips_when_prior_report_matches_execution_signal(self):
        sent_messages = []
        report_checks = []
        plan = _build_plan(
            strategy_symbols=("SOXX",),
            risk_symbols=("SOXX",),
            targets={"SOXX": 500.0},
            market_values={"SOXX": 0.0},
            sellable_quantities={"SOXX": 0},
            quantities={"SOXX": 0},
            current_min_trade=10.0,
            trade_threshold_value=10.0,
            investable_cash=600.0,
            market_status="Risk on",
            deploy_ratio_text="100.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="duplicate signal",
            available_cash=600.0,
            total_strategy_equity=600.0,
            portfolio_rows=(("SOXX",),),
            signal_date="2026-06-01",
            effective_date="2026-06-02",
        )

        class FakeStore:
            def has_marker(self, _marker_key):
                return False

            def has_prior_execution_report(self, **kwargs):
                report_checks.append(kwargs)
                return True

            def record_marker(self, *_args, **_kwargs):
                raise AssertionError("historical report duplicate must not record a new marker")

        rebalance_service.run_strategy(
            runtime=LongBridgeRebalanceRuntime(
                bootstrap=lambda: ("quote-context", "trade-context", {"trend": "ok"}),
                resolve_rebalance_plan=lambda *, indicators, snapshot=None, account_state=None: plan,
                market_data_port_factory=lambda _quote_context: CallableMarketDataPort(
                    quote_loader=lambda _symbol: (_ for _ in ()).throw(AssertionError("quote should not load"))
                ),
                estimate_max_purchase_quantity=lambda *args, **kwargs: (_ for _ in ()).throw(
                    AssertionError("buy estimate should not run")
                ),
                notifications=CallableNotificationPort(sent_messages.append),
                notify_issue=lambda title, detail: sent_messages.append(f"{title}\n{detail}"),
                portfolio_port_factory=lambda _quote_context, _trade_context: CallablePortfolioPort(
                    lambda: _build_snapshot(plan)
                ),
                execution_port_factory=lambda _trade_context: CallableExecutionPort(
                    lambda _order_intent: (_ for _ in ()).throw(AssertionError("order should not submit"))
                ),
            ),
            config=LongBridgeRebalanceConfig(
            physical_account_id="lb-test-001",
                limit_sell_discount=0.995,
                limit_buy_premium=1.005,
                separator="━━━━━━━━━━━━━━━━━━",
                translator=build_translator("zh"),
                with_prefix=lambda message: f"[PAPER/fake-project] {message}",
                strategy_profile="soxl_soxx_trend_income",
                strategy_display_name="SOXL/SOXX 半导体趋势收益",
                dry_run_only=True,
                execution_dedup_enabled=True,
                execution_state_store=FakeStore(),
                execution_state_account_scope="PAPER",
            ),
        )

        self.assertEqual(len(report_checks), 1)
        self.assertEqual(report_checks[0]["signal_date"], "2026-06-01")
        self.assertEqual(report_checks[0]["effective_date"], "2026-06-02")
        self.assertEqual(sent_messages, [])

    def test_run_strategy_records_execution_marker_after_dry_run_order_preview(self):
        sent_messages = []
        recorded_markers = []
        queued_commands = []
        plan = _build_plan(
            strategy_symbols=("BOXX",),
            safe_haven_symbols=("BOXX",),
            targets={"BOXX": 1150.0},
            market_values={"BOXX": 0.0},
            sellable_quantities={"BOXX": 0},
            quantities={"BOXX": 0},
            current_min_trade=10.0,
            trade_threshold_value=10.0,
            investable_cash=1200.0,
            market_status="Cash sweep",
            deploy_ratio_text="0.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="cash sweep",
            available_cash=1200.0,
            total_strategy_equity=1200.0,
            portfolio_rows=(("BOXX",),),
            signal_date="2026-06-01",
            effective_date="2026-06-02",
        )

        class FakeStore:
            def has_marker(self, _marker_key):
                return False

            def record_marker(self, marker_key, *, metadata=None):
                recorded_markers.append((marker_key, dict(metadata or {})))

        class CommandStore:
            cloud_prefix_uri = "gs://paper/commands"
            local_dir = None

            def enqueue(self, command):
                queued_commands.append(command)
                return True

        result = rebalance_service.run_strategy(
            runtime=LongBridgeRebalanceRuntime(
                bootstrap=lambda: ("quote-context", "trade-context", {"trend": "ok"}),
                resolve_rebalance_plan=lambda *, indicators, snapshot=None, account_state=None: plan,
                market_data_port_factory=lambda _quote_context: CallableMarketDataPort(
                    quote_loader=lambda symbol: QuoteSnapshot(
                        symbol=symbol,
                        as_of="2026-06-01",
                        last_price=100.0,
                    )
                ),
                estimate_max_purchase_quantity=lambda *args, **kwargs: 10,
                notifications=CallableNotificationPort(sent_messages.append),
                notify_issue=lambda title, detail: sent_messages.append(f"{title}\n{detail}"),
                portfolio_port_factory=lambda _quote_context, _trade_context: CallablePortfolioPort(
                    lambda: _build_snapshot(plan)
                ),
                execution_port_factory=lambda _trade_context: CallableExecutionPort(
                    lambda _order_intent: (_ for _ in ()).throw(AssertionError("dry-run should not submit"))
                ),
            ),
            config=LongBridgeRebalanceConfig(
            physical_account_id="lb-test-001",
                limit_sell_discount=0.995,
                limit_buy_premium=1.0,
                separator="━━━━━━━━━━━━━━━━━━",
                translator=build_translator("zh"),
                with_prefix=lambda message: f"[PAPER/fake-project] {message}",
                strategy_profile="soxl_soxx_trend_income",
                strategy_display_name="SOXL/SOXX 半导体趋势收益",
                dry_run_only=True,
                execution_dedup_enabled=True,
                execution_state_store=FakeStore(),
                execution_state_account_scope="PAPER",
                durable_execution_command_paper_enabled=True,
                execution_command_store=CommandStore(),
            ),
        )

        self.assertEqual(sent_messages, [])
        self.assertEqual(len(recorded_markers), 1)
        self.assertIn("2026-06-01", recorded_markers[0][0])
        self.assertTrue(recorded_markers[0][1]["dry_run_only"])
        self.assertEqual(len(queued_commands), 1)
        self.assertEqual(queued_commands[0].effective_date, "2026-06-02")
        self.assertTrue(result.dry_run_orders)
        self.assertEqual(result.execution["durable_execution_command"]["status"], "QUEUED")
        self.assertFalse(result.execution["durable_execution_command"]["consumer_authorized"])

    def test_append_status_lines_localizes_snapshot_guard_text_for_zh(self):
        lines = []
        rebalance_service._append_status_lines(
            lines,
            execution={
                "status_display": "fail_closed | reason=feature_snapshot_path_missing",
                "signal_display": "feature snapshot guard blocked execution",
            },
            translator=build_translator("zh"),
            signal_key="heartbeat_signal",
        )

        self.assertIn("📊 市场状态: 关闭执行", lines)
        self.assertIn("  - 原因=缺少特征快照路径", lines)
        self.assertIn("🎯 信号: 特征快照校验阻止执行", lines)

    def test_append_status_lines_localizes_qqq_tech_diagnostics_for_zh(self):
        lines = []
        rebalance_service._append_status_lines(
            lines,
            execution={
                "status_display": "regime=soft_defense | breadth=41.2% | target_stock=60.0% | realized_stock=60.0%",
                "signal_display": (
                    "regime=soft_defense breadth=41.2% benchmark_trend=down "
                    "target_stock=60.0% realized_stock=60.0% selected=8 top=CIEN(0.92)"
                ),
            },
            translator=build_translator("zh"),
            signal_key="signal",
        )

        self.assertIn(
            "📊 市场状态: 市场阶段=软防御",
            lines,
        )
        self.assertIn("  - 市场宽度=41.2%", lines)
        self.assertIn("  - 目标股票仓位=60.0%", lines)
        self.assertIn("  - 实际股票仓位=60.0%", lines)
        self.assertIn(
            "🎯 触发信号: 市场阶段=软防御 市场宽度=41.2% 基准趋势=向下 "
            "目标股票仓位=60.0% 实际股票仓位=60.0% 入选标的数=8 前排标的=CIEN(0.92)",
            lines,
        )

    def test_append_status_lines_localizes_runtime_diagnostic_tail_for_zh(self):
        lines = []
        rebalance_service._append_status_lines(
            lines,
            execution={
                "status_display": (
                    "no-op | reason=outside_monthly_execution_window "
                    "snapshot=2026-04-10 allowed=2026-04-13"
                ),
                "signal_display": (
                    "monthly snapshot cadence | waiting inside execution window | "
                    "small_account_warning=true portfolio_equity=$0 "
                    "min_recommended_equity=$1,000 "
                    "reason=integer_shares_min_position_value_may_prevent_backtest_replication"
                ),
            },
            translator=build_translator("zh"),
            signal_key="heartbeat_signal",
        )

        self.assertIn(
            "📊 市场状态: 不执行",
            lines,
        )
        self.assertIn("  - 原因=当前不在月度执行窗口", lines)
        self.assertIn("  - 快照日期=2026-04-10", lines)
        self.assertIn("  - 允许日期=2026-04-13", lines)
        self.assertIn("🎯 信号: 月度快照节奏", lines)
        self.assertIn("  - 等待进入执行窗口", lines)
        self.assertIn("  - 小账户提示=是", lines)
        self.assertIn("  - 净值=$0", lines)
        self.assertIn("  - 建议最低净值=$1,000", lines)
        self.assertIn("  - 原因=整数股和最小仓位限制可能导致实盘无法完全复现回测", lines)

    def _run_strategy(
        self,
        plan,
        *,
        prices,
        refreshed_plan=None,
        portfolio_snapshots=None,
        estimate_max_purchase_quantity_value=0,
        dry_run_only=False,
        strategy_display_name="SOXL/SOXX 半导体趋势收益",
        post_sell_refresh_attempts=1,
    ):
        sent_messages = []
        observed_snapshots = []
        observed_orders = []
        observed_sleeps = []

        # These cases exercise the legacy message renderer and trading result.
        # Delivery policy is covered independently by the per-run candidate tests.
        self.enterContext(patch("longbridge_platform.notifications.unified.prepare_cycle", side_effect=lambda _result, *, config, publisher, notify_issue: (False, publisher)))

        if isinstance(refreshed_plan, (list, tuple)):
            plan_side_effect = [plan, *refreshed_plan]
        else:
            plan_side_effect = [plan, refreshed_plan or plan]
        observed_plan_inputs = []

        snapshot_values = list(
            portfolio_snapshots
            or [
                _build_snapshot(plan, phase="before_cycle"),
                _build_snapshot(refreshed_plan or plan, phase="after_cycle"),
            ]
        )

        def fake_load_snapshot():
            if not snapshot_values:
                raise AssertionError("unexpected extra portfolio snapshot refresh")
            value = snapshot_values.pop(0)
            observed_snapshots.append(value)
            return value

        def fake_resolve_rebalance_plan(*, indicators, snapshot):
            observed_plan_inputs.append((indicators, snapshot))
            if not plan_side_effect:
                raise AssertionError("unexpected extra resolve_rebalance_plan call")
            return plan_side_effect.pop(0)

        self._last_cycle_result = rebalance_service.run_strategy(
            runtime=LongBridgeRebalanceRuntime(
                bootstrap=lambda: ("quote-context", "trade-context", {"soxl": {"price": 1, "ma_trend": 2}}),
                resolve_rebalance_plan=fake_resolve_rebalance_plan,
                market_data_port_factory=lambda _quote_context: CallableMarketDataPort(
                    quote_loader=lambda symbol: QuoteSnapshot(
                        symbol=symbol,
                        as_of="2026-04-21",
                        last_price=float(prices[symbol]),
                    )
                ),
                estimate_max_purchase_quantity=lambda *args, **kwargs: estimate_max_purchase_quantity_value,
                notifications=CallableNotificationPort(sent_messages.append),
                notify_issue=lambda title, detail: sent_messages.append(f"{title}\n{detail}"),
                portfolio_port_factory=lambda _quote_context, _trade_context: CallablePortfolioPort(fake_load_snapshot),
                execution_port_factory=lambda _trade_context: CallableExecutionPort(
                    lambda order_intent: (
                        observed_orders.append(order_intent),
                        ExecutionReport(
                            symbol=order_intent.symbol,
                            side=order_intent.side,
                            quantity=order_intent.quantity,
                            status="submitted",
                            broker_order_id="test-order",
                        ),
                    )[-1]
                ),
            ),
            config=LongBridgeRebalanceConfig(
            physical_account_id="lb-test-001",
                limit_sell_discount=0.995,
                execution_dedup_enabled=True,
                execution_state_store=ExecutionMarkerStore(local_dir=self.enterContext(TemporaryDirectory())),
                limit_buy_premium=1.005,
                separator="━━━━━━━━━━━━━━━━━━",
                translator=build_translator("zh"),
                with_prefix=lambda message: f"[HK/fake-project] {message}",
                strategy_display_name=strategy_display_name,
                dry_run_only=dry_run_only,
                post_sell_refresh_attempts=post_sell_refresh_attempts,
                post_sell_refresh_interval_sec=0.0,
                sleeper=observed_sleeps.append,
            ),
        )

        return sent_messages, observed_snapshots, observed_plan_inputs

    def test_sell_then_buy_skip_is_sent_in_single_summary_message(self):
        plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX"),
            risk_symbols=("SOXL", "SOXX"),
            targets={"SOXL": 0.0, "SOXX": 34718.05},
            market_values={"SOXL": 31928.30, "SOXX": 0.0},
            sellable_quantities={"SOXL": 695, "SOXX": 0},
            quantities={"SOXL": 695, "SOXX": 0},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=101.95,
            market_status="🛡️ DE-LEVER (SOXX)",
            deploy_ratio_text="57.9%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="38.3%",
            signal_message="SOXX 跌破门槛线，防守持有 SOXX 57.9%",
            available_cash=101.95,
            total_strategy_equity=60000.0,
            portfolio_rows=(("SOXL", "SOXX"),),
        )
        sent_messages, _, _ = self._run_strategy(
            plan,
            prices={"SOXL.US": 45.94, "SOXX.US": 322.74},
        )

        self.assertEqual(len(sent_messages), 1)
        self.assertIn("⏳ 【订单待券商最终确认】", sent_messages[0])
        self.assertIn("🧭 策略: SOXL/SOXX 半导体趋势收益", sent_messages[0])
        self.assertNotIn("⏱ 执行时点:", sent_messages[0])
        self.assertIn("限价卖出", sent_messages[0])
        self.assertNotIn("买入说明", sent_messages[0])
        self.assertNotIn("SOXX.US", sent_messages[0])

    def test_buy_skip_without_orders_is_sent_in_single_heartbeat_message(self):
        plan = _build_plan(
            strategy_symbols=("SOXX",),
            risk_symbols=("SOXX",),
            targets={"SOXX": 34718.05},
            market_values={"SOXX": 0.0},
            sellable_quantities={"SOXX": 0},
            quantities={"SOXX": 0},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=101.95,
            market_status="🛡️ DE-LEVER (SOXX)",
            deploy_ratio_text="57.9%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="38.3%",
            signal_message="SOXX 跌破门槛线，防守持有 SOXX 57.9%",
            available_cash=101.95,
            total_strategy_equity=60000.0,
            portfolio_rows=(("SOXX",),),
        )
        sent_messages, _, _ = self._run_strategy(
            plan,
            prices={"SOXX.US": 322.74},
        )

        self.assertEqual(len(sent_messages), 1)
        self.assertIn("💓 【策略运行心跳】", sent_messages[0])
        self.assertNotIn("⏱ 执行时点:", sent_messages[0])
        self.assertIn("本轮没有可执行订单", sent_messages[0])
        self.assertNotIn("说明", sent_messages[0])
        self.assertNotIn("可投资现金", sent_messages[0])
        self.assertNotIn("SOXX.US", sent_messages[0])

    def test_strategy_target_keeps_cash_when_only_risk_target_is_unbuyable(self):
        plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX", "BOXX"),
            risk_symbols=("SOXL", "SOXX"),
            safe_haven_symbols=("BOXX",),
            targets={"SOXL": 0.0, "SOXX": 163.14, "BOXX": 1224.46},
            market_values={"SOXL": 0.0, "SOXX": 0.0, "BOXX": 699.54},
            sellable_quantities={"SOXL": 0, "SOXX": 0, "BOXX": 6},
            quantities={"SOXL": 0, "SOXX": 0, "BOXX": 6},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=1191.03,
            market_status="🧯 风控降档（SOXX）",
            deploy_ratio_text="15.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXX 目标仓位 15.0%",
            available_cash=1223.66,
            total_strategy_equity=1387.60,
            portfolio_rows=(("SOXL", "SOXX"), ("BOXX",)),
        )

        sent_messages, _, _ = self._run_strategy(
            plan,
            prices={"SOXX.US": 504.60, "SOXL.US": 162.93, "BOXX.US": 116.59},
        )

        self.assertEqual(len(sent_messages), 1)
        self.assertIn("⏳ 【订单待券商最终确认】", sent_messages[0])
        self.assertNotIn("SOXX.US 目标金额 $163.14 低于 1 股价格 $504.60", sent_messages[0])
        self.assertNotIn("本轮保留现金", sent_messages[0])
        self.assertNotIn("现金替代：BOXX.US", sent_messages[0])
        self.assertNotIn("可投资现金 $1191.03 不足买入 1 股", sent_messages[0])
        self.assertIn("市价卖出] BOXX: 6股", sent_messages[0])
        self.assertNotIn("市价买入] SOXX", sent_messages[0])
        self.assertNotIn("市价买入] BOXX", sent_messages[0])
        self.assertNotIn("BOXX.US 目标差额 $524.92", sent_messages[0])
        self.assertNotIn("限价买入] SOXX", sent_messages[0])

    def test_small_account_cash_substitution_note_is_not_duplicated_after_sell_refresh(self):
        plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX", "BOXX"),
            risk_symbols=("SOXL", "SOXX"),
            safe_haven_symbols=("BOXX",),
            targets={"SOXL": 0.0, "SOXX": 220.19, "BOXX": 1200.0},
            market_values={"SOXL": 1046.20, "SOXX": 0.0, "BOXX": 0.0},
            sellable_quantities={"SOXL": 4, "SOXX": 0, "BOXX": 0},
            quantities={"SOXL": 4, "SOXX": 0, "BOXX": 0},
            current_min_trade=10.0,
            trade_threshold_value=10.0,
            investable_cash=1420.53,
            market_status="🧯 风控降档（SOXX）",
            deploy_ratio_text="15.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXX 目标仓位 15.0%",
            available_cash=1464.46,
            total_strategy_equity=1464.46,
            portfolio_rows=(("SOXL", "SOXX"), ("BOXX",)),
        )
        refreshed_plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX", "BOXX"),
            risk_symbols=("SOXL", "SOXX"),
            safe_haven_symbols=("BOXX",),
            targets={"SOXL": 0.0, "SOXX": 219.67, "BOXX": 1200.0},
            market_values={"SOXL": 0.0, "SOXX": 0.0, "BOXX": 0.0},
            sellable_quantities={"SOXL": 0, "SOXX": 0, "BOXX": 0},
            quantities={"SOXL": 0, "SOXX": 0, "BOXX": 0},
            current_min_trade=10.0,
            trade_threshold_value=10.0,
            investable_cash=1420.01,
            market_status="🧯 风控降档（SOXX）",
            deploy_ratio_text="15.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXX 目标仓位 15.0%",
            available_cash=1463.94,
            total_strategy_equity=1463.94,
            portfolio_rows=(("SOXL", "SOXX"), ("BOXX",)),
        )

        sent_messages, _, _ = self._run_strategy(
            plan,
            refreshed_plan=refreshed_plan,
            prices={"SOXL.US": 261.55, "SOXX.US": 601.80, "BOXX.US": 116.59},
            estimate_max_purchase_quantity_value=10,
        )

        self.assertEqual(len(sent_messages), 1)
        self.assertIn("⏳ 【订单待券商最终确认】", sent_messages[0])
        self.assertIn("限价卖出] SOXL: 4股", sent_messages[0])
        self.assertNotIn("[买入说明] SOXX.US", sent_messages[0])
        self.assertNotIn("本轮保留现金", sent_messages[0])
        self.assertNotIn("SOXX.US 目标金额 $220.19 低于 1 股价格 $601.80", sent_messages[0])
        self.assertNotIn("SOXX.US 目标金额 $219.67 低于 1 股价格 $601.80", sent_messages[0])

    def test_tqqq_delevered_qqq_target_below_one_share_reports_cash_reason(self):
        plan = _build_plan(
            strategy_profile="tqqq_growth_income",
            strategy_symbols=("TQQQ", "QQQ", "BOXX", "SCHD", "DGRO", "SGOV", "SPYI", "QQQI"),
            risk_symbols=("TQQQ", "QQQ"),
            income_symbols=("SCHD", "DGRO", "SGOV", "SPYI", "QQQI"),
            safe_haven_symbols=("BOXX",),
            targets={
                "TQQQ": 0.0,
                "QQQ": 507.87,
                "BOXX": 45.14,
                "SCHD": 0.0,
                "DGRO": 0.0,
                "SGOV": 0.0,
                "SPYI": 0.0,
                "QQQI": 0.0,
            },
            market_values={symbol: 0.0 for symbol in ("TQQQ", "QQQ", "BOXX", "SCHD", "DGRO", "SGOV", "SPYI", "QQQI")},
            sellable_quantities={symbol: 0 for symbol in ("TQQQ", "QQQ", "BOXX", "SCHD", "DGRO", "SGOV", "SPYI", "QQQI")},
            quantities={symbol: 0 for symbol in ("TQQQ", "QQQ", "BOXX", "SCHD", "DGRO", "SGOV", "SPYI", "QQQI")},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=553.01,
            market_status="",
            deploy_ratio_text="",
            income_ratio_text="",
            income_locked_ratio_text="",
            signal_message="🚀 入场信号",
            available_cash=564.30,
            total_strategy_equity=564.30,
            portfolio_rows=(("TQQQ", "QQQ", "BOXX"), ("SCHD", "DGRO", "SGOV", "SPYI", "QQQI")),
            benchmark_symbol="QQQ",
            benchmark_price=715.86,
            long_trend_value=621.61,
            exit_line=621.61,
        )

        sent_messages, _, _ = self._run_strategy(
            plan,
            prices={
                "TQQQ.US": 80.0,
                "QQQ.US": 715.86,
                "BOXX.US": 116.95,
                "SCHD.US": 80.0,
                "DGRO.US": 65.0,
                "SGOV.US": 100.0,
                "SPYI.US": 52.0,
                "QQQI.US": 52.0,
            },
            estimate_max_purchase_quantity_value=10,
            strategy_display_name="TQQQ 增长收益",
        )

        self.assertEqual(len(sent_messages), 1)
        self.assertIn("💓 【策略运行心跳】", sent_messages[0])
        self.assertIn("⚠️ 本轮没有可执行订单", sent_messages[0])
        self.assertNotIn("QQQ.US 目标金额 $507.87 低于 1 股价格 $715.86", sent_messages[0])
        self.assertNotIn("现金替代：现金", sent_messages[0])
        self.assertNotIn("✅ 无交易，无需调仓", sent_messages[0])

    def test_tqqq_delevered_qqqm_target_is_executable_for_small_account(self):
        plan = _build_plan(
            strategy_profile="tqqq_growth_income",
            strategy_symbols=("TQQQ", "QQQM", "BOXX", "SCHD", "DGRO", "SGOV", "SPYI", "QQQI"),
            risk_symbols=("TQQQ", "QQQM"),
            income_symbols=("SCHD", "DGRO", "SGOV", "SPYI", "QQQI"),
            safe_haven_symbols=("BOXX",),
            targets={
                "TQQQ": 0.0,
                "QQQM": 507.87,
                "BOXX": 45.14,
                "SCHD": 0.0,
                "DGRO": 0.0,
                "SGOV": 0.0,
                "SPYI": 0.0,
                "QQQI": 0.0,
            },
            market_values={symbol: 0.0 for symbol in ("TQQQ", "QQQM", "BOXX", "SCHD", "DGRO", "SGOV", "SPYI", "QQQI")},
            sellable_quantities={symbol: 0 for symbol in ("TQQQ", "QQQM", "BOXX", "SCHD", "DGRO", "SGOV", "SPYI", "QQQI")},
            quantities={symbol: 0 for symbol in ("TQQQ", "QQQM", "BOXX", "SCHD", "DGRO", "SGOV", "SPYI", "QQQI")},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=553.01,
            market_status="",
            deploy_ratio_text="",
            income_ratio_text="",
            income_locked_ratio_text="",
            signal_message="🚀 入场信号",
            available_cash=564.30,
            total_strategy_equity=564.30,
            portfolio_rows=(("TQQQ", "QQQM", "BOXX"), ("SCHD", "DGRO", "SGOV", "SPYI", "QQQI")),
            benchmark_symbol="QQQ",
            benchmark_price=715.86,
            long_trend_value=621.61,
            exit_line=621.61,
        )

        sent_messages, _, _ = self._run_strategy(
            plan,
            prices={
                "TQQQ.US": 80.0,
                "QQQM.US": 320.0,
                "BOXX.US": 116.95,
                "SCHD.US": 80.0,
                "DGRO.US": 65.0,
                "SGOV.US": 100.0,
                "SPYI.US": 52.0,
                "QQQI.US": 52.0,
            },
            estimate_max_purchase_quantity_value=10,
            strategy_display_name="TQQQ 增长收益",
        )

        self.assertEqual(len(sent_messages), 1)
        self.assertIn("⏳ 【订单待券商最终确认】", sent_messages[0])
        self.assertIn("限价买入] QQQM: 1股", sent_messages[0])
        self.assertNotIn("QQQM.US 目标金额 $507.87 低于 1 股价格", sent_messages[0])

    def test_existing_tqqq_retention_below_one_share_keeps_min_whole_share(self):
        plan = _build_plan(
            strategy_profile="tqqq_growth_income",
            strategy_symbols=("TQQQ", "QQQM", "BOXX", "SCHD", "DGRO", "SGOV", "SPYI", "QQQI"),
            risk_symbols=("TQQQ", "QQQM"),
            income_symbols=("SCHD", "DGRO", "SGOV", "SPYI", "QQQI"),
            safe_haven_symbols=("BOXX",),
            targets={
                "TQQQ": 60.94,
                "QQQM": 320.00,
                "BOXX": 0.0,
                "SCHD": 0.0,
                "DGRO": 0.0,
                "SGOV": 0.0,
                "SPYI": 0.0,
                "QQQI": 0.0,
            },
            market_values={
                "TQQQ": 541.31,
                "QQQM": 0.0,
                "BOXX": 0.0,
                "SCHD": 0.0,
                "DGRO": 0.0,
                "SGOV": 0.0,
                "SPYI": 0.0,
                "QQQI": 0.0,
            },
            sellable_quantities={"TQQQ": 7, "QQQM": 0, "BOXX": 0, "SCHD": 0, "DGRO": 0, "SGOV": 0, "SPYI": 0, "QQQI": 0},
            quantities={"TQQQ": 7, "QQQM": 0, "BOXX": 0, "SCHD": 0, "DGRO": 0, "SGOV": 0, "SPYI": 0, "QQQI": 0},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=528.91,
            market_status="",
            deploy_ratio_text="",
            income_ratio_text="",
            income_locked_ratio_text="",
            signal_message="🚀 入场信号",
            available_cash=539.70,
            total_strategy_equity=539.70,
            portfolio_rows=(("TQQQ", "QQQM", "BOXX"), ("SCHD", "DGRO", "SGOV", "SPYI", "QQQI")),
            benchmark_symbol="QQQ",
            benchmark_price=722.05,
            long_trend_value=626.87,
            exit_line=626.87,
        )

        sent_messages, _, _ = self._run_strategy(
            plan,
            prices={
                "TQQQ.US": 77.33,
                "QQQM.US": 297.19,
                "BOXX.US": 116.95,
                "SCHD.US": 80.0,
                "DGRO.US": 65.0,
                "SGOV.US": 100.0,
                "SPYI.US": 52.0,
                "QQQI.US": 52.0,
            },
            estimate_max_purchase_quantity_value=10,
            strategy_display_name="TQQQ 增长收益",
        )

        self.assertEqual(len(sent_messages), 1)
        self.assertIn("⏳ 【订单待券商最终确认】", sent_messages[0])
        self.assertIn("限价卖出] TQQQ: 6股 @ $76.94", sent_messages[0])
        self.assertNotIn("限价卖出] TQQQ: 7股", sent_messages[0])
        self.assertIn("限价买入] QQQM: 1股 @ $298.68", sent_messages[0])
        self.assertNotIn("TQQQ.US 目标金额 $60.94 低于 1 股价格", sent_messages[0])

    def test_target_gap_below_one_share_does_not_report_cash_shortage(self):
        plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX", "BOXX", "QQQI", "SPYI"),
            risk_symbols=("SOXL", "SOXX"),
            income_symbols=("QQQI", "SPYI"),
            safe_haven_symbols=("BOXX",),
            targets={"SOXL": 636.28, "SOXX": 218.01, "BOXX": 1005.08, "QQQI": 0.0, "SPYI": 0.0},
            market_values={"SOXL": 636.28, "SOXX": 218.01, "BOXX": 0.0, "QQQI": 0.0, "SPYI": 0.0},
            sellable_quantities={"SOXL": 4, "SOXX": 0.4326, "BOXX": 0, "QQQI": 0, "SPYI": 0},
            quantities={"SOXL": 4, "SOXX": 0.4326, "BOXX": 0, "QQQI": 0, "SPYI": 0},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=1064.98,
            market_status="🚀 风险开启（SOXX+SOXL）",
            deploy_ratio_text="90.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXX 站上 140 日门槛线，持有 SOXL 70.0% + SOXX 20.0%",
            available_cash=1096.50,
            total_strategy_equity=1950.79,
            portfolio_rows=(("SOXL", "SOXX"), ("BOXX", "QQQI", "SPYI")),
        )

        sent_messages, _, _ = self._run_strategy(
            plan,
            prices={"BOXX.US": 1167.40},
            dry_run_only=True,
        )

        self.assertEqual(sent_messages, [])

    def test_strategy_target_buy_floors_to_cash_backed_whole_shares(self):
        plan = _build_plan(
            strategy_symbols=("SOXL",),
            risk_symbols=("SOXL",),
            targets={"SOXL": 900.00},
            market_values={"SOXL": 152.91},
            sellable_quantities={"SOXL": 1},
            quantities={"SOXL": 1},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=726.38,
            market_status="🧯 风控降档（SOXX+SOXL）",
            deploy_ratio_text="65.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXX 仍在 140 日门槛线上方，但触发风控降档，目标仓位 SOXL 65.0%",
            available_cash=758.56,
            total_strategy_equity=1072.67,
            portfolio_rows=(("SOXL",),),
        )

        sent_messages, _, _ = self._run_strategy(
            plan,
            prices={"SOXL.US": 152.93},
            estimate_max_purchase_quantity_value=10,
        )

        self.assertEqual(len(sent_messages), 1)
        self.assertIn("限价买入] SOXL: 4股", sent_messages[0])
        self.assertNotIn("限价买入] SOXL: 3.", sent_messages[0])

    def test_limit_buy_floors_to_whole_shares(self):
        plan = _build_plan(
            strategy_symbols=("SOXL",),
            risk_symbols=("SOXL",),
            targets={"SOXL": 900.00},
            market_values={"SOXL": 152.91},
            sellable_quantities={"SOXL": 1},
            quantities={"SOXL": 1},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=726.38,
            market_status="🧯 风控降档（SOXX+SOXL）",
            deploy_ratio_text="65.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXX 仍在 140 日门槛线上方，但触发风控降档，目标仓位 SOXL 65.0%",
            available_cash=758.56,
            total_strategy_equity=1072.67,
            portfolio_rows=(("SOXL",),),
        )

        sent_messages = []
        observed_orders = []
        observed_estimates = []

        def estimate_max_purchase_quantity(*args, **kwargs):
            observed_estimates.append(
                (
                    kwargs.get("order_kind"),
                    kwargs.get("ref_price"),
                )
            )
            if kwargs.get("order_kind") == "limit":
                return 3.5
            if kwargs.get("order_kind") == "market":
                return 3.75
            return 0

        rebalance_service.run_strategy(
            runtime=LongBridgeRebalanceRuntime(
                bootstrap=lambda: ("quote-context", "trade-context", {"soxl": {"price": 1, "ma_trend": 2}}),
                resolve_rebalance_plan=lambda *, indicators, snapshot=None, account_state=None: plan,
                market_data_port_factory=lambda _quote_context: CallableMarketDataPort(
                    quote_loader=lambda symbol: QuoteSnapshot(
                        symbol=symbol,
                        as_of="2026-04-21",
                        last_price=152.93,
                    )
                ),
                estimate_max_purchase_quantity=estimate_max_purchase_quantity,
                notifications=CallableNotificationPort(sent_messages.append),
                notify_issue=lambda title, detail: sent_messages.append(f"{title}\n{detail}"),
                portfolio_port_factory=lambda _quote_context, _trade_context: CallablePortfolioPort(
                    lambda: _build_snapshot(plan)
                ),
                execution_port_factory=lambda _trade_context: CallableExecutionPort(
                    lambda order_intent: (
                        observed_orders.append(order_intent),
                        ExecutionReport(
                            symbol=order_intent.symbol,
                            side=order_intent.side,
                            quantity=order_intent.quantity,
                            status="submitted",
                            broker_order_id="market-fallback-order",
                        ),
                    )[-1]
                ),
            ),
            config=LongBridgeRebalanceConfig(
            physical_account_id="lb-test-001",
                limit_sell_discount=0.995,
                execution_dedup_enabled=True,
                execution_state_store=ExecutionMarkerStore(local_dir=self.enterContext(TemporaryDirectory())),
                limit_buy_premium=1.005,
                separator="━━━━━━━━━━━━━━━━━━",
                translator=build_translator("zh"),
                with_prefix=lambda message: f"[HK/fake-project] {message}",
                strategy_display_name="SOXL/SOXX 半导体趋势收益",
            ),
        )

        self.assertEqual(len(observed_orders), 1)
        self.assertEqual(observed_orders[0].order_type, "limit")
        self.assertEqual(float(observed_orders[0].quantity), 3.0)
        self.assertGreaterEqual(
            observed_estimates.count(("limit", 153.69)),
            1,
        )
        self.assertEqual(len(sent_messages), 1)
        self.assertIn("限价买入", sent_messages[0])

    def test_limit_sell_floors_to_whole_shares(self):
        plan = _build_plan(
            strategy_symbols=("BOXX",),
            risk_symbols=("BOXX",),
            targets={"BOXX": 0.0},
            market_values={"BOXX": 150.0},
            sellable_quantities={"BOXX": 1.5},
            quantities={"BOXX": 1.5},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=0.0,
            market_status="🧯 风控降档（BOXX）",
            deploy_ratio_text="0.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="BOXX 目标仓位 0.0%",
            available_cash=0.0,
            total_strategy_equity=150.0,
            portfolio_rows=(("BOXX",),),
        )

        sent_messages, _, _ = self._run_strategy(
            plan,
            prices={"BOXX.US": 100.0},
        )

        self.assertEqual(len(sent_messages), 1)
        self.assertIn("限价卖出] BOXX: 1股", sent_messages[0])
        self.assertNotIn("限价卖出] BOXX: 1.5股", sent_messages[0])

    def test_cash_sweep_buy_uses_marketable_limit_and_floors_to_whole_shares(self):
        plan = _build_plan(
            strategy_symbols=("BOXX",),
            safe_haven_symbols=("BOXX",),
            targets={"BOXX": 1150.0},
            market_values={"BOXX": 0.0},
            sellable_quantities={"BOXX": 0},
            quantities={"BOXX": 0},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=1200.0,
            market_status="🚀 风险开启（BOXX）",
            deploy_ratio_text="100.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="BOXX 目标仓位 100.0%",
            available_cash=1200.0,
            total_strategy_equity=1150.0,
            portfolio_rows=(("BOXX",),),
        )

        sent_messages, _, _ = self._run_strategy(
            plan,
            prices={"BOXX.US": 100.0},
            estimate_max_purchase_quantity_value=10,
        )

        self.assertEqual(len(sent_messages), 1)
        self.assertIn("限价买入] BOXX: 10股", sent_messages[0])
        self.assertNotIn("限价买入] BOXX: 10.5股", sent_messages[0])

    def test_zero_target_sell_uses_sellable_quantity_not_price_derived_floor(self):
        plan = _build_plan(
            strategy_symbols=("SOXL",),
            risk_symbols=("SOXL",),
            targets={"SOXL": 0.0},
            market_values={"SOXL": 327.88},
            sellable_quantities={"SOXL": 2},
            quantities={"SOXL": 2},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=891.03,
            market_status="🧯 风控降档（SOXX）",
            deploy_ratio_text="0.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXL 目标仓位 0.0%",
            available_cash=923.66,
            total_strategy_equity=1087.60,
            portfolio_rows=(("SOXL",),),
        )

        sent_messages, _, _ = self._run_strategy(
            plan,
            prices={"SOXL.US": 165.85},
        )

        self.assertEqual(len(sent_messages), 1)
        self.assertIn("限价卖出] SOXL: 2股", sent_messages[0])

    def test_zero_investable_cash_reports_buying_power_without_trade_note(self):
        # Equity ~103k sits in the 50k–250k capital band (combined_scale=0.85).
        # Keep pre-scale targets high enough that post-scale target still exceeds
        # market value so the scenario stays "want buy / zero investable cash".
        plan = _build_plan(
            strategy_symbols=("BOXX",),
            safe_haven_symbols=("BOXX",),
            targets={"BOXX": 32000.0},
            market_values={"BOXX": 24880.00},
            sellable_quantities={"BOXX": 214},
            quantities={"BOXX": 214},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=0.0,
            market_status="🚀 风险开启（SOXX+SOXL）",
            deploy_ratio_text="57.7%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="37.6%",
            signal_message="SOXX 站上 140 日门槛线，持有 SOXL 57.7% + SOXX 0.0%",
            available_cash=3065.61,
            total_strategy_equity=103350.09,
            portfolio_rows=(("BOXX",),),
        )

        sent_messages, _, _ = self._run_strategy(
            plan,
            prices={"BOXX.US": 116.27},
        )

        self.assertEqual(len(sent_messages), 1)
        self.assertNotIn("账户现金", sent_messages[0])
        self.assertNotIn("可用现金: $3065.61 | 可投资现金: $0.00", sent_messages[0])
        self.assertIn("BOXX: 币种未核实 24,880.00 / 214股", sent_messages[0])
        self.assertNotIn("BOXX: $24,880.00", sent_messages[0])
        self.assertIn("✅ 无交易，无需调仓", sent_messages[0])
        self.assertNotIn("本轮没有可执行订单", sent_messages[0])
        self.assertNotIn("说明", sent_messages[0])
        self.assertNotIn("买入跳过", sent_messages[0])

    def test_cash_limit_zero_mentions_possible_order_hold(self):
        plan = _build_plan(
            strategy_symbols=("SOXX",),
            risk_symbols=("SOXX",),
            targets={"SOXX": 34718.05},
            market_values={"SOXX": 0.0},
            sellable_quantities={"SOXX": 0},
            quantities={"SOXX": 0},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=40000.0,
            market_status="🛡️ DE-LEVER (SOXX)",
            deploy_ratio_text="57.9%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="38.3%",
            signal_message="SOXX 跌破门槛线，防守持有 SOXX 57.9%",
            available_cash=40000.0,
            total_strategy_equity=60000.0,
            portfolio_rows=(("SOXX",),),
        )

        sent_messages, _, _ = self._run_strategy(
            plan,
            prices={"SOXX.US": 322.74},
            estimate_max_purchase_quantity_value=0,
        )

        self.assertEqual(len(sent_messages), 1)
        self.assertNotIn("券商估算可买数量为 0", sent_messages[0])
        self.assertNotIn("可能有未完成挂单", sent_messages[0])

    def test_non_usd_cash_is_reported_when_usd_cash_is_zero(self):
        plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX", "BOXX", "QQQI", "SPYI"),
            risk_symbols=("SOXL", "SOXX"),
            income_symbols=("QQQI", "SPYI"),
            safe_haven_symbols=("BOXX",),
            targets={"SOXL": 0.0, "SOXX": 0.0, "BOXX": 0.0, "QQQI": 0.0, "SPYI": 0.0},
            market_values={"SOXL": 0.0, "SOXX": 0.0, "BOXX": 0.0, "QQQI": 0.0, "SPYI": 0.0},
            sellable_quantities={"SOXL": 0, "SOXX": 0, "BOXX": 0, "QQQI": 0, "SPYI": 0},
            quantities={"SOXL": 0, "SOXX": 0, "BOXX": 0, "QQQI": 0, "SPYI": 0},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=0.0,
            market_status="🚀 RISK-ON (SOXX+SOXL)",
            deploy_ratio_text="90.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXX 站上 140 日门槛线，持有 SOXL 70.0% + SOXX 20.0%",
            available_cash=0.0,
            total_strategy_equity=0.0,
            portfolio_rows=(("SOXL", "SOXX"), ("QQQI", "SPYI"), ("BOXX",)),
            cash_by_currency={"USD": 0.0, "SGD": 350.0},
        )

        sent_messages, _, _ = self._run_strategy(
            plan,
            prices={},
            dry_run_only=True,
        )

        # Missing BOXX quote is an independent issue, not healthy cycle success.
        self.assertEqual(sent_messages, ["Quote failed\nSymbol: BOXX.US\n'BOXX.US'"])
        self.assertEqual(self._last_cycle_result.dry_run_orders, ())
        self.assertEqual(self._last_cycle_result.pending_orders, ())

    def test_refreshes_account_state_after_sell_and_can_place_followup_buy(self):
        initial_plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX"),
            risk_symbols=("SOXL", "SOXX"),
            targets={"SOXL": 0.0, "SOXX": 34718.05},
            market_values={"SOXL": 31928.30, "SOXX": 0.0},
            sellable_quantities={"SOXL": 695, "SOXX": 0},
            quantities={"SOXL": 695, "SOXX": 0},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=101.95,
            market_status="🛡️ DE-LEVER (SOXX)",
            deploy_ratio_text="57.9%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="38.3%",
            signal_message="SOXX 跌破门槛线，防守持有 SOXX 57.9%",
            available_cash=101.95,
            total_strategy_equity=60000.0,
            portfolio_rows=(("SOXL", "SOXX"),),
        )
        refreshed_plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX"),
            risk_symbols=("SOXL", "SOXX"),
            targets={"SOXL": 0.0, "SOXX": 34718.05},
            market_values={"SOXL": 0.0, "SOXX": 0.0},
            sellable_quantities={"SOXL": 0, "SOXX": 0},
            quantities={"SOXL": 0, "SOXX": 0},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=40000.0,
            market_status="🛡️ DE-LEVER (SOXX)",
            deploy_ratio_text="57.9%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="38.3%",
            signal_message="SOXX 跌破门槛线，防守持有 SOXX 57.9%",
            available_cash=40000.0,
            total_strategy_equity=60000.0,
            portfolio_rows=(("SOXL", "SOXX"),),
        )
        before_sell_snapshot = _build_snapshot(initial_plan, phase="before_sell")
        after_sell_snapshot = _build_snapshot(refreshed_plan, phase="after_sell")
        sent_messages, observed_snapshots, observed_plan_inputs = self._run_strategy(
            initial_plan,
            refreshed_plan=refreshed_plan,
            portfolio_snapshots=[before_sell_snapshot, after_sell_snapshot],
            prices={"SOXL.US": 45.94, "SOXX.US": 322.74},
            estimate_max_purchase_quantity_value=200,
        )

        self.assertEqual(observed_snapshots, [before_sell_snapshot, after_sell_snapshot])
        self.assertEqual(len(sent_messages), 1)
        self.assertIn("⏳ 【订单待券商最终确认】", sent_messages[0])
        self.assertIn("限价卖出", sent_messages[0])
        self.assertIn("限价买入", sent_messages[0])
        self.assertNotIn("买入跳过", sent_messages[0])
        self.assertEqual(len(observed_plan_inputs), 2)

    def test_cash_sweep_symbol_can_fund_buy_when_investable_cash_is_zero(self):
        initial_plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX", "BOXX"),
            risk_symbols=("SOXL", "SOXX"),
            safe_haven_symbols=("BOXX",),
            targets={"SOXL": 500.0, "SOXX": 0.0, "BOXX": 1000.0},
            market_values={"SOXL": 0.0, "SOXX": 0.0, "BOXX": 1000.0},
            sellable_quantities={"SOXL": 0, "SOXX": 0, "BOXX": 10},
            quantities={"SOXL": 0, "SOXX": 0, "BOXX": 10},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=0.0,
            market_status="🧯 风控降档（SOXX）",
            deploy_ratio_text="15.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXX 仍在 140 日门槛线上方，但触发风控降档，目标仓位 SOXL 15.0%",
            available_cash=0.0,
            total_strategy_equity=1000.0,
            portfolio_rows=(("SOXL", "SOXX"), ("BOXX",)),
        )
        refreshed_plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX", "BOXX"),
            risk_symbols=("SOXL", "SOXX"),
            safe_haven_symbols=("BOXX",),
            targets={"SOXL": 500.0, "SOXX": 0.0, "BOXX": 1000.0},
            market_values={"SOXL": 0.0, "SOXX": 0.0, "BOXX": 500.0},
            sellable_quantities={"SOXL": 0, "SOXX": 0, "BOXX": 5},
            quantities={"SOXL": 0, "SOXX": 0, "BOXX": 5},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=1200.0,
            market_status="🧯 风控降档（SOXX）",
            deploy_ratio_text="15.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXX 仍在 140 日门槛线上方，但触发风控降档，目标仓位 SOXL 15.0%",
            available_cash=500.0,
            total_strategy_equity=1000.0,
            portfolio_rows=(("SOXL", "SOXX"), ("BOXX",)),
        )
        before_sell_snapshot = _build_snapshot(initial_plan, phase="before_cash_sweep")
        after_sell_snapshot = _build_snapshot(refreshed_plan, phase="after_cash_sweep")
        sent_messages, observed_snapshots, observed_plan_inputs = self._run_strategy(
            initial_plan,
            refreshed_plan=refreshed_plan,
            portfolio_snapshots=[before_sell_snapshot, after_sell_snapshot],
            prices={"SOXL.US": 100.0, "SOXX.US": 200.0, "BOXX.US": 100.0},
            estimate_max_purchase_quantity_value=10,
        )

        self.assertEqual(observed_snapshots, [before_sell_snapshot, after_sell_snapshot])
        self.assertEqual(len(observed_plan_inputs), 2)
        self.assertEqual(len(sent_messages), 1)
        self.assertIn("市价卖出", sent_messages[0])
        self.assertIn("限价买入", sent_messages[0])
        self.assertIn("SOXL", sent_messages[0])

    def test_cash_sweep_symbol_can_fund_buy_when_investable_cash_is_positive_but_short(self):
        initial_plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX", "BOXX"),
            risk_symbols=("SOXL", "SOXX"),
            safe_haven_symbols=("BOXX",),
            targets={"SOXL": 500.0, "SOXX": 0.0, "BOXX": 1000.0},
            market_values={"SOXL": 0.0, "SOXX": 0.0, "BOXX": 1000.0},
            sellable_quantities={"SOXL": 0, "SOXX": 0, "BOXX": 10},
            quantities={"SOXL": 0, "SOXX": 0, "BOXX": 10},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=200.0,
            market_status="🧯 风控降档（SOXX）",
            deploy_ratio_text="15.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXX 仍在 140 日门槛线上方，但触发风控降档，目标仓位 SOXL 15.0%",
            available_cash=200.0,
            total_strategy_equity=1000.0,
            portfolio_rows=(("SOXL", "SOXX"), ("BOXX",)),
        )
        refreshed_plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX", "BOXX"),
            risk_symbols=("SOXL", "SOXX"),
            safe_haven_symbols=("BOXX",),
            targets={"SOXL": 500.0, "SOXX": 0.0, "BOXX": 1000.0},
            market_values={"SOXL": 0.0, "SOXX": 0.0, "BOXX": 700.0},
            sellable_quantities={"SOXL": 0, "SOXX": 0, "BOXX": 7},
            quantities={"SOXL": 0, "SOXX": 0, "BOXX": 7},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=700.0,
            market_status="🧯 风控降档（SOXX）",
            deploy_ratio_text="15.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXX 仍在 140 日门槛线上方，但触发风控降档，目标仓位 SOXL 15.0%",
            available_cash=700.0,
            total_strategy_equity=1000.0,
            portfolio_rows=(("SOXL", "SOXX"), ("BOXX",)),
        )
        before_sell_snapshot = _build_snapshot(initial_plan, phase="before_cash_sweep_short")
        after_sell_snapshot = _build_snapshot(refreshed_plan, phase="after_cash_sweep_short")
        sent_messages, observed_snapshots, observed_plan_inputs = self._run_strategy(
            initial_plan,
            refreshed_plan=refreshed_plan,
            portfolio_snapshots=[before_sell_snapshot, after_sell_snapshot],
            prices={"SOXL.US": 100.0, "SOXX.US": 200.0, "BOXX.US": 100.0},
            estimate_max_purchase_quantity_value=10,
        )

        self.assertEqual(observed_snapshots, [before_sell_snapshot])
        self.assertEqual(len(observed_plan_inputs), 1)
        self.assertEqual(len(sent_messages), 1)
        self.assertIn("限价买入", sent_messages[0])
        self.assertIn("SOXL", sent_messages[0])

    def test_cash_sweep_symbol_does_not_sell_when_sweep_cannot_fund_one_share(self):
        initial_plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX", "BOXX"),
            risk_symbols=("SOXL", "SOXX"),
            safe_haven_symbols=("BOXX",),
            targets={"SOXL": 167.79, "SOXX": 0.0, "BOXX": 1000.0},
            market_values={"SOXL": 0.0, "SOXX": 0.0, "BOXX": 1000.0},
            sellable_quantities={"SOXL": 0, "SOXX": 0, "BOXX": 1},
            quantities={"SOXL": 0, "SOXX": 0, "BOXX": 1},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=14.46,
            market_status="🧯 风控降档（SOXX）",
            deploy_ratio_text="15.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXX 仍在 140 日门槛线上方，但触发风控降档，目标仓位 SOXL 15.0%",
            available_cash=14.46,
            total_strategy_equity=1000.0,
            portfolio_rows=(("SOXL", "SOXX"), ("BOXX",)),
        )
        refreshed_plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX", "BOXX"),
            risk_symbols=("SOXL", "SOXX"),
            safe_haven_symbols=("BOXX",),
            targets={"SOXL": 167.79, "SOXX": 0.0, "BOXX": 1000.0},
            market_values={"SOXL": 0.0, "SOXX": 0.0, "BOXX": 900.0},
            sellable_quantities={"SOXL": 0, "SOXX": 0, "BOXX": 0},
            quantities={"SOXL": 0, "SOXX": 0, "BOXX": 0},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=114.46,
            market_status="🧯 风控降档（SOXX）",
            deploy_ratio_text="15.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXX 仍在 140 日门槛线上方，但触发风控降档，目标仓位 SOXL 15.0%",
            available_cash=114.46,
            total_strategy_equity=1000.0,
            portfolio_rows=(("SOXL", "SOXX"), ("BOXX",)),
        )
        before_sell_snapshot = _build_snapshot(initial_plan, phase="before_cash_sweep_small_gap")
        after_sell_snapshot = _build_snapshot(refreshed_plan, phase="after_cash_sweep_small_gap")
        sent_messages, observed_snapshots, observed_plan_inputs = self._run_strategy(
            initial_plan,
            refreshed_plan=refreshed_plan,
            portfolio_snapshots=[before_sell_snapshot, after_sell_snapshot],
            prices={"SOXL.US": 167.79, "SOXX.US": 200.0, "BOXX.US": 100.0},
            estimate_max_purchase_quantity_value=10,
        )

        self.assertEqual(observed_snapshots, [before_sell_snapshot])
        self.assertEqual(len(observed_plan_inputs), 1)
        self.assertEqual(len(sent_messages), 1)
        self.assertNotIn("买入说明", sent_messages[0])
        self.assertNotIn("不足买入 1 股", sent_messages[0])
        self.assertNotIn("市价卖出", sent_messages[0])
        self.assertNotIn("限价买入", sent_messages[0])

    def test_cash_sweep_symbol_sells_full_position_when_helper_cannot_fund_buy(self):
        plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX", "BOXX"),
            risk_symbols=("SOXL", "SOXX"),
            safe_haven_symbols=("BOXX",),
            targets={"SOXL": 167.79, "SOXX": 0.0, "BOXX": 1000.0},
            market_values={"SOXL": 0.0, "SOXX": 0.0, "BOXX": 1000.0},
            sellable_quantities={"SOXL": 0, "SOXX": 0, "BOXX": 1.3823},
            quantities={"SOXL": 0, "SOXX": 0, "BOXX": 1.3823},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=14.46,
            market_status="🧯 风控降档（SOXX）",
            deploy_ratio_text="15.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXX 仍在 140 日门槛线上方，但触发风控降档，目标仓位 SOXL 15.0%",
            available_cash=14.46,
            total_strategy_equity=1000.0,
            portfolio_rows=(("SOXL", "SOXX"), ("BOXX",)),
        )
        refreshed_plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX", "BOXX"),
            risk_symbols=("SOXL", "SOXX"),
            safe_haven_symbols=("BOXX",),
            targets={"SOXL": 167.79, "SOXX": 0.0, "BOXX": 1000.0},
            market_values={"SOXL": 0.0, "SOXX": 0.0, "BOXX": 838.64},
            sellable_quantities={"SOXL": 0, "SOXX": 0, "BOXX": 0},
            quantities={"SOXL": 0, "SOXX": 0, "BOXX": 0},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=175.46,
            market_status="🧯 风控降档（SOXX）",
            deploy_ratio_text="15.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXX 仍在 140 日门槛线上方，但触发风控降档，目标仓位 SOXL 15.0%",
            available_cash=175.46,
            total_strategy_equity=1000.0,
            portfolio_rows=(("SOXL", "SOXX"), ("BOXX",)),
        )

        sent_messages, observed_snapshots, observed_plan_inputs = self._run_strategy(
            plan,
            refreshed_plan=refreshed_plan,
            portfolio_snapshots=[
                _build_snapshot(plan, phase="before_cash_sweep_whole_share"),
                _build_snapshot(refreshed_plan, phase="after_cash_sweep_whole_share"),
            ],
            prices={"SOXL.US": 167.79, "SOXX.US": 200.0, "BOXX.US": 116.59},
            estimate_max_purchase_quantity_value=10,
        )

        self.assertEqual(len(observed_snapshots), 2)
        self.assertEqual(len(observed_plan_inputs), 2)
        self.assertEqual(len(sent_messages), 1)
        self.assertIn("市价卖出", sent_messages[0])
        self.assertIn("BOXX", sent_messages[0])
        self.assertIn("SOXL", sent_messages[0])

    def test_dry_run_cash_sweep_can_simulate_buy_after_sell_settlement(self):
        initial_plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX", "BOXX"),
            risk_symbols=("SOXL", "SOXX"),
            safe_haven_symbols=("BOXX",),
            targets={"SOXL": 500.0, "SOXX": 0.0, "BOXX": 1000.0},
            market_values={"SOXL": 0.0, "SOXX": 0.0, "BOXX": 1000.0},
            sellable_quantities={"SOXL": 0, "SOXX": 0, "BOXX": 10},
            quantities={"SOXL": 0, "SOXX": 0, "BOXX": 10},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=0.0,
            market_status="🧯 风控降档（SOXX）",
            deploy_ratio_text="15.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXX 仍在 140 日门槛线上方，但触发风控降档，目标仓位 SOXL 15.0%",
            available_cash=0.0,
            total_strategy_equity=1000.0,
            portfolio_rows=(("SOXL", "SOXX"), ("BOXX",)),
        )

        sent_messages, _, _ = self._run_strategy(
            initial_plan,
            prices={"SOXL.US": 100.0, "SOXX.US": 200.0, "BOXX.US": 100.0},
            estimate_max_purchase_quantity_value=10,
            dry_run_only=True,
        )

        self.assertEqual(sent_messages, [])
        self.assertEqual(
            [(order["symbol"], order["side"]) for order in self._last_cycle_result.dry_run_orders
             if (order["symbol"], order["side"]) in [('BOXX.US', 'sell'), ('SOXL.US', 'buy')]],
            [('BOXX.US', 'sell'), ('SOXL.US', 'buy')],
        )
        self.assertEqual(self._last_cycle_result.pending_orders, ())
        # Preserve the exact 4 shares @ $100.50 business regression from the
        # former message assertion, independently of notification delivery.
        self.assertEqual(
            [order for order in self._last_cycle_result.dry_run_orders
             if order["symbol"] == "SOXL.US" and order["side"] == "buy"],
            [{"symbol": "SOXL.US", "side": "buy", "quantity": 4,
              "order_type": "limit", "status": "dry_run",
              "price": 100.50, "limit_price": 100.50}],
        )

    def test_dry_run_cash_sweep_reports_note_when_estimator_is_zero(self):
        initial_plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX", "BOXX"),
            risk_symbols=("SOXL", "SOXX"),
            safe_haven_symbols=("BOXX",),
            targets={"SOXL": 500.0, "SOXX": 0.0, "BOXX": 1000.0},
            market_values={"SOXL": 0.0, "SOXX": 0.0, "BOXX": 1000.0},
            sellable_quantities={"SOXL": 0, "SOXX": 0, "BOXX": 10},
            quantities={"SOXL": 0, "SOXX": 0, "BOXX": 10},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=0.0,
            market_status="🧯 风控降档（SOXX）",
            deploy_ratio_text="15.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="SOXX 仍在 140 日门槛线上方，但触发风控降档，目标仓位 SOXL 15.0%",
            available_cash=0.0,
            total_strategy_equity=1000.0,
            portfolio_rows=(("SOXL", "SOXX"), ("BOXX",)),
        )

        sent_messages, _, _ = self._run_strategy(
            initial_plan,
            prices={"SOXL.US": 100.0, "SOXX.US": 200.0, "BOXX.US": 100.0},
            estimate_max_purchase_quantity_value=0,
            dry_run_only=True,
        )

        self.assertEqual(sent_messages, [])
        self.assertEqual(
            [(order["symbol"], order["side"]) for order in self._last_cycle_result.dry_run_orders
             if (order["symbol"], order["side"]) in [('BOXX.US', 'sell')]],
            [('BOXX.US', 'sell')],
        )
        self.assertEqual(self._last_cycle_result.pending_orders, ())
        self.assertFalse(any(
            order["symbol"] == "SOXL.US" and order["side"] == "buy"
            for order in self._last_cycle_result.dry_run_orders
        ))

    def test_dry_run_rebuys_cash_sweep_symbol_with_remaining_investable_cash(self):
        initial_plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX", "BOXX"),
            risk_symbols=("SOXL", "SOXX"),
            safe_haven_symbols=("BOXX",),
            targets={"SOXL": 0.0, "SOXX": 0.0, "BOXX": 0.0},
            market_values={"SOXL": 0.0, "SOXX": 0.0, "BOXX": 0.0},
            sellable_quantities={"SOXL": 0, "SOXX": 0, "BOXX": 0},
            quantities={"SOXL": 0, "SOXX": 0, "BOXX": 0},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=1200.0,
            market_status="🧯 风控降档（SOXX）",
            deploy_ratio_text="0.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="无其他买单，仅保留现金回补",
            available_cash=1200.0,
            total_strategy_equity=1200.0,
            portfolio_rows=(("SOXL", "SOXX"), ("BOXX",)),
        )

        sent_messages, _, _ = self._run_strategy(
            initial_plan,
            prices={"SOXL.US": 100.0, "SOXX.US": 200.0, "BOXX.US": 100.0},
            estimate_max_purchase_quantity_value=10,
            dry_run_only=True,
        )

        self.assertEqual(sent_messages, [])
        self.assertEqual(
            [(order["symbol"], order["side"]) for order in self._last_cycle_result.dry_run_orders
             if (order["symbol"], order["side"]) in [('BOXX.US', 'buy')]],
            [('BOXX.US', 'buy')],
        )
        self.assertEqual(self._last_cycle_result.pending_orders, ())

    def test_cash_sweep_rebuy_skips_when_broker_estimate_is_zero(self):
        initial_plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX", "BOXX"),
            risk_symbols=("SOXL", "SOXX"),
            safe_haven_symbols=("BOXX",),
            targets={"SOXL": 0.0, "SOXX": 0.0, "BOXX": 0.0},
            market_values={"SOXL": 0.0, "SOXX": 0.0, "BOXX": 0.0},
            sellable_quantities={"SOXL": 0, "SOXX": 0, "BOXX": 0},
            quantities={"SOXL": 0, "SOXX": 0, "BOXX": 0},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=1200.0,
            market_status="🧯 风控降档（SOXX）",
            deploy_ratio_text="0.0%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="0.0%",
            signal_message="无其他买单，仅保留现金回补",
            available_cash=1200.0,
            total_strategy_equity=1200.0,
            portfolio_rows=(("SOXL", "SOXX"), ("BOXX",)),
        )

        sent_messages, _, _ = self._run_strategy(
            initial_plan,
            prices={"SOXL.US": 100.0, "SOXX.US": 200.0, "BOXX.US": 100.0},
            estimate_max_purchase_quantity_value=0,
        )

        self.assertEqual(len(sent_messages), 1)
        self.assertIn("💓 【策略运行心跳】", sent_messages[0])
        self.assertNotIn("BOXX.US 剩余可投资现金 $1200.00", sent_messages[0])
        self.assertNotIn("券商估算可买数量为 0", sent_messages[0])
        self.assertNotIn("市价买入] BOXX", sent_messages[0])

    def test_retries_account_refresh_after_sell_until_buying_power_updates(self):
        initial_plan = _build_plan(
            strategy_profile="tqqq_growth_income",
            strategy_symbols=("TQQQ", "BOXX"),
            risk_symbols=("TQQQ",),
            safe_haven_symbols=("BOXX",),
            targets={"TQQQ": 900.0, "BOXX": 100.0},
            market_values={"TQQQ": 0.0, "BOXX": 1000.0},
            sellable_quantities={"TQQQ": 0, "BOXX": 10},
            quantities={"TQQQ": 0, "BOXX": 10},
            current_min_trade=10.0,
            trade_threshold_value=10.0,
            investable_cash=101.95,
            market_status="",
            deploy_ratio_text="",
            income_ratio_text="",
            income_locked_ratio_text="",
            signal_message="🚀 入场信号",
            available_cash=101.95,
            total_strategy_equity=1200.0,
            portfolio_rows=(("TQQQ", "BOXX"),),
        )
        stale_refreshed_plan = _build_plan(
            strategy_profile="tqqq_growth_income",
            strategy_symbols=("TQQQ", "BOXX"),
            risk_symbols=("TQQQ",),
            safe_haven_symbols=("BOXX",),
            targets={"TQQQ": 900.0, "BOXX": 100.0},
            market_values={"TQQQ": 0.0, "BOXX": 1000.0},
            sellable_quantities={"TQQQ": 0, "BOXX": 10},
            quantities={"TQQQ": 0, "BOXX": 10},
            current_min_trade=10.0,
            trade_threshold_value=10.0,
            investable_cash=101.95,
            market_status="",
            deploy_ratio_text="",
            income_ratio_text="",
            income_locked_ratio_text="",
            signal_message="🚀 入场信号",
            available_cash=101.95,
            total_strategy_equity=1200.0,
            portfolio_rows=(("TQQQ", "BOXX"),),
        )
        settled_refreshed_plan = _build_plan(
            strategy_profile="tqqq_growth_income",
            strategy_symbols=("TQQQ", "BOXX"),
            risk_symbols=("TQQQ",),
            safe_haven_symbols=("BOXX",),
            targets={"TQQQ": 900.0, "BOXX": 100.0},
            market_values={"TQQQ": 0.0, "BOXX": 100.0},
            sellable_quantities={"TQQQ": 0, "BOXX": 1},
            quantities={"TQQQ": 0, "BOXX": 1},
            current_min_trade=10.0,
            trade_threshold_value=10.0,
            investable_cash=1001.95,
            market_status="",
            deploy_ratio_text="",
            income_ratio_text="",
            income_locked_ratio_text="",
            signal_message="🚀 入场信号",
            available_cash=1001.95,
            total_strategy_equity=1200.0,
            portfolio_rows=(("TQQQ", "BOXX"),),
        )

        before_sell_snapshot = _build_snapshot(initial_plan, phase="before_sell")
        stale_snapshot = _build_snapshot(stale_refreshed_plan, phase="stale_after_sell")
        settled_snapshot = _build_snapshot(settled_refreshed_plan, phase="settled_after_sell")
        sent_messages, observed_snapshots, observed_plan_inputs = self._run_strategy(
            initial_plan,
            refreshed_plan=[stale_refreshed_plan, settled_refreshed_plan],
            portfolio_snapshots=[
                before_sell_snapshot,
                stale_snapshot,
                settled_snapshot,
            ],
            prices={"TQQQ.US": 50.0, "BOXX.US": 100.0},
            estimate_max_purchase_quantity_value=200,
            strategy_display_name="TQQQ 增长收益",
            post_sell_refresh_attempts=2,
        )

        self.assertEqual(
            observed_snapshots,
            [before_sell_snapshot, stale_snapshot, settled_snapshot],
        )
        self.assertEqual(len(observed_plan_inputs), 3)
        self.assertEqual(len(sent_messages), 1)
        self.assertIn("市价卖出", sent_messages[0])
        self.assertIn("限价买入", sent_messages[0])
        self.assertIn("TQQQ", sent_messages[0])
        self.assertNotIn("买入说明", sent_messages[0])

    def test_dry_run_replaces_real_order_submission_with_summary_lines(self):
        initial_plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX"),
            risk_symbols=("SOXL", "SOXX"),
            targets={"SOXL": 0.0, "SOXX": 34718.05},
            market_values={"SOXL": 31928.30, "SOXX": 0.0},
            sellable_quantities={"SOXL": 695, "SOXX": 0},
            quantities={"SOXL": 695, "SOXX": 0},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=101.95,
            market_status="🛡️ DE-LEVER (SOXX)",
            deploy_ratio_text="57.9%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="38.3%",
            signal_message="SOXX 跌破门槛线，防守持有 SOXX 57.9%",
            available_cash=101.95,
            total_strategy_equity=60000.0,
            portfolio_rows=(("SOXL", "SOXX"),),
        )
        refreshed_plan = _build_plan(
            strategy_symbols=("SOXL", "SOXX"),
            risk_symbols=("SOXL", "SOXX"),
            targets={"SOXL": 0.0, "SOXX": 34718.05},
            market_values={"SOXL": 0.0, "SOXX": 0.0},
            sellable_quantities={"SOXL": 0, "SOXX": 0},
            quantities={"SOXL": 0, "SOXX": 0},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=40000.0,
            market_status="🛡️ DE-LEVER (SOXX)",
            deploy_ratio_text="57.9%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="38.3%",
            signal_message="SOXX 跌破门槛线，防守持有 SOXX 57.9%",
            available_cash=40000.0,
            total_strategy_equity=60000.0,
            portfolio_rows=(("SOXL", "SOXX"),),
        )
        sent_messages, _, _ = self._run_strategy(
            initial_plan,
            refreshed_plan=refreshed_plan,
            portfolio_snapshots=[
                _build_snapshot(initial_plan, phase="before_sell"),
                _build_snapshot(refreshed_plan, phase="after_sell"),
            ],
            prices={"SOXL.US": 45.94, "SOXX.US": 322.74},
            estimate_max_purchase_quantity_value=200,
            dry_run_only=True,
        )

        self.assertEqual(sent_messages, [])
        self.assertEqual(
            [(order["symbol"], order["side"]) for order in self._last_cycle_result.dry_run_orders
             if (order["symbol"], order["side"]) in [('SOXL.US', 'sell'), ('SOXX.US', 'buy')]],
            [('SOXL.US', 'sell'), ('SOXX.US', 'buy')],
        )
        self.assertEqual(self._last_cycle_result.pending_orders, ())

    def test_heartbeat_accepts_normalized_portfolio_and_execution_sections(self):
        plan = _build_plan(
            strategy_symbols=("SOXX",),
            risk_symbols=("SOXX",),
            targets={"SOXX": 34718.05},
            market_values={"SOXX": 0.0},
            sellable_quantities={"SOXX": 0},
            quantities={"SOXX": 0},
            current_min_trade=100.0,
            trade_threshold_value=100.0,
            investable_cash=101.95,
            market_status="🛡️ DE-LEVER (SOXX)",
            deploy_ratio_text="57.9%",
            income_ratio_text="0.0%",
            income_locked_ratio_text="38.3%",
            signal_message="SOXX 跌破门槛线，防守持有 SOXX 57.9%",
            available_cash=101.95,
            total_strategy_equity=60000.0,
            portfolio_rows=(("SOXX",),),
        )

        sent_messages, _, _ = self._run_strategy(
            plan,
            prices={"SOXX.US": 322.74},
        )

        self.assertEqual(len(sent_messages), 1)
        self.assertIn("💓 【策略运行心跳】", sent_messages[0])
        self.assertNotIn("可投资现金", sent_messages[0])
        self.assertNotIn("💵 资金\n  - 账户现金:", sent_messages[0])
        self.assertNotIn("📌 策略账户概览", sent_messages[0])
        self.assertIn("总资产（策略标的+现金）: $60,000.00", sent_messages[0])
        self.assertNotIn("可用现金: $101.95 | 可投资现金: $101.95", sent_messages[0])
        self.assertNotIn("SOXX: $0.00 / 0股", sent_messages[0])

    def test_dry_run_hybrid_noop_does_not_send_heartbeat(self):
        plan = _build_plan(
            strategy_profile="tqqq_growth_income",
            strategy_symbols=("TQQQ", "BOXX", "QQQI", "SPYI"),
            risk_symbols=("TQQQ",),
            income_symbols=("QQQI", "SPYI"),
            safe_haven_symbols=("BOXX",),
            targets={"TQQQ": 0.0, "BOXX": 0.0, "QQQI": 0.0, "SPYI": 0.0},
            market_values={"TQQQ": 0.0, "BOXX": 0.0, "QQQI": 0.0, "SPYI": 0.0},
            sellable_quantities={"TQQQ": 0, "BOXX": 0, "QQQI": 0, "SPYI": 0},
            quantities={"TQQQ": 0, "BOXX": 0, "QQQI": 0, "SPYI": 0},
            current_min_trade=250.0,
            trade_threshold_value=250.0,
            investable_cash=0.0,
            market_status="",
            deploy_ratio_text="",
            income_ratio_text="",
            income_locked_ratio_text="",
            signal_message="💤 等待信号",
            available_cash=0.0,
            total_strategy_equity=0.0,
            portfolio_rows=(("TQQQ", "BOXX"), ("QQQI", "SPYI")),
            benchmark_symbol="QQQ",
            benchmark_price=588.50,
            long_trend_value=595.25,
            exit_line=573.00,
        )

        sent_messages, _, _ = self._run_strategy(
            plan,
            prices={"TQQQ.US": 50.0, "BOXX.US": 100.0, "QQQI.US": 40.0, "SPYI.US": 45.0},
            dry_run_only=True,
            strategy_display_name="TQQQ 增长收益",
        )

        self.assertEqual(sent_messages, [])
        # Cycle facts remain available to the report without a success message.
        self.assertEqual(self._last_cycle_result.pending_orders, ())


class RequiredExecutionClaimTests(unittest.TestCase):
    def setUp(self):
        self.orders = []
        self.issues = []
        self.store_dir = self.enterContext(TemporaryDirectory())
        self.store = ExecutionMarkerStore(local_dir=self.store_dir)
        self.plan = _build_plan(
            strategy_symbols=("SOXL",), risk_symbols=("SOXL",),
            targets={"SOXL": 400.0}, market_values={"SOXL": 0.0},
            quantities={"SOXL": 0}, sellable_quantities={"SOXL": 0},
            current_min_trade=10.0, trade_threshold_value=10.0,
            investable_cash=500.0, available_cash=500.0, total_strategy_equity=500.0,
            market_status="Risk on", deploy_ratio_text="70.0%",
            income_ratio_text="0.0%", income_locked_ratio_text="0.0%",
            signal_message="Synthetic target", portfolio_rows=(("SOXL",),),
        )
        self.config = LongBridgeRebalanceConfig(
            limit_sell_discount=0.995, limit_buy_premium=1.0, separator="-",
            translator=build_translator("en"), with_prefix=lambda message: message,
            strategy_profile="soxl_soxx_trend_income", execution_state_account_scope="PAPER",
            physical_account_id="lb-paper-001",
            notify_no_trade_cycles=False,
        )
        self.runtime = LongBridgeRebalanceRuntime(
            bootstrap=lambda: (None, None, {}),
            resolve_rebalance_plan=lambda **_kwargs: self.plan,
            market_data_port_factory=lambda _context: CallableMarketDataPort(
                quote_loader=lambda symbol: QuoteSnapshot(
                    symbol=symbol, as_of="2026-04-21", last_price=100.0,
                )
            ),
            estimate_max_purchase_quantity=lambda *_args, **_kwargs: 5,
            notifications=CallableNotificationPort(lambda _message: None),
            notify_issue=lambda title, detail: self.issues.append((title, detail)),
            portfolio_port_factory=lambda *_contexts: CallablePortfolioPort(
                lambda: _build_snapshot(self.plan)
            ),
            execution_port_factory=lambda _context: CallableExecutionPort(self._submit),
        )

    def _submit(self, intent):
        self.orders.append(intent)
        return ExecutionReport(
            symbol=intent.symbol, side=intent.side, quantity=intent.quantity,
            status="submitted", broker_order_id="synthetic-order",
        )

    def _run(self, **overrides):
        return rebalance_service.run_strategy(
            runtime=self.runtime, config=replace(self.config, **overrides),
        )

    def _add_second_buy_target(self):
        self.plan["allocation"]["strategy_symbols"] = ("SOXL", "SOXX")
        self.plan["allocation"]["risk_symbols"] = ("SOXL", "SOXX")
        self.plan["allocation"]["targets"] = {"SOXL": 200.0, "SOXX": 200.0}
        self.plan["portfolio"]["market_values"]["SOXX"] = 0.0
        self.plan["portfolio"]["quantities"]["SOXX"] = 0
        self.plan["portfolio"]["sellable_quantities"]["SOXX"] = 0

    def test_unknown_submission_stops_cycle_and_retains_intent_and_claim(self):
        self._add_second_buy_target()
        for outcome in ("timeout", "unknown_report", "missing_report"):
            with self.subTest(outcome=outcome), TemporaryDirectory() as directory:
                self.orders.clear()
                self.issues.clear()
                store = ExecutionMarkerStore(local_dir=directory)

                def uncertain_submit(intent):
                    self.orders.append(intent)
                    if outcome == "timeout":
                        raise TimeoutError("synthetic-private-provider-detail")
                    if outcome == "missing_report":
                        return None
                    return ExecutionReport(
                        symbol=intent.symbol, side=intent.side, quantity=intent.quantity,
                        status="unknown", broker_order_id="synthetic-unknown-order",
                    )

                self.runtime = replace(self.runtime, execution_port_factory=lambda _context: CallableExecutionPort(uncertain_submit))
                result = self._run(execution_dedup_enabled=True, execution_state_store=store)
                self.assertEqual(len(self.orders), 1)
                self.assertFalse(result.action_done)
                self.assertEqual(len(result.pending_orders), 1)
                order = result.pending_orders[0]
                intent = self.orders[0]
                self.assertEqual((order["symbol"], order["side"], order["quantity"]), (intent.symbol, intent.side, intent.quantity))
                self.assertEqual(order["status"], "unknown")
                self.assertEqual(order["submission_status"], "unknown")
                from longbridge_platform.application.execution_receipt_adapter import attach_cycle_execution_receipt
                report = {
                    "platform": "longbridge", "strategy_profile": self.config.strategy_profile,
                    "dry_run": False, "runtime_target": {"execution_mode": "paper"},
                    "runtime_release_receipt": {
                        "attestation_state": "self_attested", "strategy_release": {"strategy_revision": "a" * 40},
                    },
                }
                attach_cycle_execution_receipt(report, result)
                self.assertEqual(report["execution_receipt"]["outcome"], "reconciliation_required")
                if outcome == "unknown_report":
                    self.assertEqual(order["broker_order_id"], "synthetic-unknown-order")
                self.assertNotIn("synthetic-private-provider-detail", str(self.issues))
                key = rebalance_service._build_execution_marker_key(config=replace(self.config, execution_dedup_enabled=True), execution=self.plan["execution"])
                original_claim = store.read_marker(key)
                self.assertEqual(original_claim["state"], "claimed")
                self.assertEqual(original_claim["metadata"]["order_intent"]["symbol"], intent.symbol)
                outcome_payload = json.loads(store._outcome_local_path(key).read_text())
                self.assertEqual(outcome_payload["metadata"]["pending_orders"], list(result.pending_orders))
                self._run(execution_dedup_enabled=True, execution_state_store=store)
                self.assertEqual(len(self.orders), 1)
                self.assertEqual(store.read_marker(key), original_claim)

    def test_unknown_sell_stops_remaining_sells_buys_and_refresh(self):
        self._add_second_buy_target()
        self.plan["allocation"]["targets"] = {"SOXL": 0.0, "SOXX": 200.0}
        self.plan["portfolio"]["market_values"]["SOXL"] = 400.0
        self.plan["portfolio"]["quantities"]["SOXL"] = 4
        self.plan["portfolio"]["sellable_quantities"]["SOXL"] = 4
        resolve_plan = Mock(return_value=self.plan)

        def submit(intent):
            self.orders.append(intent)
            raise TimeoutError("synthetic-private-provider-detail")

        self.runtime = replace(
            self.runtime, execution_port_factory=lambda _context: CallableExecutionPort(submit),
            resolve_rebalance_plan=resolve_plan,
        )
        result = self._run(execution_dedup_enabled=True, execution_state_store=self.store)
        self.assertEqual([(order.symbol, order.side) for order in self.orders], [("SOXL.US", "sell")])
        self.assertEqual(result.pending_orders[0]["status"], "unknown")
        self.assertEqual(resolve_plan.call_count, 1)

    def test_filled_order_and_claim_survive_outcome_store_failure(self):
        self._add_second_buy_target()

        def submit(intent):
            self.orders.append(intent)
            return ExecutionReport(
                symbol=intent.symbol, side=intent.side, quantity=intent.quantity,
                status="filled", broker_order_id="synthetic-filled-order",
                filled_quantity=intent.quantity, average_fill_price=100.0,
            )

        self.runtime = replace(
            self.runtime, execution_port_factory=lambda _context: CallableExecutionPort(submit),
            post_submit_order=Mock(side_effect=RuntimeError("synthetic-private-hook-detail")),
        )
        with patch.object(ExecutionMarkerStore, "record_outcome", side_effect=RuntimeError("synthetic-private-store-detail")):
            result = self._run(execution_dedup_enabled=True, execution_state_store=self.store)
        self.assertEqual(len(self.orders), 1)
        self.assertTrue(result.action_done)
        self.assertEqual(result.pending_orders[0]["submission_status"], "filled")
        self.assertEqual(result.pending_orders[0]["filled_quantity"], self.orders[0].quantity)
        self.assertEqual(result.pending_orders[0]["average_fill_price"], 100.0)
        key = rebalance_service._build_execution_marker_key(
            config=replace(self.config, execution_dedup_enabled=True), execution=self.plan["execution"],
        )
        self.assertEqual(self.store.read_marker(key)["state"], "claimed")
        self.assertNotIn("synthetic-private", str(self.issues))
        self._run(execution_dedup_enabled=True, execution_state_store=self.store)
        self.assertEqual(len(self.orders), 1)

    def test_definite_rejection_is_not_unknown_and_allows_next_intent(self):
        self._add_second_buy_target()

        def submit(intent):
            self.orders.append(intent)
            return ExecutionReport(
                symbol=intent.symbol, side=intent.side, quantity=intent.quantity,
                status="rejected" if len(self.orders) == 1 else "submitted",
                broker_order_id=None if len(self.orders) == 1 else "synthetic-accepted",
            )

        self.runtime = replace(self.runtime, execution_port_factory=lambda _context: CallableExecutionPort(submit))
        result = self._run(execution_dedup_enabled=True, execution_state_store=self.store)
        self.assertEqual(len(self.orders), 2)
        self.assertEqual(len(result.pending_orders), 1)
        self.assertEqual(result.pending_orders[0]["broker_order_id"], "synthetic-accepted")

    def test_acknowledged_order_hook_failure_stops_new_submits_without_losing_ack(self):
        self._add_second_buy_target()
        self.runtime = replace(self.runtime, post_submit_order=Mock(side_effect=RuntimeError("synthetic-private-hook-detail")))
        result = self._run(execution_dedup_enabled=True, execution_state_store=self.store)
        self.assertEqual(len(self.orders), 1)
        self.assertTrue(result.action_done)
        self.assertEqual(result.pending_orders[0]["submission_status"], "submitted")
        self.assertEqual(result.pending_orders[0]["broker_order_id"], "synthetic-order")
        self.assertNotIn("synthetic-private-hook-detail", str(self.issues))

    def test_unknown_order_survives_notification_failure(self):
        self._add_second_buy_target()

        def submit(intent):
            self.orders.append(intent)
            raise TimeoutError("synthetic uncertain submission")

        self.runtime = replace(
            self.runtime, execution_port_factory=lambda _context: CallableExecutionPort(submit),
            notify_issue=Mock(side_effect=RuntimeError("synthetic notification failed")),
            notifications=CallableNotificationPort(Mock(side_effect=RuntimeError("synthetic notification failed"))),
        )
        result = self._run(execution_dedup_enabled=True, execution_state_store=self.store)
        self.assertEqual(len(self.orders), 1)
        self.assertEqual(result.pending_orders[0]["status"], "unknown")

    def test_unknown_submission_notification_preserves_exception_cause(self):
        def submit(intent):
            self.orders.append(intent)
            raise TimeoutError("synthetic uncertain submission")

        self.runtime = replace(
            self.runtime, execution_port_factory=lambda _context: CallableExecutionPort(submit),
        )
        result = self._run(execution_dedup_enabled=True, execution_state_store=self.store)
        self.assertEqual(len(self.orders), 1)
        self.assertEqual(result.pending_orders[0]["status"], "unknown")
        detail = self.issues[-1][1]
        self.assertIn("broker_outcome_unknown_reconciliation_required", detail)
        self.assertIn("submit_exception: TimeoutError", detail)
        self.assertNotIn("synthetic uncertain submission", detail)

    def test_missing_claim_prerequisites_never_submit(self):
        cases = (
            {},
            {"execution_dedup_enabled": False, "execution_state_store": self.store},
            {"execution_dedup_enabled": True},
        )
        for side in ("buy", "sell"):
            if side == "sell":
                self.plan["allocation"]["targets"] = {"SOXL": 0.0}
                self.plan["portfolio"]["market_values"] = {"SOXL": 400.0}
                self.plan["portfolio"]["quantities"] = {"SOXL": 4}
                self.plan["portfolio"]["sellable_quantities"] = {"SOXL": 4}
            for overrides in cases:
                with self.subTest(side=side, overrides=tuple(overrides)):
                    result = self._run(**overrides)
                    self.assertFalse(result.action_done)
                    self.assertEqual(self.orders, [])

    def test_empty_marker_key_never_submits(self):
        self.plan["execution"].update(signal_date="", effective_date="")
        result = self._run(execution_dedup_enabled=True, execution_state_store=self.store)
        self.assertFalse(result.action_done)
        self.assertEqual(self.orders, [])

    def test_false_or_failed_claim_is_not_retried_and_never_submits(self):
        # Two executable intents exercise the latch after execution_service catches a failure.
        self.plan["allocation"]["strategy_symbols"] = ("SOXL", "SOXX")
        self.plan["allocation"]["risk_symbols"] = ("SOXL", "SOXX")
        self.plan["allocation"]["targets"] = {"SOXL": 200.0, "SOXX": 200.0}
        for field in ("market_values", "quantities", "sellable_quantities"):
            self.plan["portfolio"][field]["SOXX"] = 0
        for outcome in (False, RuntimeError("synthetic claim failure")):
            with self.subTest(outcome=type(outcome).__name__):
                self.issues.clear()
                store = Mock(spec=("has_marker", "claim_marker", "record_marker", "read_marker"))
                store.has_marker.return_value = False
                # First claim_marker is account-owner fence; second is execution claim.
                store.claim_marker.side_effect = [True, outcome, True]
                result = self._run(execution_dedup_enabled=True, execution_state_store=store)
                self.assertFalse(result.action_done)
                self.assertEqual(self.orders, [])
                self.assertEqual(store.claim_marker.call_count, 2)
                self.assertEqual([title for title, _detail in self.issues], ["Order submit failed"] * 2)
                store.record_marker.assert_not_called()
                self.assertNotIn("synthetic claim failure", str(self.issues))

    def test_paper_broker_non_dry_run_claims_before_single_submission(self):
        key = rebalance_service._build_execution_marker_key(
            config=replace(self.config, execution_dedup_enabled=True), execution=self.plan["execution"],
        )
        submit = self._submit

        def checked_submit(intent):
            self.assertTrue(ExecutionMarkerStore(local_dir=self.store_dir).has_marker(key))
            return submit(intent)

        self.runtime = replace(self.runtime, execution_port_factory=lambda _context: CallableExecutionPort(checked_submit))
        self.assertTrue(self._run(execution_dedup_enabled=True, execution_state_store=self.store).action_done)
        self.assertFalse(self._run(execution_dedup_enabled=True, execution_state_store=self.store).action_done)
        self.assertEqual(len(self.orders), 1)
        self.assertEqual((self.orders[0].symbol, self.orders[0].side, self.orders[0].quantity), ("SOXL.US", "buy", 4))

    def test_accepted_then_timeout_retains_local_claim_across_store_reopen(self):
        def accepted_then_timeout(intent):
            self.orders.append(intent)
            raise TimeoutError("synthetic uncertain submission")

        self.runtime = replace(self.runtime, execution_port_factory=lambda _context: CallableExecutionPort(accepted_then_timeout))
        self.assertFalse(self._run(execution_dedup_enabled=True, execution_state_store=self.store).action_done)
        reopened = ExecutionMarkerStore(local_dir=self.store_dir)
        key = rebalance_service._build_execution_marker_key(
            config=replace(self.config, execution_dedup_enabled=True), execution=self.plan["execution"],
        )
        self.assertTrue(reopened.has_marker(key))
        self.assertFalse(reopened.claim_marker(key))
        self.assertFalse(self._run(execution_dedup_enabled=True, execution_state_store=reopened).action_done)
        self.assertEqual(len(self.orders), 1)

    def test_dry_run_preview_does_not_require_claim(self):
        result = self._run(dry_run_only=True)
        self.assertTrue(result.dry_run_orders)
        self.assertEqual(self.orders, [])
        self.assertEqual(self.issues, [])

    def test_noop_does_not_attempt_claim_even_if_store_is_unavailable(self):
        self.plan["allocation"]["targets"] = {"SOXL": 0.0}
        store = Mock(spec=("has_marker", "claim_marker", "record_marker", "read_marker"))
        store.has_marker.return_value = False
        store.claim_marker.side_effect = RuntimeError("unavailable")
        for overrides in ({}, {"execution_dedup_enabled": True, "execution_state_store": store}):
            result = self._run(**overrides)
            self.assertFalse(result.action_done)
        store.claim_marker.assert_not_called()
        self.assertEqual(self.orders, [])
        self.assertEqual(self.issues, [])

    def test_existing_account_rejection_does_not_read_or_claim_marker(self):
        self.runtime = replace(self.runtime, account_identity_observer=lambda _context: BrokerAccountIdentity(
            platform_id="longbridge", account_types=("margin",),
        ))
        store = Mock(spec=("has_marker", "claim_marker", "record_marker", "read_marker"))
        store.has_marker.return_value = False
        result = self._run(
            execution_dedup_enabled=True, execution_state_store=store,
            account_identity_policy={"enforcement": "enforce", "expected_account_types": ["cash"]},
        )
        self.assertFalse(result.action_done)
        self.assertTrue(result.execution["account_identity_blocked"])
        self.assertEqual(self.orders, [])
        store.has_marker.assert_not_called()
        store.claim_marker.assert_not_called()
        self.assertEqual([title for title, _detail in self.issues], ["Account identity gate blocked broker orders"])

    def test_direct_live_routing_block_does_not_attempt_claim(self):
        self.plan["execution"]["effective_date"] = "2026-04-22"
        store = Mock(spec=("has_marker", "claim_marker", "record_marker", "read_marker"))
        result = self._run(execution_dedup_enabled=True, execution_state_store=store)
        self.assertFalse(result.action_done)
        self.assertTrue(result.execution["direct_live_routing_blocked"])
        self.assertEqual(self.orders, [])
        store.has_marker.assert_not_called()
        store.claim_marker.assert_not_called()
        self.assertEqual([title for title, _detail in self.issues], ["Next-session execution blocked"])


class RuntimeNotificationPolicyTests(unittest.TestCase):
    """Only synthetic cycle results; execution ports must never be used."""

    def _run_notification_case(self, *, execution=None, dry_run=False, action=False,
                               pending=(), preview=(), reasons=(), result_reasons=()):
        from longbridge_platform.notifications import unified
        from test_daily_policy_offline import Memory, setup

        env, report = setup()
        store = Memory()
        persist = unified.persist_candidate
        execution = dict(execution or {})
        plan = {"execution": {}, "portfolio": {}, "allocation": {"target_mode": "value"}}
        result = rebalance_service.ExecutionCycleResult(
            plan=plan, portfolio={}, execution=execution, allocation=plan["allocation"],
            logs=(), skip_logs=(), note_logs=(), action_done=action,
            pending_orders=pending, dry_run_orders=preview,
            notification_attention_reason_codes=result_reasons,
        )
        sent = []
        no_execution = Mock(side_effect=AssertionError("notification test must not submit"))
        runtime = LongBridgeRebalanceRuntime(
            bootstrap=lambda: ("synthetic-quote", "synthetic-trade", {}),
            resolve_rebalance_plan=lambda **_kwargs: plan,
            market_data_port_factory=lambda *_args: object(),
            estimate_max_purchase_quantity=no_execution,
            notifications=types.SimpleNamespace(send_text=sent.append),
            notify_issue=Mock(),
            portfolio_port_factory=lambda *_args: types.SimpleNamespace(
                get_portfolio_snapshot=lambda: types.SimpleNamespace(as_of="2026-10-06", metadata={})
            ),
            execution_port_factory=lambda *_args: types.SimpleNamespace(submit_order=no_execution),
        )
        config = LongBridgeRebalanceConfig(
            limit_sell_discount=1.0, limit_buy_premium=1.0, separator="-",
            translator=lambda key, **_kwargs: key, with_prefix=lambda text: text,
            dry_run_only=dry_run, notify_no_trade_cycles=False,
            notification_attention_reason_codes=reasons,
        )
        with (
            patch.dict(os.environ, env, clear=True),
            unified.bind_report(report),
            patch.object(unified, "persist_candidate", side_effect=lambda event, **kwargs: persist(event, env=env, store=store, **kwargs)),
            patch.object(rebalance_service, "execute_rebalance_cycle", return_value=result),
            patch.object(rebalance_service, "build_signal_snapshot", return_value={}),
            patch.object(rebalance_service.notification_renderers, "render_rebalance_notification", return_value="order"),
            patch.object(rebalance_service.notification_renderers, "render_heartbeat_notification", return_value="attention"),
            patch.object(rebalance_service, "NotificationPublisher") as publisher,
        ):
            publisher.return_value.publish.side_effect = sent.append
            returned = rebalance_service.run_strategy(runtime=runtime, config=config)
        self.assertIs(returned, result)
        self.assertEqual(returned.pending_orders, pending)
        self.assertEqual(returned.dry_run_orders, preview)
        self.assertEqual(returned.action_done, action)
        no_execution.assert_not_called()
        return sent

    def test_healthy_no_order_and_successful_preview_are_quiet(self):
        for kwargs in (
            {}, {"dry_run": True},
            {"dry_run": True, "action": True, "preview": ({"status": "dry_run"},)},
            {"execution": {"heartbeat_execution_state": "waiting_window",
                           "direct_live_routing_blocked": True,
                           "durable_live_execution_command": {"status": "QUEUED"}}},
            {"dry_run": True, "execution": {"no_execute": True, "no_order": True,
                                            "execution_authorized": False}},
        ):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self._run_notification_case(**kwargs), [])

    def test_anomalies_survive_quiet_policy_including_dry_run(self):
        for dry in (False, True):
            for execution in (
                {"execution_status": "blocked"}, {"execution_status": "rejected"},
                {"execution_status": "unknown"}, {"execution_status": "unrecognized"},
                {"heartbeat_execution_state": "blocked"}, {"reconciliation_required": True},
                {"data_error": "stale"}, {"persistence_error": "write_failed"},
                {"no_execute": True}, {"risk_gate": "REJECT"},
                {"risk_flags": ("rejected:stale_data",)},
                {"heartbeat_execution_state": "waiting_window", "execution_status": "unknown"},
                {"durable_live_execution_command": {"status": "UNKNOWN"}},
                {"no_execute": True, "no_order": True, "execution_authorized": False, "error": "bad_input"},
            ):
                with self.subTest(dry=dry, execution=execution):
                    self.assertEqual(self._run_notification_case(execution=execution, dry_run=dry), ["attention"])
            self.assertEqual(self._run_notification_case(dry_run=dry, reasons=("strategy_plugin_error",)), ["attention"])
            for reason in ("small_account_below_recommended_equity", "negative_cash", "pending_sell_release"):
                self.assertEqual(self._run_notification_case(dry_run=dry, result_reasons=(reason,)), ["attention"])

    def test_unconfirmed_order_facts_keep_delivery(self):
        for status in ("submitted", "accepted", "filled", "partially_filled", "unknown", "pending_reconciliation"):
            with self.subTest(status=status):
                self.assertEqual(self._run_notification_case(action=True, pending=({"submission_status": status},)), ["order"])
        # A completed action without an individual order collection is routine
        # only after its source-bound candidate has been durably stored.
        self.assertEqual(self._run_notification_case(action=True), [])

    def test_successful_preview_with_plugin_error_still_notifies(self):
        self.assertEqual(self._run_notification_case(
            dry_run=True, action=True, preview=({"status": "dry_run"},),
            reasons=("strategy_plugin_error",),
        ), ["attention"])

    def test_existing_marker_persistence_issue_is_not_suppressed(self):
        result = rebalance_service.ExecutionCycleResult(
            plan={}, portfolio={}, execution={}, allocation={}, logs=(), skip_logs=(),
            note_logs=(), action_done=True, pending_orders=({"submission_status": "submitted"},),
        )
        store = Mock()
        store.record_outcome.side_effect = RuntimeError("synthetic write failure")
        config = types.SimpleNamespace(execution_state_store=store, notify_no_trade_cycles=False)
        issue = Mock()
        rebalance_service._record_execution_marker(
            config=config, marker_key="synthetic-marker", result=result, notify_issue=issue,
        )
        issue.assert_called_once_with("Execution marker write failed", "execution_outcome_persistence_failed")
        self.assertEqual(result.pending_orders, ({"submission_status": "submitted"},))

    def test_waiting_requires_explicit_queued_command_evidence(self):
        for dry in (False, True):
            for execution in (
                {"heartbeat_execution_state": "waiting_window"},
                {"execution_status": "waiting_window"},
                {"heartbeat_execution_state": "waiting_window", "durable_live_execution_command": {}},
                {"heartbeat_execution_state": "waiting_window", "durable_live_execution_command": {"status": "UNKNOWN"}},
                {"heartbeat_execution_state": "waiting_window", "durable_live_execution_command": {"status": "PENDING_RECONCILIATION"}},
            ):
                with self.subTest(dry=dry, execution=execution):
                    self.assertEqual(self._run_notification_case(execution=execution, dry_run=dry), ["attention"])
            for status in ("QUEUED", "ALREADY_QUEUED"):
                self.assertEqual(self._run_notification_case(
                    dry_run=dry, execution={"heartbeat_execution_state": "waiting_window",
                        "direct_live_routing_blocked": True,
                        "durable_live_execution_command": {"status": status}},
                ), [])


if __name__ == "__main__":
    unittest.main()

