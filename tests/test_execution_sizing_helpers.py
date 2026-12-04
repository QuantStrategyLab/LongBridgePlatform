"""Contract and unit tests for extracted LongBridge execution sizing helpers."""

from __future__ import annotations

import unittest

from longbridge_platform.application import _execution_sizing_helpers as helpers
from longbridge_platform.application import execution_service


_EXPECTED_REEXPORTS = (
    "DEFAULT_BUY_QUANTITY_STEP",
    "DEFAULT_SAFE_HAVEN_CASH_SUBSTITUTE_THRESHOLD_USD",
    "FRACTIONAL_BUY_QUANTITY_STEP",
    "MIN_FRACTIONAL_BUY_NOTIONAL_USD",
    "SMALL_ACCOUNT_EXISTING_WHOLE_SHARE_RETENTION_MIN_TARGET_SHARE_RATIO_BY_SYMBOL",
    "SMALL_ACCOUNT_EXISTING_WHOLE_SHARE_RETENTION_SYMBOLS",
    "SMALL_ACCOUNT_SAFE_HAVEN_CASH_SUBSTITUTE_LIMIT_USD",
    "SMALL_ACCOUNT_WHOLE_SHARE_BOOTSTRAP_MIN_TARGET_SHARE_RATIO_BY_SYMBOL",
    "_apply_safe_haven_cash_substitution",
    "_candidate_risk_income_symbols",
    "_coerce_order_quantity",
    "_execution_is_blocked",
    "_filled_sell_release_value",
    "_floor_lot_quantity",
    "_floor_whole_share_quantity",
    "_format_cash_by_currency",
    "_format_optional_equity",
    "_format_symbol_with_suffix",
    "_has_positive_non_usd_cash",
    "_is_truthy",
    "_limit_buy_premium_for_symbol",
    "_limit_buy_price",
    "_market_symbol",
    "_noop_sleep",
    "_normalize_buy_quantity",
    "_normalize_cash_by_currency",
    "_normalize_float_map",
    "_normalize_trade_quantity",
    "_planned_whole_share_buy_quantity",
    "_positive_target_total",
    "_safe_haven_cash_symbols",
    "_sell_delta_exceeds_floor",
    "_sell_order_quantity",
    "_serialize_quote_snapshot",
    "_should_bootstrap_whole_share_buy",
    "_should_retain_existing_whole_share",
    "_should_top_up_existing_whole_share_buy",
    "_small_account_cash_substitution_note_key",
    "_small_account_drift_reference_targets",
    "format_small_account_whole_share_bootstrap_notes",
    "record_note_log",
    "record_skip_log",
    "record_small_account_cash_substitution_notes",
    "record_small_account_whole_share_bootstrap_notes",
    "safe_quote_last_price",
)


class LongBridgeExecutionSizingHelpersTests(unittest.TestCase):
    def test_reexport_surface_preserves_identity(self):
        for name in _EXPECTED_REEXPORTS:
            self.assertIs(getattr(execution_service, name), getattr(helpers, name))

    def test_execution_is_blocked_enforces_fail_closed_invariants(self):
        approved_plan = {"execution": {"risk_gate": "APPROVE"}}
        approved_exec = {"risk_gate": "APPROVE"}
        approved_alloc = {"risk_gate": "APPROVE"}
        self.assertFalse(
            helpers._execution_is_blocked(
                plan=approved_plan,
                execution=approved_exec,
                allocation=approved_alloc,
            )
        )
        self.assertTrue(
            helpers._execution_is_blocked(
                plan=approved_plan,
                execution={},
                allocation=approved_alloc,
            )
        )
        for blocked_alloc in (
            {"no_execute": True},
            {"no_order": True},
            {"execution_authorized": False},
            {"risk_gate": "HOLD"},
            {"risk_flags": "no_execute"},
            {"risk_flags": ["rejected:drawdown"]},
        ):
            self.assertTrue(
                helpers._execution_is_blocked(
                    plan=approved_plan,
                    execution=approved_exec,
                    allocation=blocked_alloc,
                )
            )

    def test_planned_whole_share_buy_quantity_delegates_to_normalize_buy_quantity(self):
        whole_qty = helpers._planned_whole_share_buy_quantity(
            "SOXX",
            target_value=250.0,
            current_value=0.0,
            buy_budget=250.0,
            available_buying_power=500.0,
            ref_price=100.0,
            quantity_step=1.0,
        )
        self.assertEqual(whole_qty, 2)

        frac_qty = helpers._planned_whole_share_buy_quantity(
            "SOXX",
            target_value=150.0,
            current_value=0.0,
            buy_budget=150.0,
            available_buying_power=500.0,
            ref_price=100.0,
            quantity_step=0.0001,
        )
        self.assertEqual(frac_qty, 1.5)


if __name__ == "__main__":
    unittest.main()
