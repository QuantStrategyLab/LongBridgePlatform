import dataclasses
import importlib
import json
import os
import sys
import tempfile
import types
import unittest
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / "src"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
PLATFORM_KIT_SRC = ROOT.parent / "QuantPlatformKit" / "src"
if str(PLATFORM_KIT_SRC) not in sys.path:
    sys.path.insert(0, str(PLATFORM_KIT_SRC))

from quant_platform_kit.common.runtime_target import build_runtime_target
from quant_platform_kit.common.models import OrderIntent


@contextmanager
def install_stub_modules(*, notify_lang="en"):
    flask_module = types.ModuleType("flask")
    request = types.SimpleNamespace(method="GET")

    class Flask:
        def __init__(self, _name):
            self._routes = {}

        def route(self, path, methods=None):
            def decorator(func):
                self._routes[(path, tuple(methods or []))] = func
                return func

            return decorator

        def test_request_context(self, *_args, **_kwargs):
            method = _kwargs.get("method", "GET")

            class _Context:
                def __enter__(self_inner):
                    self_inner.previous_method = request.method
                    request.method = method
                    return self_inner

                def __exit__(self_inner, exc_type, exc, tb):
                    request.method = self_inner.previous_method
                    return False

            return _Context()

        def run(self, *args, **kwargs):
            return None

    flask_module.Flask = Flask
    flask_module.request = request

    requests_module = types.ModuleType("requests")
    requests_module.post = lambda *args, **kwargs: None

    cloud_run_module = types.ModuleType("longbridge_platform.entrypoints.cloud_run")
    cloud_run_module.is_market_open_now = lambda **_kwargs: True

    runtime_config_support_module = types.ModuleType("longbridge_platform.runtime_config_support")
    runtime_config_support_module.load_platform_runtime_settings = lambda **_kwargs: types.SimpleNamespace(
        project_id=None,
        secret_name="longport-token-hk",
        account_prefix="HK",
        strategy_profile="soxl_soxx_trend_income",
        strategy_display_name="SOXL/SOXX Semiconductor Trend Income",
        strategy_domain="us_equity",
        account_region="HK",
        market="HK",
        market_calendar="XHKG",
        market_timezone="Asia/Hong_Kong",
        symbol_suffix=".HK",
        trading_currency="HKD",
        notify_lang=notify_lang,
        tg_token=None,
        tg_chat_id="shared-chat-id",
        dry_run_only=False,
        notification_channel="telegram",
        wecom_webhook_url=None,
        dingtalk_webhook_url=None,
        feishu_webhook_url=None,
        serverchan_webhook_url=None,
        strategy_metadata=None,
        strategy_plugin_alert_email_recipients=(),
        strategy_plugin_alert_email_sender_email=None,
        strategy_plugin_alert_email_sender_password=None,
        strategy_plugin_alert_sms_recipients=(),
        strategy_plugin_alert_sms_account_id=None,
        strategy_plugin_alert_sms_auth_token=None,
        runtime_target=build_runtime_target(
            platform_id="longbridge",
            strategy_profile="soxl_soxx_trend_income",
            dry_run_only=False,
            deployment_selector="HK",
            account_selector=("HK",),
            account_scope="HK",
            service_name="longbridge-quant-hk-service",
        ),
    )

    qpk_longbridge_module = types.ModuleType("quant_platform_kit.longbridge")
    qpk_longbridge_module.__path__ = []
    qpk_longbridge_module.build_contexts = lambda *args, **kwargs: ("quote-context", "trade-context")
    qpk_longbridge_module.calculate_rotation_indicators = lambda *args, **kwargs: {}
    qpk_longbridge_module.estimate_max_purchase_quantity = lambda *args, **kwargs: 0
    qpk_longbridge_module.fetch_last_price = lambda *args, **kwargs: 0.0
    qpk_longbridge_module.fetch_order_status = lambda *args, **kwargs: None
    qpk_longbridge_module.fetch_strategy_account_state = lambda *args, **kwargs: {}
    qpk_longbridge_module.fetch_token_from_secret = lambda *args, **kwargs: "token"
    qpk_longbridge_module.refresh_token_if_needed = lambda *args, **kwargs: "token"
    qpk_longbridge_module.submit_order = lambda *args, **kwargs: None
    qpk_longbridge_market_data_module = types.ModuleType(
        "quant_platform_kit.longbridge.market_data"
    )
    qpk_longbridge_market_data_module.fetch_lot_sizes = (
        lambda *_args, **_kwargs: {}
    )

    google_module = types.ModuleType("google")
    google_module.__path__ = []

    google_auth_module = types.ModuleType("google.auth")
    google_auth_module.default = lambda *args, **kwargs: (None, None)
    google_auth_transport_module = types.ModuleType("google.auth.transport")
    google_auth_transport_requests_module = types.ModuleType("google.auth.transport.requests")
    google_auth_transport_requests_module.Request = type("Request", (), {})
    google_oauth2_module = types.ModuleType("google.oauth2")
    google_oauth2_id_token_module = types.ModuleType("google.oauth2.id_token")
    google_oauth2_id_token_module.fetch_id_token = lambda *_args, **_kwargs: "id-token"

    google_cloud_module = types.ModuleType("google.cloud")
    google_cloud_module.__path__ = []
    google_secretmanager_module = types.ModuleType("google.cloud.secretmanager_v1")

    google_module.auth = google_auth_module
    google_auth_module.transport = google_auth_transport_module
    google_auth_transport_module.requests = google_auth_transport_requests_module
    google_oauth2_module.id_token = google_oauth2_id_token_module
    google_cloud_module.secretmanager_v1 = google_secretmanager_module

    pandas_module = types.ModuleType("pandas")
    pandas_module.Timestamp = lambda value=None: value

    pandas_market_calendars = types.ModuleType("pandas_market_calendars")

    strategy_runtime_module = types.ModuleType("longbridge_platform.strategy_runtime")
    strategy_runtime_module.load_strategy_runtime = lambda *_args, **_kwargs: types.SimpleNamespace(
        merged_runtime_config={"trend_ma_window": 150},
        managed_symbols=("SOXL", "SOXX", "BOXX", "QQQI", "SPYI"),
        runtime_adapter=types.SimpleNamespace(
            available_inputs=frozenset({"derived_indicators", "portfolio_snapshot"}),
            runtime_policy=types.SimpleNamespace(signal_effective_after_trading_days=1),
        ),
        evaluate=lambda **_kwargs: None,
    )

    longport_module = types.ModuleType("longport")
    longport_module.__path__ = []
    openapi_module = types.ModuleType("longport.openapi")
    for name in (
        "Config",
        "QuoteContext",
        "TradeContext",
        "Period",
        "AdjustType",
        "OrderType",
        "OrderSide",
        "TimeInForceType",
        "OrderStatus",
    ):
        setattr(openapi_module, name, type(name, (), {}))

    us_equity_strategies_module = types.ModuleType("us_equity_strategies")
    us_equity_strategies_module.__path__ = []
    cash_only_equity_module = types.ModuleType("us_equity_strategies.cash_only_equity")
    cash_only_equity_module.normalize_account_state_from_snapshot = (
        lambda snapshot, **_kwargs: snapshot
    )
    catalog_module = types.ModuleType("us_equity_strategies.catalog")
    catalog_module.resolve_canonical_profile = lambda profile: profile

    strategy_registry_module = types.ModuleType("longbridge_platform.strategy_registry")
    strategy_registry_module.LONGBRIDGE_PLATFORM = "longbridge"
    strategy_registry_module.V7_LONGTERM_COMPOUNDING_PROFILE = (
        "soxl_soxx_core_only_p2_v7_longterm_compounding_cash_reserve"
    )
    strategy_registry_module.PLATFORM_CAPABILITY_MATRIX = types.SimpleNamespace(
        supported_capabilities=frozenset()
    )
    strategy_registry_module.STRATEGY_CATALOG = types.SimpleNamespace(definitions={})
    strategy_registry_module.resolve_strategy_definition = lambda profile, **_kwargs: types.SimpleNamespace(
        profile=profile
    )

    modules = {
        "flask": flask_module,
        "requests": requests_module,
        "longbridge_platform.entrypoints.cloud_run": cloud_run_module,
        "longbridge_platform.runtime_config_support": runtime_config_support_module,
        "quant_platform_kit.longbridge": qpk_longbridge_module,
        "quant_platform_kit.longbridge.market_data": qpk_longbridge_market_data_module,
        "google": google_module,
        "google.auth": google_auth_module,
        "google.auth.transport": google_auth_transport_module,
        "google.auth.transport.requests": google_auth_transport_requests_module,
        "google.oauth2": google_oauth2_module,
        "google.oauth2.id_token": google_oauth2_id_token_module,
        "google.cloud": google_cloud_module,
        "google.cloud.secretmanager_v1": google_secretmanager_module,
        "pandas": pandas_module,
        "pandas_market_calendars": pandas_market_calendars,
        "longbridge_platform.strategy_runtime": strategy_runtime_module,
        "longport": longport_module,
        "longport.openapi": openapi_module,
        "us_equity_strategies": us_equity_strategies_module,
        "us_equity_strategies.cash_only_equity": cash_only_equity_module,
        "us_equity_strategies.catalog": catalog_module,
        "longbridge_platform.strategy_registry": strategy_registry_module,
    }
    original = {name: sys.modules.get(name) for name in modules}
    sys.modules.update(modules)
    try:
        yield
    finally:
        for name, previous in original.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
        pkg = sys.modules.get("longbridge_platform")
        entrypoints_pkg = sys.modules.get("longbridge_platform.entrypoints")
        for parent, attr, full_name in (
            (pkg, "runtime_config_support", "longbridge_platform.runtime_config_support"),
            (pkg, "strategy_runtime", "longbridge_platform.strategy_runtime"),
            (pkg, "strategy_registry", "longbridge_platform.strategy_registry"),
            (entrypoints_pkg, "cloud_run", "longbridge_platform.entrypoints.cloud_run"),
        ):
            if parent is not None:
                previous = original[full_name]
                if previous is None:
                    parent.__dict__.pop(attr, None)
                else:
                    setattr(parent, attr, previous)


def load_module(*, notify_lang="en"):
    with install_stub_modules(notify_lang=notify_lang):
        with patch.dict(
            os.environ,
            {
                "GLOBAL_TELEGRAM_CHAT_ID": "shared-chat-id",
            },
            clear=False,
        ):
            sys.modules.pop("longbridge_platform.main", None)
            return importlib.import_module("longbridge_platform.main")


_NY = ZoneInfo("America/New_York")

_SESSION_GUARD_ENV_KEYS = (
    "ACCOUNT_NEW_RISK_GATE",
    "EXECUTION_REPORT_GCS_URI",
    "EXECUTION_REPORT_OUTPUT_DIR",
    "FUSE_OBSERVE_UNTIL",
    "FUSE_READBACK_MODE",
    "FUSE_TRADE_DATE",
    "LONGBRIDGE_EXECUTION_STATE_CLOUD_URI",
    "LONGBRIDGE_EXECUTION_STATE_URI",
    "QSL_RUNTIME_TARGET_JSON",
    "RUNTIME_TARGET_JSON",
)


@contextmanager
def isolated_session_env():
    """Remove force-run/session/report env via pytest monkeypatch."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        for key in list(os.environ):
            if key.endswith("_FORCE_RUN") or key in _SESSION_GUARD_ENV_KEYS:
                monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("TZ", os.environ.get("TZ", "UTC"))
        yield


class _SessionGuardClock(datetime):
    """Frozen clock shared by the HTTP entry-point print path and cloud_run guard."""

    current = datetime(2026, 1, 1, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz is not None else cls.current

    @classmethod
    def set_et(cls, local_iso):
        cls.current = datetime.fromisoformat(local_iso).replace(tzinfo=_NY)


class _InMemorySessionReportingAdapters:
    report_gcs_prefix_uri = "gs://example-unit-test-session-guard/reports"

    def __init__(self, observed):
        self._observed = observed

    def start_run(self):
        report = {
            "run_id": "run-session-guard",
            "status": "pending",
            "summary": {},
            "dry_run": False,
        }
        self._observed["report"] = report
        return types.SimpleNamespace(run_id="run-session-guard"), report

    def log_event(self, _context, event, **_fields):
        self._observed["events"].append(event)

    def persist_execution_report(self, report):
        self._observed["persisted_reports"].append(dict(report))
        return "gs://example-unit-test-session-guard/reports/run-session-guard.json"


class _InMemorySessionNotificationAdapters:
    def __init__(self, observed):
        self._observed = observed

    def publish_cycle_notification(self, **_kwargs):
        self._observed["notifications"].append("cycle")


class _SessionGuardComposer:
    def __init__(self, observed, execution_port_factory=None):
        self._observed = observed
        self._execution_port_factory = execution_port_factory

    def build_reporting_adapters(self):
        return _InMemorySessionReportingAdapters(self._observed)

    def build_notification_adapters(self, **_kwargs):
        return _InMemorySessionNotificationAdapters(self._observed)

    def load_strategy_plugin_signals(self, *_args, **_kwargs):
        return (), None

    def attach_strategy_plugin_report(self, *_args, **_kwargs):
        return None

    def with_prefix(self, message):
        return message

    def build_rebalance_runtime(self, **_kwargs):
        self._observed["runtime_built"] = True
        return types.SimpleNamespace(
            execution_port_factory=self._execution_port_factory
        )

    def build_rebalance_config(self, **kwargs):
        self._observed["config_kwargs"] = dict(kwargs)
        return types.SimpleNamespace(**kwargs)


def _new_session_guard_observation():
    return {
        "events": [],
        "cycles": [],
        "finalized": [],
        "persisted_reports": [],
        "notifications": [],
        "config_kwargs": {},
        "report": None,
        "runtime_built": False,
        "cycle_invoked": False,
        "submission_time_market_open": None,
        "admission_live_session_authorized": None,
        "production_live_session_authorized": None,
        "session_guard_reason": None,
        "broker_submits": [],
    }


def _install_session_guard_stubs(
    module, real_cloud_run, observed, *, execution_port_factory=None
):
    module.MARKET_CALENDAR = "NYSE"
    module.MARKET_TIMEZONE = "America/New_York"
    module.is_market_open_now = real_cloud_run.is_market_open_now
    module.build_composer = lambda **_kwargs: _SessionGuardComposer(
        observed, execution_port_factory
    )
    module.publish_strategy_plugin_alerts = lambda *_args, **_kwargs: None
    module.emit_runtime_log = (
        lambda _context, event, **_fields: observed["events"].append(event)
    )

    def finalize(report, *, status, summary=None, diagnostics=None):
        report["status"] = status
        observed["finalized"].append(
            {"status": status, "summary": summary, "diagnostics": diagnostics}
        )

    module.finalize_runtime_report = finalize


@contextmanager
def _session_guard_notifications_stub(module):
    unified = module.unified_notifications
    with patch.multiple(
        unified,
        bind_report=lambda *_args, **_kwargs: nullcontext(),
        enabled=lambda *_args, **_kwargs: False,
        attach_cycle_event=lambda *_args, **_kwargs: None,
        report_archive_confirmed=lambda *_args, **_kwargs: True,
        persist_archived_report=lambda *_args, **_kwargs: True,
        recover_runtime=lambda *_args, **_kwargs: None,
        record_failure=lambda *_args, **_kwargs: None,
        dispatch_immediate=lambda *_args, **_kwargs: None,
        _storage_failure=lambda *_args, **_kwargs: None,
    ):
        yield


def _cycle_recording_only(observed):
    def cycle(**_kwargs):
        observed["cycles"].append({"invoked": True})
        return None

    return cycle


def _guarded_execution_port_factory(clock, observed):
    from longbridge_platform.application.runtime_broker_adapters import (
        build_runtime_broker_adapters,
    )

    def broker_submit(*args, **kwargs):
        observed["broker_submits"].append((args, kwargs))
        raise AssertionError("broker submit must not be reached outside the session")

    adapters = build_runtime_broker_adapters(
        strategy_symbols=("SOXL",),
        account_hash="session-guard-test",
        fetch_last_price_fn=lambda *_args, **_kwargs: 100.0,
        fetch_strategy_account_state_fn=lambda *_args, **_kwargs: {},
        submit_order_fn=broker_submit,
        clock=lambda: clock.now(timezone.utc),
        market_calendar="NYSE",
        market_timezone="America/New_York",
    )
    return adapters.build_execution_port


def _session_guard_production_plan():
    """Minimal value-target plan that makes production submit one buy order."""
    symbols = ("SOXL",)
    return {
        "strategy_profile": "soxl_soxx_trend_income",
        "allocation": {
            "target_mode": "value",
            "strategy_symbols": symbols,
            "risk_symbols": symbols,
            "income_symbols": (),
            "safe_haven_symbols": (),
            "targets": {"SOXL": 400.0},
        },
        "portfolio": {
            "account_new_risk_snapshot": {
                "observation_status": "COMPLETE",
                "reconciliation_status": "VERIFIED",
                "circuit_breaker_state": "CLOSED",
            },
            "strategy_symbols": symbols,
            "portfolio_rows": (("SOXL",),),
            "market_values": {"SOXL": 0.0},
            "quantities": {"SOXL": 0},
            "sellable_quantities": {"SOXL": 0},
            "total_equity": 500.0,
            "liquid_cash": 500.0,
            "cash_sweep_symbol": None,
            "cash_by_currency": {},
        },
        "execution": {
            "risk_gate": "APPROVE",
            "risk_flags": ("risk_gate:passed",),
            "trade_threshold_value": 10.0,
            "status_display": "Risk on",
            "signal_display": "SOXL target",
            "deploy_ratio_text": "70.0%",
            "income_ratio_text": "0.0%",
            "income_locked_ratio_text": "0.0%",
            "investable_cash": 500.0,
            "current_min_trade": 10.0,
            "dashboard_text": "synthetic dashboard",
            "benchmark_symbol": "",
            "benchmark_price": 0.0,
            "long_trend_value": 0.0,
            "exit_line": 0.0,
            "signal_date": "2026-12-07",
            "effective_date": "2026-12-07",
            "execution_timing_contract": "next_trading_day",
        },
    }


def _production_session_guard_runtime(*, execution_port_factory):
    from longbridge_platform.application.runtime_dependencies import (
        LongBridgeRebalanceRuntime,
    )
    from quant_platform_kit.common.models import Position, PortfolioSnapshot, QuoteSnapshot
    from quant_platform_kit.common.port_adapters import (
        CallableMarketDataPort,
        CallableNotificationPort,
        CallablePortfolioPort,
    )

    plan = _session_guard_production_plan()
    symbols = plan["allocation"]["strategy_symbols"]
    snapshot = PortfolioSnapshot(
        as_of="2026-12-07",
        total_equity=500.0,
        buying_power=500.0,
        cash_balance=500.0,
        positions=tuple(
            Position(symbol=symbol, quantity=0.0, market_value=0.0) for symbol in symbols
        ),
        metadata={"cash_by_currency": {}},
    )
    return LongBridgeRebalanceRuntime(
        bootstrap=lambda: ("quote-context", "trade-context", {}),
        resolve_rebalance_plan=lambda **_kwargs: plan,
        market_data_port_factory=lambda _quote_context: CallableMarketDataPort(
            quote_loader=lambda symbol: QuoteSnapshot(
                symbol=symbol,
                as_of="2026-12-07",
                last_price=100.0,
            )
        ),
        estimate_max_purchase_quantity=lambda *_args, **_kwargs: 5,
        notifications=CallableNotificationPort(lambda _message: None),
        notify_issue=lambda *_args, **_kwargs: None,
        portfolio_port_factory=lambda *_args: CallablePortfolioPort(lambda: snapshot),
        execution_port_factory=execution_port_factory,
        fetch_order_status=lambda *_args, **_kwargs: None,
    )


class _SessionGuardExecutionStore:
    """In-memory marker store that grants the single-cycle execution claim."""

    def __init__(self):
        self.claimed = []

    def has_marker(self, _key):
        return False

    def read_marker(self, _key):
        return None

    def claim_marker(self, key, metadata=None):
        self.claimed.append((key, dict(metadata or {})))
        return True

    def record_marker(self, *_args, **_kwargs):
        return None

    def record_outcome(self, *_args, **_kwargs):
        return None


def _production_session_guard_config(*, live_execution_session_authorized=False):
    from longbridge_platform.application.runtime_dependencies import (
        LongBridgeRebalanceConfig,
    )
    from longbridge_platform.notifications.telegram import build_translator

    return LongBridgeRebalanceConfig(
        limit_sell_discount=0.995,
        limit_buy_premium=1.0,
        separator="-",
        translator=build_translator("en"),
        with_prefix=lambda message: message,
        strategy_profile="soxl_soxx_trend_income",
        notify_no_trade_cycles=False,
        cash_only_execution=True,
        execution_dedup_enabled=True,
        execution_state_store=_SessionGuardExecutionStore(),
        execution_state_account_scope="PAPER",
        physical_account_id="lb-test-001",
        durable_live_execution_session_authorized=bool(
            live_execution_session_authorized
        ),
    )


def _cycle_submitting_via_guarded_port(
    clock, observed, real_cloud_run, after_iso=None
):
    """Run the production rebalance function, not a hand-rolled submit loop.

    Replacing ``run_rebalance_cycle`` with a manual ``execution_port.submit_order``
    call let a production bypass of the execution port pass these tests.  Driving
    ``rebalance_service.run_strategy`` means the production order loop itself
    must reach the guarded port and surface the session refusal.
    """
    from longbridge_platform.application import rebalance_service

    def cycle(*, runtime, config, **_kwargs):
        observed["cycles"].append({"invoked": True})
        observed["cycle_invoked"] = True
        observed["admission_live_session_authorized"] = bool(
            getattr(config, "live_execution_session_authorized", False)
        )
        if after_iso is not None:
            clock.set_et(after_iso)
        opened, _error = real_cloud_run.is_market_open_now(
            calendar_name="NYSE", timezone_name="America/New_York"
        )
        observed["submission_time_market_open"] = opened
        production_runtime = _production_session_guard_runtime(
            execution_port_factory=runtime.execution_port_factory
        )
        # Carry the authorization granted at admission into the production
        # config instead of starting from a fresh, unauthorized default.
        production_config = _production_session_guard_config(
            live_execution_session_authorized=observed[
                "admission_live_session_authorized"
            ]
        )
        observed["production_live_session_authorized"] = bool(
            getattr(production_config, "durable_live_execution_session_authorized", False)
        )
        result = rebalance_service.run_strategy(
            runtime=production_runtime, config=production_config
        )
        observed["session_guard_reason"] = (result.execution or {}).get(
            "session_guard_reason_code"
        )
        observed["cycle_action_done"] = bool(result.action_done)
        return None

    return cycle


class RequestHandlingTests(unittest.TestCase):
    def test_cloud_run_route_contracts_are_registered(self):
        module = load_module()

        self.assertIs(module.app._routes[("/run", ("POST",))], module.handle_trigger)
        self.assertIs(
            module.app._routes[("/backfill", ("POST", "GET"))],
            module.handle_backfill,
        )
        self.assertIs(
            module.app._routes[("/dry-run", ("POST", "GET"))],
            module.handle_dry_run,
        )
        self.assertIs(
            module.app._routes[("/probe", ("POST",))],
            module.handle_probe,
        )
        self.assertIs(
            module.app._routes[("/paper-command-consumer", ("POST",))],
            module.handle_paper_execution_command_consumer,
        )
        self.assertIs(
            module.app._routes[("/reconcile", ("POST",))],
            module.handle_broker_reconciliation,
        )
        self.assertIs(
            module.app._routes[("/account-snapshot", ("GET",))],
            module.handle_account_snapshot,
        )
        self.assertIs(
            module.app._routes[("/v7-paper-application-loaded", ("GET",))],
            module.handle_v7_paper_application_loaded,
        )
        self.assertIs(
            module.app._routes[("/monitor-dispatch", ("POST", "GET"))],
            module.handle_monitor_dispatch,
        )
        self.assertIs(module.app._routes[("/health", ("GET",))], module.health)

    def test_handle_monitor_dispatch_post_dispatches_due_targets(self):
        module = load_module()
        observed = {}
        monkeypatch = unittest.mock.patch.object

        def fake_dispatch(targets):
            observed["targets"] = targets
            return {"ok": True, "dispatches_due": 0}

        with monkeypatch(module, "request_method", lambda: "POST"), \
            monkeypatch(module, "load_monitor_targets", lambda: [{"service_name": "longbridge-quant-sg-service"}]), \
            monkeypatch(module, "dispatch_due_monitors", fake_dispatch):
            body, status, headers = module.handle_monitor_dispatch()

        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertIn('"dispatches_due": 0', body)
        self.assertEqual(observed["targets"][0]["service_name"], "longbridge-quant-sg-service")

    def test_health_route_returns_ok(self):
        module = load_module()

        with module.app.test_request_context("/health", method="GET"):
            body, status = module.health()

        self.assertEqual(status, 200)
        self.assertEqual(body, "OK")

    def test_handle_trigger_runs_strategy(self):
        module = load_module()
        observed = {"called": False}

        def fake_run_strategy():
            observed["called"] = True

        module.run_strategy = fake_run_strategy

        with patch.dict(
            os.environ,
            {
                "STRATEGY_PLUGIN_ALERT_TELEGRAM_BOT_TOKEN": "plugin-token",
                "STRATEGY_PLUGIN_ALERT_TELEGRAM_CHAT_IDS": "plugin-chat",
            },
            clear=False,
        ):
            with module.app.test_request_context("/run", method="POST"):
                body, status = module.handle_trigger()

        self.assertEqual(status, 200)
        self.assertEqual(body, "OK",)
        self.assertTrue(observed["called"])

    def test_handle_trigger_returns_500_when_strategy_reports_failure(self):
        module = load_module()
        module.run_strategy = lambda: False

        with module.app.test_request_context("/run", method="POST"):
            body, status = module.handle_trigger()

        self.assertEqual(status, 500)
        self.assertEqual(body, "Error")

    def test_bound_v7_candidate_blocks_normal_run_even_when_forced(self):
        module = load_module()
        module._v7_application_candidate_bound = lambda: True
        module.build_composer = lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("paused V7 candidate must not build broker runtime")
        )

        self.assertTrue(module.run_strategy(force_run=True, validation_only=False))

    def test_bound_v7_candidate_allows_explicit_validation_only_path(self):
        module = load_module()
        module._v7_application_candidate_bound = lambda: True
        observed = {"built": False}

        class ValidationComposer:
            def build_reporting_adapters(self):
                return types.SimpleNamespace(
                    start_run=lambda: (types.SimpleNamespace(run_id="run-001"), {"status": "pending"}),
                    log_event=lambda *args, **kwargs: None,
                    persist_execution_report=lambda report: None,
                )

            def build_notification_adapters(self, **_kwargs):
                return types.SimpleNamespace(publish_cycle_notification=lambda **_kwargs: None)

            def load_strategy_plugin_signals(self, *_args, **_kwargs):
                return (), None

            def attach_strategy_plugin_report(self, *_args, **_kwargs):
                return None

            def with_prefix(self, message):
                return message

            def build_rebalance_runtime(self, **_kwargs):
                return types.SimpleNamespace()

            def build_rebalance_config(self, **_kwargs):
                return types.SimpleNamespace()

        def build_composer(**_kwargs):
            observed["built"] = True
            return ValidationComposer()

        module.build_composer = build_composer
        module.is_market_open_now = lambda **_kwargs: True
        module.run_rebalance_cycle = lambda **_kwargs: None
        self.assertTrue(module.run_strategy(force_run=True, validation_only=True))
        self.assertTrue(observed["built"])

    def test_bound_v7_validation_error_has_no_notification_or_report_write(self):
        module = load_module()
        module._v7_application_candidate_bound = lambda: True
        observed = {"notifications": 0, "persist": 0}

        class ValidationComposer:
            def build_reporting_adapters(self):
                return types.SimpleNamespace(
                    start_run=lambda: (types.SimpleNamespace(run_id="run-001"), {"status": "pending"}),
                    log_event=lambda *args, **kwargs: None,
                    persist_execution_report=lambda report: observed.__setitem__("persist", observed["persist"] + 1),
                )

            def build_notification_adapters(self, **_kwargs):
                return types.SimpleNamespace(
                    publish_cycle_notification=lambda **_kwargs: observed.__setitem__(
                        "notifications", observed["notifications"] + 1
                    )
                )

            def load_strategy_plugin_signals(self, *_args, **_kwargs):
                return (), None

            def attach_strategy_plugin_report(self, *_args, **_kwargs):
                return None

            def with_prefix(self, message):
                return message

            def build_rebalance_runtime(self, **_kwargs):
                return types.SimpleNamespace()

            def build_rebalance_config(self, **_kwargs):
                return types.SimpleNamespace()

        module.build_composer = lambda **_kwargs: ValidationComposer()
        module.is_market_open_now = lambda **_kwargs: True
        module.run_rebalance_cycle = lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("synthetic validation failure"))

        self.assertFalse(module.run_strategy(force_run=True, validation_only=True))
        self.assertEqual(observed, {"notifications": 0, "persist": 0})

    def test_bound_v7_candidate_blocks_paper_command_consumer(self):
        module = load_module()
        module._v7_application_candidate_bound = lambda: True
        module.build_composer = lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("paused V7 candidate must not build paper consumer")
        )

        self.assertTrue(module.run_paper_execution_command_consumer())

    def test_handle_trigger_runtime_error_fallback_sends_telegram(self):
        module = load_module()
        observed = {"payloads": []}

        class FakeResponse:
            status_code = 200

        def fake_post(_url, *, json, timeout):
            observed["payloads"].append((json, timeout))
            return FakeResponse()

        module.TG_TOKEN = "token-1"
        module.TG_CHAT_ID = "chat-1"
        module.requests.post = fake_post
        module.run_strategy = lambda: (_ for _ in ()).throw(RuntimeError("boom"))

        with module.app.test_request_context("/run", method="POST"):
            body, status = module.handle_trigger()

        self.assertEqual(status, 500)
        self.assertEqual(body, "Error")
        self.assertEqual(len(observed["payloads"]), 1)
        self.assertEqual(observed["payloads"][0][0]["chat_id"], "chat-1")
        self.assertIn("LongBridge strategy run failed", observed["payloads"][0][0]["text"])
        self.assertIn("did not finish successfully", observed["payloads"][0][0]["text"])
        self.assertNotIn("boom", observed["payloads"][0][0]["text"])

    def test_handle_trigger_runtime_error_fallback_uses_chinese_copy(self):
        module = load_module(notify_lang="zh")
        observed = {"payloads": []}

        class FakeResponse:
            status_code = 200

        def fake_post(_url, *, json, timeout):
            observed["payloads"].append((json, timeout))
            return FakeResponse()

        module.TG_TOKEN = "token-1"
        module.TG_CHAT_ID = "chat-1"
        module.requests.post = fake_post
        module.run_strategy = lambda: (_ for _ in ()).throw(RuntimeError("boom"))

        with module.app.test_request_context("/run", method="POST"):
            body, status = module.handle_trigger()

        self.assertEqual(status, 500)
        self.assertEqual(body, "Error")
        text = observed["payloads"][0][0]["text"]
        self.assertIn("LongBridge 策略运行失败", text)
        self.assertIn("运行目标：", text)
        self.assertIn("未正常结束", text)
        self.assertNotIn("boom", text)

    def test_handle_trigger_rejects_get_without_running_strategy(self):
        module = load_module()
        observed = {"called": False}

        def fake_run_strategy():
            observed["called"] = True

        module.run_strategy = fake_run_strategy

        with module.app.test_request_context("/run", method="GET"):
            body, status = module.handle_trigger()

        self.assertEqual(status, 405)
        self.assertEqual(body, "Method Not Allowed")
        self.assertFalse(observed["called"])

    def test_handle_backfill_forces_strategy_run(self):
        module = load_module()
        observed = {"force_run": None, "validation_only": None}
        def fake_run_strategy(*, force_run=False, validation_only=False, validation_label="backfill"):
            observed["force_run"] = force_run
            observed["validation_only"] = validation_only
            observed["validation_label"] = validation_label

        module.run_strategy = fake_run_strategy

        with module.app.test_request_context("/backfill", method="POST"):
            body, status = module.handle_backfill()

        self.assertEqual(status, 200)
        self.assertEqual(body, "OK")
        self.assertTrue(observed["force_run"])
        self.assertTrue(observed["validation_only"])

    def test_paper_backfill_blocks_enabled_writers_before_broker_bootstrap(self):
        from contextlib import redirect_stdout
        import io
        for flag in ("strategy_risk_state_paper_enabled", "durable_execution_command_paper_enabled",
                     "durable_execution_command_live_enabled"):
            with self.subTest(flag=flag):
                module = load_module()
                from longbridge_platform.application.runtime_composer import LongBridgeRuntimeComposer
                calls = []
                class Bootstrap:
                    def __call__(self):
                        calls.append("normal_bootstrap")
                        raise RuntimeError("synthetic stop")

                    def validation_cycle(self):
                        calls.append("validation_bootstrap")
                        raise RuntimeError("synthetic stop")

                report = {"status": "pending"}
                reporting = types.SimpleNamespace(
                    report_gcs_prefix_uri="gs://test/reports", report_base_dir="/synthetic",
                    start_run=lambda: (types.SimpleNamespace(run_id="test"), report),
                    log_event=lambda *_a, **_k: None,
                    persist_execution_report=unittest.mock.Mock(),
                )
                notification = types.SimpleNamespace(
                    notification_port=None, notify_issue=lambda *_: None,
                    post_submit_order=lambda *_: None,
                    publish_cycle_notification=unittest.mock.Mock(),
                )
                store = types.SimpleNamespace(cloud_prefix_uri="gs://test/reports",
                    has_marker=lambda _: False, has_prior_execution_report=lambda **_: False,
                    claim_marker=unittest.mock.Mock(), record_marker=unittest.mock.Mock())
                risk_store, command_store = unittest.mock.Mock(), unittest.mock.Mock()
                config = types.SimpleNamespace(with_prefix=lambda message: message, dry_run_only=True,
                    execution_dedup_enabled=True,
                    execution_state_store=store, strategy_risk_state_store=risk_store,
                    execution_command_store=command_store, **{flag: True})
                with patch.object(module, "ACCOUNT_REGION", "PAPER"), \
                     patch.object(module, "_v7_application_candidate_bound", return_value=False), \
                     patch.object(module, "is_market_open_now", return_value=True), \
                     patch.object(module, "dca_execution_unsupported_reason", return_value=None), \
                     patch.object(module, "attach_terminal_fallback_execution_receipt", return_value=None), \
                     patch.object(LongBridgeRuntimeComposer, "build_reporting_adapters", return_value=reporting), \
                     patch.object(LongBridgeRuntimeComposer, "build_notification_adapters", return_value=notification), \
                     patch.object(LongBridgeRuntimeComposer, "load_strategy_plugin_signals", return_value=((), None)), \
                     patch.object(LongBridgeRuntimeComposer, "attach_strategy_plugin_report", return_value=None), \
                     patch.object(LongBridgeRuntimeComposer, "build_rebalance_config", return_value=config), \
                     redirect_stdout(io.StringIO()), module.app.test_request_context("/backfill", method="POST"):
                    # Replace only bootstrap construction, retaining the actual rebalance cycle.
                    original = module.build_composer
                    def composer(**kwargs):
                        return dataclasses.replace(original(**kwargs), bootstrap_builder=lambda **_: Bootstrap())
                    with patch.object(module, "build_composer", side_effect=composer):
                        self.assertEqual(module.handle_backfill(), ("Error", 500))
                self.assertEqual(calls, [])
                self.assertEqual(report["diagnostics"]["failure_reason"], "validation_side_effect_enabled")
                risk_store.append.assert_not_called()
                command_store.enqueue.assert_not_called()
                store.claim_marker.assert_not_called()
                store.record_marker.assert_not_called()
                reporting.persist_execution_report.assert_not_called()
                notification.publish_cycle_notification.assert_not_called()
                self.assertIsNone(module.validation_cycle_observation.current())

    def test_paper_validation_indicator_failure_restores_scope_without_business_writes(self):
        import io
        from contextlib import nullcontext, redirect_stdout

        module = load_module()
        from longbridge_platform.application import runtime_strategy_adapters
        from longbridge_platform.application.runtime_composer import LongBridgeRuntimeComposer

        observations = []
        def fail_indicators(*_args, **_kwargs):
            observations.append(module.validation_cycle_observation.current())
            raise RuntimeError("synthetic indicator failure")

        reporting = types.SimpleNamespace(
            report_gcs_prefix_uri="gs://test/reports", report_base_dir="/synthetic",
            start_run=lambda: (types.SimpleNamespace(run_id="test"), {"status": "pending"}),
            log_event=lambda *_args, **_kwargs: None,
            persist_execution_report=unittest.mock.Mock(),
        )
        notification = types.SimpleNamespace(
            notification_port=None, notify_issue=unittest.mock.Mock(),
            post_submit_order=unittest.mock.Mock(), publish_cycle_notification=unittest.mock.Mock(),
        )
        store = unittest.mock.Mock(cloud_prefix_uri="gs://test/reports")
        risk_store, command_store = unittest.mock.Mock(), unittest.mock.Mock()
        config = types.SimpleNamespace(
            with_prefix=lambda message: message, dry_run_only=True, execution_dedup_enabled=True,
            execution_state_store=store, strategy_risk_state_store=risk_store,
            execution_command_store=command_store,
        )
        strategy = dataclasses.replace(module.STRATEGY_ADAPTERS, calculate_rotation_indicators_fn=fail_indicators)
        submit = unittest.mock.Mock()
        broker = dataclasses.replace(module.BROKER_ADAPTERS, submit_order_fn=submit)
        original_composer = module.build_composer
        def composer(**kwargs):
            return dataclasses.replace(original_composer(**kwargs), env_reader=lambda *_args: "")

        def finish(report, *, status, **kwargs):
            report["status"] = status
            report["diagnostics"] = kwargs.get("diagnostics")

        output = io.StringIO()
        from contextlib import ExitStack

        with ExitStack() as stack:
            stack.enter_context(patch.object(module, "ACCOUNT_REGION", "PAPER"))
            stack.enter_context(patch.object(module, "STRATEGY_ADAPTERS", strategy))
            stack.enter_context(patch.object(module, "BROKER_ADAPTERS", broker))
            stack.enter_context(patch.object(module, "build_composer", side_effect=composer))
            read_token = stack.enter_context(patch.object(module, "fetch_token_from_secret", return_value="synthetic-token"))
            refresh_token = stack.enter_context(patch.object(module, "refresh_token_if_needed"))
            contexts = stack.enter_context(patch.object(module, "build_contexts", return_value=(object(), object())))
            stack.enter_context(patch.object(runtime_strategy_adapters, "_completed_xnys_session_date", return_value="2026-01-02"))
            stack.enter_context(patch.object(module, "_v7_application_candidate_bound", return_value=False))
            stack.enter_context(patch.object(module, "is_market_open_now", return_value=True))
            stack.enter_context(patch.object(module, "dca_execution_unsupported_reason", return_value=None))
            stack.enter_context(patch.object(module, "finalize_runtime_report", side_effect=finish))
            stack.enter_context(patch.object(module, "attach_terminal_fallback_execution_receipt", return_value=None))
            stack.enter_context(patch.object(module.unified_notifications, "bind_report", side_effect=lambda *_a, **_k: nullcontext()))
            stack.enter_context(patch.object(LongBridgeRuntimeComposer, "build_reporting_adapters", return_value=reporting))
            stack.enter_context(patch.object(LongBridgeRuntimeComposer, "build_notification_adapters", return_value=notification))
            stack.enter_context(patch.object(LongBridgeRuntimeComposer, "load_strategy_plugin_signals", return_value=((), None)))
            stack.enter_context(patch.object(LongBridgeRuntimeComposer, "attach_strategy_plugin_report", return_value=None))
            stack.enter_context(patch.object(LongBridgeRuntimeComposer, "build_rebalance_config", return_value=config))
            stack.enter_context(redirect_stdout(output))
            for path, handler in (("/dry-run", module.handle_dry_run), ("/backfill", module.handle_backfill)):
                with module.app.test_request_context(path, method="POST"):
                    self.assertEqual(handler(), ("Error", 500))
                self.assertIsNone(module.validation_cycle_observation.current())

        self.assertEqual(len(observations), 2)
        self.assertTrue(all(observation is not None for observation in observations))
        self.assertIsNot(observations[0], observations[1])
        self.assertEqual(read_token.call_count, 2)
        self.assertEqual(contexts.call_count, 2)
        refresh_token.assert_not_called()
        submit.assert_not_called()
        self.assertEqual(store.mock_calls, [])
        self.assertEqual(risk_store.mock_calls, [])
        self.assertEqual(command_store.mock_calls, [])
        reporting.persist_execution_report.assert_not_called()
        notification.notify_issue.assert_not_called()
        notification.post_submit_order.assert_not_called()
        notification.publish_cycle_notification.assert_not_called()
        receipts = [json.loads(line) for line in output.getvalue().splitlines() if line.startswith('{"adapter_instrumented"')]
        self.assertEqual(len(receipts), 2)
        for receipt in receipts:
            self.assertTrue(receipt["cycle_entered"])
            self.assertFalse(receipt["cycle_returned"])
            self.assertEqual(receipt["report_status"], "error")
            self.assertEqual(receipt["adapter_submit_attempt_count"], 0)

    def test_backfill_observation_scope_is_paper_only_and_resets(self):
        import io
        from contextlib import redirect_stdout

        module = load_module()
        for region, error in (("PAPER", False), ("PAPER", True), ("HK", False)):
            with self.subTest(region=region, error=error):
                seen = []
                def run(**kwargs):
                    seen.append(module.validation_cycle_observation.current())
                    self.assertTrue(kwargs["validation_only"])
                    if error:
                        raise RuntimeError("private diagnostic")
                    return True
                with patch.object(module, "ACCOUNT_REGION", region), \
                     patch.object(module, "run_strategy", side_effect=run), \
                     patch.object(module, "_notify_runtime_error") as notify, \
                     redirect_stdout(io.StringIO()), module.app.test_request_context("/backfill", method="POST"):
                    self.assertEqual(module.handle_backfill(), ("Error", 500) if error else ("OK", 200))
                self.assertEqual(seen[0] is not None, region == "PAPER")
                if region == "PAPER":
                    notify.assert_not_called()
                self.assertIsNone(module.validation_cycle_observation.current())

    def test_handle_dry_run_forces_strategy_dry_run(self):
        module = load_module()
        observed = {"force_run": None, "validation_only": None}

        def fake_run_strategy(*, force_run=False, validation_only=False, validation_label="backfill"):
            observed["force_run"] = force_run
            observed["validation_only"] = validation_only
            observed["validation_label"] = validation_label

        module.run_strategy = fake_run_strategy

        with module.app.test_request_context("/dry-run", method="POST"):
            body, status = module.handle_dry_run()

        self.assertEqual(status, 200)
        self.assertEqual(body, "Dry Run OK")
        self.assertTrue(observed["force_run"])
        self.assertTrue(observed["validation_only"])
        self.assertEqual(observed["validation_label"], "dry_run")

    def test_paper_dry_run_instruments_real_composed_port_and_stays_silent(self):
        self._assert_paper_validation_instruments_and_stays_silent("/dry-run")

    def test_paper_backfill_instruments_real_composed_port_and_stays_silent(self):
        self._assert_paper_validation_instruments_and_stays_silent("/backfill")

    def test_paper_validation_receipt_counts_guard_refusal_after_close(self):
        self._assert_paper_validation_instruments_and_stays_silent(
            "/dry-run",
            instant=datetime(2026, 12, 7, 16, 0, 5, tzinfo=timezone.utc),
            expected_guard_reason="FUSE_SESSION_BLOCKED",
        )

    def _assert_paper_validation_instruments_and_stays_silent(
        self, path, *, instant=None, expected_guard_reason=None
    ):
        import io
        from contextlib import nullcontext, redirect_stdout

        module = load_module()
        from longbridge_platform.application.runtime_composer import LongBridgeRuntimeComposer
        from longbridge_platform.application.validation_cycle_observation import (
            ValidationSessionGuardRejected,
            ValidationSubmitBlocked,
            current,
        )
        notifications, forwarded = [], []
        frozen_adapters = dataclasses.replace(
            module.BROKER_ADAPTERS,
            clock=lambda: instant or datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc),
        )
        with patch.object(module, "BROKER_ADAPTERS", frozen_adapters):
            original = module.build_composer(dry_run_only_override=True)
        original_submit = original.broker_adapters.submit_order_fn
        report = {"status": "pending", "dry_run": True}
        persist = unittest.mock.Mock()
        reporting = types.SimpleNamespace(
            report_gcs_prefix_uri="gs://test/reports",
            report_base_dir="/synthetic/report-base",
            start_run=lambda: (types.SimpleNamespace(run_id="test-run"), report),
            log_event=lambda *args, **kwargs: None,
            persist_execution_report=persist,
        )
        notification = types.SimpleNamespace(
            notification_port=None,
            notify_issue=lambda *_args: notifications.append("issue"),
            post_submit_order=lambda *_args: notifications.append("post-submit"),
            publish_cycle_notification=lambda **_kwargs: notifications.append("cycle"),
        )

        def cycle(*, runtime, config):
            self.assertIsNotNone(current())
            self.assertEqual(current().report_base_dir, "/synthetic/report-base")
            self.assertEqual(runtime.bootstrap.__name__, "validation_cycle")
            runtime.notify_issue("synthetic", "synthetic")
            intent = types.SimpleNamespace(symbol="TEST", order_type="LO", side="buy", quantity=1, limit_price=1)
            if expected_guard_reason is None:
                with self.assertRaises(ValidationSubmitBlocked):
                    runtime.execution_port_factory(None).submit_order(intent)
            else:
                with self.assertRaises(ValidationSessionGuardRejected) as caught:
                    runtime.execution_port_factory(None).submit_order(intent)
                self.assertEqual(caught.exception.reason, expected_guard_reason)
            return types.SimpleNamespace()

        def finish(payload, *, status, **_kwargs):
            payload["status"] = status

        output = io.StringIO()
        # Freeze the clock for the whole route call, including the fresh
        # composer the route builds.  Patching only around the composer built
        # to capture ``original_submit`` left the guard reading wall-clock time.
        with patch.object(module, "BROKER_ADAPTERS", frozen_adapters), \
             patch.object(module, "ACCOUNT_REGION", "PAPER"), \
             patch.object(module, "_v7_application_candidate_bound", return_value=False), \
             patch.object(module, "is_market_open_now", return_value=True), \
             patch.object(module, "dca_execution_unsupported_reason", return_value=None), \
             patch.object(module, "run_rebalance_cycle", side_effect=cycle), \
             patch.object(module, "submit_order", side_effect=lambda *_args, **_kwargs: forwarded.append(True)), \
             patch.object(module, "_summarize_cycle_result_for_report", return_value={}), \
             patch.object(module, "_build_notification_delivery_log_for_report", return_value={}), \
             patch.object(module, "attach_cycle_execution_receipt", side_effect=lambda payload, _result: payload.update(execution_receipt={})), \
             patch.object(module, "finalize_runtime_report", side_effect=finish), \
             patch.object(module.unified_notifications, "bind_report", side_effect=lambda *_args, **_kwargs: nullcontext()), \
             patch.object(module.unified_notifications, "enabled", return_value=False), \
             patch.object(LongBridgeRuntimeComposer, "build_reporting_adapters", return_value=reporting), \
             patch.object(LongBridgeRuntimeComposer, "build_notification_adapters", return_value=notification), \
             patch.object(LongBridgeRuntimeComposer, "load_strategy_plugin_signals", return_value=((), None)), \
             patch.object(LongBridgeRuntimeComposer, "attach_strategy_plugin_report", return_value=None), \
             patch.object(LongBridgeRuntimeComposer, "build_rebalance_config", return_value=types.SimpleNamespace(
                 execution_state_store=types.SimpleNamespace(cloud_prefix_uri="gs://test/reports"))), \
             redirect_stdout(output), module.app.test_request_context(path, method="POST"):
            handler = module.handle_dry_run if path == "/dry-run" else module.handle_backfill
            self.assertEqual(handler(), ("Dry Run OK" if path == "/dry-run" else "OK", 200))

        receipts = [json.loads(line) for line in output.getvalue().splitlines() if line.startswith('{"adapter_instrumented"')]
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["adapter_submit_attempt_count"], 1)
        self.assertTrue(receipts[0]["cycle_entered"] and receipts[0]["cycle_returned"])
        self.assertTrue(receipts[0]["execution_receipt_present"])
        persist.assert_not_called()
        self.assertEqual(notifications, [])
        self.assertEqual(forwarded, [])
        self.assertIs(module.BROKER_ADAPTERS.submit_order_fn, original_submit)
        self.assertIsNone(current())

    def test_dry_run_exception_resets_scope_and_never_notifies(self):
        import io
        from contextlib import redirect_stdout

        module = load_module()
        output = io.StringIO()
        def fail(**_kwargs):
            raise RuntimeError("private diagnostic")

        with patch.object(module, "ACCOUNT_REGION", "PAPER"), \
             patch.object(module, "run_strategy", side_effect=fail), \
             patch.object(module, "_notify_runtime_error") as notify, \
             redirect_stdout(output), module.app.test_request_context("/dry-run", method="POST"):
            self.assertEqual(module.handle_dry_run(), ("Error", 500))
        notify.assert_not_called()
        self.assertIsNone(module.validation_cycle_observation.current())
        self.assertNotIn("private diagnostic", output.getvalue())

    def test_paper_validation_rejects_mismatched_journal_before_cycle(self):
        self._assert_paper_validation_rejects_mismatched_journal("/dry-run")

    def test_paper_backfill_rejects_mismatched_journal_before_cycle(self):
        self._assert_paper_validation_rejects_mismatched_journal("/backfill")

    def _assert_paper_validation_rejects_mismatched_journal(self, path):
        import io
        from contextlib import redirect_stdout

        module = load_module()
        from longbridge_platform.application.runtime_composer import LongBridgeRuntimeComposer
        report = {"status": "pending", "dry_run": True}
        reporting = types.SimpleNamespace(
            report_gcs_prefix_uri="gs://test/reports",
            start_run=lambda: (types.SimpleNamespace(run_id="test-run"), report),
            log_event=lambda *args, **kwargs: None,
            persist_execution_report=unittest.mock.Mock(),
        )
        notification = types.SimpleNamespace(
            notification_port=None, notify_issue=lambda *_args: None,
            post_submit_order=lambda *_args: None,
            publish_cycle_notification=unittest.mock.Mock(),
        )
        def finish(payload, *, status, **kwargs):
            payload["status"] = status
            payload["diagnostics"] = kwargs.get("diagnostics")

        config = types.SimpleNamespace(
            execution_state_store=types.SimpleNamespace(cloud_prefix_uri="gs://test/other")
        )
        output = io.StringIO()
        with patch.object(module, "ACCOUNT_REGION", "PAPER"), \
             patch.object(module, "_v7_application_candidate_bound", return_value=False), \
             patch.object(module, "is_market_open_now", return_value=True), \
             patch.object(module, "dca_execution_unsupported_reason", return_value=None), \
             patch.object(module, "run_rebalance_cycle") as cycle, \
             patch.object(module, "finalize_runtime_report", side_effect=finish), \
             patch.object(module, "attach_terminal_fallback_execution_receipt", return_value=None), \
             patch.object(LongBridgeRuntimeComposer, "build_reporting_adapters", return_value=reporting), \
             patch.object(LongBridgeRuntimeComposer, "build_notification_adapters", return_value=notification), \
             patch.object(LongBridgeRuntimeComposer, "load_strategy_plugin_signals", return_value=((), None)), \
             patch.object(LongBridgeRuntimeComposer, "attach_strategy_plugin_report", return_value=None), \
             patch.object(LongBridgeRuntimeComposer, "build_rebalance_config", return_value=config), \
             redirect_stdout(output), module.app.test_request_context(path, method="POST"):
            handler = module.handle_dry_run if path == "/dry-run" else module.handle_backfill
            self.assertEqual(handler(), ("Error", 500))
        cycle.assert_not_called()
        reporting.persist_execution_report.assert_not_called()
        notification.publish_cycle_notification.assert_not_called()
        self.assertEqual(report["diagnostics"]["failure_reason"], "validation_journal_unavailable")
        self.assertNotIn("gs://test", output.getvalue())

    def test_paper_validation_cycle_failure_is_silent_and_reports_error(self):
        import io
        from contextlib import nullcontext, redirect_stdout

        module = load_module()
        from longbridge_platform.application.runtime_composer import LongBridgeRuntimeComposer
        sent = []
        report = {"status": "pending", "dry_run": True}
        reporting = types.SimpleNamespace(
            report_gcs_prefix_uri="gs://test/reports",
            start_run=lambda: (types.SimpleNamespace(run_id="test-run"), report),
            log_event=lambda *args, **kwargs: None,
            persist_execution_report=lambda _report: None,
        )
        notification = types.SimpleNamespace(
            notification_port=None,
            notify_issue=lambda *_args: sent.append("issue"),
            post_submit_order=lambda *_args: sent.append("post-submit"),
            publish_cycle_notification=lambda **_kwargs: sent.append("cycle"),
        )
        def finish(payload, *, status, **kwargs):
            payload["status"] = status
            payload["diagnostics"] = kwargs.get("diagnostics")

        output = io.StringIO()
        with patch.object(module, "ACCOUNT_REGION", "PAPER"), \
             patch.object(module, "_v7_application_candidate_bound", return_value=False), \
             patch.object(module, "is_market_open_now", return_value=True), \
             patch.object(module, "dca_execution_unsupported_reason", return_value=None), \
             patch.object(module, "run_rebalance_cycle", side_effect=RuntimeError("private diagnostic")), \
             patch.object(module, "finalize_runtime_report", side_effect=finish), \
             patch.object(module, "attach_terminal_fallback_execution_receipt", return_value=None), \
             patch.object(module.unified_notifications, "bind_report", side_effect=lambda *_args, **_kwargs: nullcontext()), \
             patch.object(module.unified_notifications, "enabled", return_value=False), \
             patch.object(LongBridgeRuntimeComposer, "build_reporting_adapters", return_value=reporting), \
             patch.object(LongBridgeRuntimeComposer, "build_notification_adapters", return_value=notification), \
             patch.object(LongBridgeRuntimeComposer, "load_strategy_plugin_signals", return_value=((), None)), \
             patch.object(LongBridgeRuntimeComposer, "attach_strategy_plugin_report", return_value=None), \
             patch.object(LongBridgeRuntimeComposer, "build_rebalance_config", return_value=types.SimpleNamespace(
                 execution_state_store=types.SimpleNamespace(cloud_prefix_uri="gs://test/reports"))), \
             redirect_stdout(output), module.app.test_request_context("/dry-run", method="POST"):
            self.assertEqual(module.handle_dry_run(), ("Error", 500))
        receipts = [json.loads(line) for line in output.getvalue().splitlines() if line.startswith('{"adapter_instrumented"')]
        self.assertEqual(len(receipts), 1)
        self.assertTrue(receipts[0]["cycle_entered"])
        self.assertFalse(receipts[0]["cycle_returned"])
        self.assertEqual(receipts[0]["report_status"], "error")
        self.assertEqual(report["diagnostics"]["failure_reason"], "unknown")
        self.assertEqual(sent, [])
        self.assertNotIn("private diagnostic", output.getvalue())

    def test_paper_validation_journal_read_failure_is_silent_and_reports_fixed_reason(self):
        import io
        from contextlib import nullcontext, redirect_stdout

        module = load_module()
        from longbridge_platform.application.runtime_composer import LongBridgeRuntimeComposer
        sent = []
        report = {"status": "pending", "dry_run": True}
        reporting = types.SimpleNamespace(
            report_gcs_prefix_uri="gs://test/reports",
            start_run=lambda: (types.SimpleNamespace(run_id="test-run"), report),
            log_event=lambda *args, **kwargs: None,
            persist_execution_report=lambda _report: None,
        )
        notification = types.SimpleNamespace(
            notification_port=None,
            notify_issue=lambda *_args: sent.append("issue"),
            post_submit_order=lambda *_args: sent.append("post-submit"),
            publish_cycle_notification=lambda **_kwargs: sent.append("cycle"),
        )
        def finish(payload, *, status, **kwargs):
            payload["status"] = status
            payload["diagnostics"] = kwargs.get("diagnostics")

        output = io.StringIO()
        with patch.object(module, "ACCOUNT_REGION", "PAPER"), \
             patch.object(module, "_v7_application_candidate_bound", return_value=False), \
             patch.object(module, "is_market_open_now", return_value=True), \
             patch.object(module, "dca_execution_unsupported_reason", return_value=None), \
             patch.object(module, "run_rebalance_cycle", side_effect=RuntimeError("validation_journal_read_failed")), \
             patch.object(module, "finalize_runtime_report", side_effect=finish), \
             patch.object(module, "attach_terminal_fallback_execution_receipt", return_value=None), \
             patch.object(module.unified_notifications, "bind_report", side_effect=lambda *_args, **_kwargs: nullcontext()), \
             patch.object(module.unified_notifications, "enabled", return_value=False), \
             patch.object(LongBridgeRuntimeComposer, "build_reporting_adapters", return_value=reporting), \
             patch.object(LongBridgeRuntimeComposer, "build_notification_adapters", return_value=notification), \
             patch.object(LongBridgeRuntimeComposer, "load_strategy_plugin_signals", return_value=((), None)), \
             patch.object(LongBridgeRuntimeComposer, "attach_strategy_plugin_report", return_value=None), \
             patch.object(LongBridgeRuntimeComposer, "build_rebalance_config", return_value=types.SimpleNamespace(
                 execution_state_store=types.SimpleNamespace(cloud_prefix_uri="gs://test/reports"))), \
             redirect_stdout(output), module.app.test_request_context("/dry-run", method="POST"):
            self.assertEqual(module.handle_dry_run(), ("Error", 500))
        receipts = [json.loads(line) for line in output.getvalue().splitlines() if line.startswith('{"adapter_instrumented"')]
        self.assertEqual(len(receipts), 1)
        self.assertTrue(receipts[0]["cycle_entered"])
        self.assertFalse(receipts[0]["cycle_returned"])
        self.assertEqual(receipts[0]["report_status"], "error")
        self.assertEqual(report["diagnostics"]["failure_reason"], "validation_journal_read_failed")
        self.assertEqual(sent, [])
        self.assertNotIn("private diagnostic", output.getvalue())

    def test_paper_dry_run_logging_failure_preserves_route_result(self):
        module = load_module()
        with patch.object(module, "ACCOUNT_REGION", "PAPER"), \
             patch.object(module, "run_strategy", return_value=True), \
             patch.object(module.validation_cycle_observation.json, "dumps", side_effect=OSError("sink")), \
             module.app.test_request_context("/dry-run", method="POST"):
            self.assertEqual(module.handle_dry_run(), ("Dry Run OK", 200))
        self.assertIsNone(module.validation_cycle_observation.current())

    def test_run_and_non_paper_dry_run_do_not_enter_observation_scope(self):
        module = load_module()
        seen = []
        module.run_strategy = lambda **_kwargs: seen.append(module.validation_cycle_observation.current())
        with patch.object(module, "ACCOUNT_REGION", "HK"):
            with module.app.test_request_context("/dry-run", method="POST"):
                self.assertEqual(module.handle_dry_run(), ("Dry Run OK", 200))
        with patch.object(module, "ACCOUNT_REGION", "PAPER"):
            with module.app.test_request_context("/run", method="POST"):
                self.assertEqual(module.handle_trigger(), ("OK", 200))
        self.assertEqual(seen, [None, None])

    def test_paper_command_consumer_rejects_any_non_paper_runtime_before_building_composer(self):
        module = load_module()
        module.build_composer = lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("unsafe runtime must fail before building broker contexts")
        )

        with self.assertRaisesRegex(RuntimeError, "execution_mode=paper"):
            module.run_paper_execution_command_consumer()

    def test_paper_command_consumer_uses_read_only_contexts_without_an_execution_port(self):
        module = load_module()
        observed = {"events": []}
        module.RUNTIME_SETTINGS = types.SimpleNamespace(
            dry_run_only=True,
            runtime_target=build_runtime_target(
                platform_id="longbridge",
                strategy_profile="soxl_soxx_trend_income",
                dry_run_only=True,
                deployment_selector="paper-command-verify",
                account_scope="paper-command-verify",
                service_name="longbridge-quant-paper-command-verify-service",
            ),
        )

        class FakePortfolioPort:
            def get_portfolio_snapshot(self):
                observed["portfolio_read"] = True
                return "portfolio-snapshot"

        class FakeBrokerAdapters:
            def build_portfolio_port(self, quote_context, trade_context):
                observed["contexts"] = (quote_context, trade_context)
                return FakePortfolioPort()

            def build_market_data_port(self, quote_context):
                observed["market_data_context"] = quote_context
                return "market-data-port"

        class FakeComposer:
            broker_adapters = FakeBrokerAdapters()

            def build_rebalance_config(self):
                return types.SimpleNamespace(
                    execution_command_store="command-store",
                    runtime_release_receipt={"attestation_state": "self_attested"},
                    expected_strategy_release={"release_id": "release-1"},
                    execution_state_account_scope="paper-command-verify",
                    strategy_profile=module.STRATEGY_PROFILE,
                )

            def build_reporting_adapters(self):
                return types.SimpleNamespace(
                    start_run=lambda: (types.SimpleNamespace(run_id="run-001"), {"status": "pending"}),
                    log_event=lambda _context, event, **fields: observed["events"].append((event, fields)),
                    persist_execution_report=lambda report: observed.setdefault("report", dict(report)) or "/tmp/report.json",
                )

            def build_read_only_broker_contexts(self):
                observed["read_only_contexts_called"] = True
                return "quote-context", "trade-context"

        def fake_consume(**kwargs):
            observed["consumer"] = kwargs
            return {"status": "ok", "commands": []}

        module.build_composer = lambda **_kwargs: FakeComposer()
        module.resolve_paper_execution_command_consumer_enabled = lambda **_kwargs: True
        module.consume_due_paper_execution_commands = fake_consume
        module.finalize_runtime_report = lambda report, **kwargs: report.update(kwargs)
        module._paper_command_consumer_session_date = lambda: "2026-08-25"

        with module.app.test_request_context("/paper-command-consumer", method="POST"):
            body, status = module.handle_paper_execution_command_consumer()

        self.assertEqual(status, 200)
        self.assertEqual(body, "Paper command consumer OK")
        self.assertTrue(observed["read_only_contexts_called"])
        self.assertTrue(observed["portfolio_read"])
        self.assertEqual(observed["contexts"], ("quote-context", "trade-context"))
        self.assertEqual(observed["market_data_context"], "quote-context")
        self.assertEqual(observed["consumer"]["store"], "command-store")
        self.assertEqual(observed["consumer"]["portfolio"], "portfolio-snapshot")
        self.assertEqual(observed["consumer"]["market_data_port"], "market-data-port")
        self.assertEqual(
            observed["consumer"]["expected_command_binding"],
            {
                "platform": "longbridge",
                "account_scope": "paper-command-verify",
                "strategy_profile": module.STRATEGY_PROFILE,
            },
        )

    def test_broker_reconciliation_is_disabled_before_building_contexts(self):
        module = load_module()
        module.build_composer = lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("disabled reconciliation must not build broker contexts")
        )

        with patch.dict(
            os.environ,
            {"LONGBRIDGE_BROKER_RECONCILIATION_ENABLED": ""},
            clear=False,
        ):
            with module.app.test_request_context("/reconcile", method="POST"):
                body, status, _headers = module.handle_broker_reconciliation()

        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body)["reason"], "broker_reconciliation_disabled")

    def test_account_snapshot_get_is_no_store_json_and_does_not_use_runtime_fallback(self):
        module = load_module()
        module.run_account_snapshot = lambda: ({"status": "partial", "no_order": True}, 200)
        module._route_with_runtime_error_fallback = lambda *_args, **_kwargs: self.fail(
            "account snapshot must not use the notifying runtime fallback"
        )

        with module.app.test_request_context("/account-snapshot", method="GET"):
            body, status, headers = module.handle_account_snapshot()

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"status": "partial", "no_order": True})
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(headers["Cache-Control"], "no-store")

    def test_account_snapshot_main_path_builds_only_read_only_contexts(self):
        module = load_module()
        from longbridge_platform.application import broker_reconciliation as reconciliation_module

        observed = {"metadata_reads": 0}
        version_name = "projects/snapshot-project/secrets/longport-token-hk/versions/4"

        def collect(
            quote_context,
            trade_context,
            *,
            account_scope,
            now,
            include_broker_balances,
            allow_unauthorized_trade_history=False,
        ):
            observed["collector"] = (quote_context, trade_context, account_scope, now)
            observed["include_broker_balances"] = include_broker_balances
            return reconciliation_module.LongBridgeReconciliationObservations(
                account_scope={"configured_scope": account_scope, "account_channels": ["cash"]},
                account_identity_match=False,
                positions=(),
                cash=(
                    {
                        "cash_infos": [
                            {
                                "currency": "HKD",
                                "available_cash": "1",
                                "frozen_cash": "0",
                                "settling_cash": "0",
                            }
                        ]
                    },
                ),
                open_orders=(),
                recent_executions=(),
                positions_complete=True,
                cash_complete=True,
                open_orders_complete=False,
                recent_executions_complete=False,
                broker_reported_balances=({"currency": "HKD", "net_assets": "2", "total_cash": "1"},),
            )

        def forbidden(*_args, **_kwargs):
            self.fail("normal runtime side effect was called")

        def read_metadata(project_id, secret_name):
            observed["metadata_reads"] += 1
            observed["metadata_request"] = (project_id, secret_name)
            if observed["metadata_reads"] > 1:
                return types.SimpleNamespace(value="rotated-token", version_name=version_name + "9")
            return types.SimpleNamespace(value="snapshot-token", version_name=version_name)

        module.PROJECT_ID = "snapshot-project"
        module.READ_ONLY_BROKER_RECONCILIATION_COLLECTOR = collect
        module.fetch_token_from_secret = forbidden
        module.fetch_account_snapshot_token_with_metadata = read_metadata
        module.build_contexts = lambda app_key, app_secret, token: (
            observed.update(
                read_only_contexts=True,
                context_credentials=(app_key, app_secret, token),
            )
            or ("quote-context", "trade-context")
        )
        module.refresh_token_if_needed = forbidden
        module.run_rebalance_cycle = forbidden
        module.submit_order = forbidden
        module._notify_runtime_error = forbidden
        module.persist_runtime_report = forbidden

        with patch.dict(
            os.environ,
            {
                "LONGBRIDGE_ACCOUNT_SNAPSHOT_ENABLED": "true",
                "LONGPORT_APP_KEY": "app-key",
                "LONGPORT_APP_SECRET": "app-secret",
                "K_SERVICE": "lb-service",
                "K_REVISION": "lb-service-00001",
                "CLOUD_RUN_REGION": "asia-east1",
            },
            clear=False,
        ):
            with module.app.test_request_context("/account-snapshot", method="GET"):
                body, status, headers = module.handle_account_snapshot()

        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(payload["cash"][0]["currency"], "HKD")
        self.assertEqual(payload["cash"][0]["available_cash"], "1")
        self.assertEqual(payload["broker_reported_balances"][0]["net_assets"], "2")
        self.assertTrue(observed["include_broker_balances"])
        self.assertTrue(payload["no_order"])
        self.assertFalse(payload["live_authority_granted"])
        self.assertIs(payload["snapshot_atomic"], False)
        self.assertTrue(payload["observed_started_at"])
        self.assertTrue(payload["observed_finished_at"])
        self.assertTrue(observed["read_only_contexts"])
        self.assertEqual(observed["context_credentials"], ("app-key", "app-secret", "snapshot-token"))
        self.assertEqual(observed["metadata_reads"], 1)
        self.assertEqual(observed["metadata_request"], ("snapshot-project", "longport-token-hk"))
        self.assertEqual(observed["collector"][:3], ("quote-context", "trade-context", "HK"))
        self.assertEqual(
            payload["source_binding"],
            reconciliation_module.build_account_snapshot_source_binding(
                version_name=version_name,
                project_id="snapshot-project",
                service="lb-service",
                revision="lb-service-00001",
                account_scope="HK",
                region="asia-east1",
            ),
        )
        self.assertNotIn(version_name, body)
        self.assertNotIn("snapshot-token", body)
        self.assertNotIn("longport-token-hk", body)

    def test_account_snapshot_endpoint_stays_unbound_without_deployment_revision(self):
        module = load_module()
        from longbridge_platform.application import broker_reconciliation as reconciliation_module

        observed = {"metadata_reads": 0}

        def collect(
            quote_context,
            trade_context,
            *,
            account_scope,
            now,
            include_broker_balances,
            allow_unauthorized_trade_history=False,
        ):
            return reconciliation_module.LongBridgeReconciliationObservations(
                account_scope={"configured_scope": account_scope, "account_channels": ["cash"]},
                account_identity_match=False,
                positions=(),
                cash=(
                    {
                        "cash_infos": [
                            {
                                "currency": "USD",
                                "available_cash": "3",
                                "frozen_cash": "0",
                                "settling_cash": "0",
                            }
                        ]
                    },
                ),
                open_orders=(),
                recent_executions=(),
                positions_complete=True,
                cash_complete=True,
                open_orders_complete=False,
                recent_executions_complete=False,
                broker_reported_balances=({"currency": "USD", "net_assets": "3", "total_cash": "3"},),
            )

        def read_metadata(_project_id, _secret_name):
            observed["metadata_reads"] += 1
            return types.SimpleNamespace(
                value="snapshot-token",
                version_name="projects/snapshot-project/secrets/longport-token-hk/versions/4",
            )

        module.PROJECT_ID = "snapshot-project"
        module.READ_ONLY_BROKER_RECONCILIATION_COLLECTOR = collect
        module.fetch_token_from_secret = lambda *_args, **_kwargs: self.fail("must not read latest")
        module.fetch_account_snapshot_token_with_metadata = read_metadata
        module.build_contexts = lambda _app_key, _app_secret, token: ("quote", token)
        module.refresh_token_if_needed = lambda *_args, **_kwargs: self.fail("must not refresh")

        env = {
            "LONGBRIDGE_ACCOUNT_SNAPSHOT_ENABLED": "true",
            "LONGPORT_APP_KEY": "app-key",
            "LONGPORT_APP_SECRET": "app-secret",
            "K_SERVICE": "lb-service",
            "K_REVISION": "",
        }
        with patch.dict(os.environ, env, clear=False):
            os.environ.pop("CLOUD_RUN_REGION", None)
            os.environ.pop("GOOGLE_CLOUD_REGION", None)
            with module.app.test_request_context("/account-snapshot", method="GET"):
                body, status, _headers = module.handle_account_snapshot()

        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(observed["metadata_reads"], 1)
        self.assertEqual(payload["cash"][0]["available_cash"], "3")
        self.assertEqual(
            payload["source_binding"],
            {"kind": "deployment_scope_token_version", "status": "unavailable", "id": None},
        )
        self.assertNotIn("snapshot-token", body)
        self.assertNotIn("longport-token-hk", body)

    def test_disabled_account_snapshot_does_not_read_a_secret(self):
        module = load_module()
        module.fetch_account_snapshot_token_with_metadata = lambda *_args, **_kwargs: self.fail(
            "disabled snapshot must not read a token"
        )
        module.fetch_token_from_secret = lambda *_args, **_kwargs: self.fail(
            "disabled snapshot must not read latest"
        )
        module.build_composer = lambda **_kwargs: self.fail("disabled snapshot must not build contexts")

        with patch.dict(os.environ, {"LONGBRIDGE_ACCOUNT_SNAPSHOT_ENABLED": ""}, clear=False):
            with module.app.test_request_context("/account-snapshot", method="GET"):
                body, status, headers = module.handle_account_snapshot()

        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body)["reason"], "account_snapshot_disabled")
        self.assertEqual(headers["Cache-Control"], "no-store")

    def test_account_snapshot_secret_failure_is_redacted_and_not_retried(self):
        module = load_module()
        observed = {"latest_reads": 0, "metadata_reads": 0}

        def read_metadata(project_id, secret_name):
            observed["metadata_reads"] += 1
            raise RuntimeError(f"projects/{project_id}/secrets/{secret_name} token=raw-token-value")

        def read_latest(*_args, **_kwargs):
            observed["latest_reads"] += 1
            return "other-token"

        module.fetch_account_snapshot_token_with_metadata = read_metadata
        module.fetch_token_from_secret = read_latest
        module.refresh_token_if_needed = lambda *_args, **_kwargs: self.fail("must not refresh")

        with patch.dict(os.environ, {"LONGBRIDGE_ACCOUNT_SNAPSHOT_ENABLED": "true"}, clear=False):
            with module.app.test_request_context("/account-snapshot", method="GET"):
                body, status, _headers = module.handle_account_snapshot()

        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body), {"status": "blocked", "reason": "account_snapshot_collection_failed"})
        self.assertEqual(observed["metadata_reads"], 1)
        self.assertEqual(observed["latest_reads"], 0)
        self.assertNotIn("raw-token-value", body)
        self.assertNotIn("longport-token-hk", body)
        self.assertNotIn("secrets/", body)

    def test_account_snapshot_without_metadata_reads_configured_store_once(self):
        module = load_module()
        from longbridge_platform.application import broker_reconciliation as reconciliation_module

        observed = {"store_reads": 0, "secret_reads": 0}

        class Store:
            def get_secret(self, secret_name, *, project_id=None):
                observed["secret_reads"] += 1
                observed["secret_request"] = (secret_name, project_id)
                return "snapshot-token"

        def get_store():
            observed["store_reads"] += 1
            return Store()

        def collect(
            quote_context,
            trade_context,
            *,
            account_scope,
            now,
            include_broker_balances,
            allow_unauthorized_trade_history=False,
        ):
            return reconciliation_module.LongBridgeReconciliationObservations(
                account_scope={"configured_scope": account_scope, "account_channels": ["cash"]},
                account_identity_match=False,
                positions=(),
                cash=(
                    {
                        "cash_infos": [
                            {
                                "currency": "HKD",
                                "available_cash": "1",
                                "frozen_cash": "0",
                                "settling_cash": "0",
                            }
                        ]
                    },
                ),
                open_orders=(),
                recent_executions=(),
                positions_complete=True,
                cash_complete=True,
                open_orders_complete=False,
                recent_executions_complete=False,
                broker_reported_balances=({"currency": "HKD", "net_assets": "2", "total_cash": "1"},),
            )

        module.PROJECT_ID = "snapshot-project"
        module.READ_ONLY_BROKER_RECONCILIATION_COLLECTOR = collect
        module.fetch_token_from_secret = lambda *_args, **_kwargs: self.fail("must not use latest fetch")
        module.build_contexts = lambda app_key, app_secret, token: (
            observed.update(context_token=token) or ("quote", "trade")
        )
        module.refresh_token_if_needed = lambda *_args, **_kwargs: self.fail("must not refresh")

        with patch("quant_platform_kit.cloud.get_secret_store", get_store), patch.dict(
            os.environ,
            {
                "LONGBRIDGE_ACCOUNT_SNAPSHOT_ENABLED": "true",
                "LONGPORT_APP_KEY": "app-key",
                "LONGPORT_APP_SECRET": "app-secret",
                "K_SERVICE": "lb-service",
                "K_REVISION": "lb-service-00001",
            },
            clear=False,
        ):
            with module.app.test_request_context("/account-snapshot", method="GET"):
                body, status, _headers = module.handle_account_snapshot()

        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(observed["store_reads"], 1)
        self.assertEqual(observed["secret_reads"], 1)
        self.assertEqual(observed["secret_request"], ("longport-token-hk", "snapshot-project"))
        self.assertEqual(observed["context_token"], "snapshot-token")
        self.assertEqual(payload["cash"][0]["available_cash"], "1")
        self.assertEqual(
            payload["source_binding"],
            {"kind": "deployment_scope_token_version", "status": "unavailable", "id": None},
        )
        self.assertNotIn("snapshot-token", body)

    def test_account_snapshot_metadata_failure_does_not_fall_back(self):
        module = load_module()
        observed = {"metadata_reads": 0, "secret_reads": 0}

        class Store:
            def get_secret(self, secret_name, *, project_id=None):
                observed["secret_reads"] += 1
                return "fallback-token"

            def get_secret_with_metadata(self, secret_name, *, project_id=None):
                observed["metadata_reads"] += 1
                raise RuntimeError(f"projects/{project_id}/secrets/{secret_name} token=raw-token-value")

        module.fetch_token_from_secret = lambda *_args, **_kwargs: self.fail("must not use latest fetch")
        with patch("quant_platform_kit.cloud.get_secret_store", lambda: Store()), patch.dict(
            os.environ, {"LONGBRIDGE_ACCOUNT_SNAPSHOT_ENABLED": "true"}, clear=False
        ):
            with module.app.test_request_context("/account-snapshot", method="GET"):
                body, status, _headers = module.handle_account_snapshot()

        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body), {"status": "blocked", "reason": "account_snapshot_collection_failed"})
        self.assertEqual(observed["metadata_reads"], 1)
        self.assertEqual(observed["secret_reads"], 0)
        self.assertNotIn("fallback-token", body)
        self.assertNotIn("raw-token-value", body)
        self.assertNotIn("longport-token-hk", body)

    def test_broker_reconciliation_all_scopes_require_a_collector_before_contexts(self):
        module = load_module()
        module.READ_ONLY_BROKER_RECONCILIATION_COLLECTOR = None
        module.build_composer = lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("missing collector must fail before broker contexts")
        )

        with patch.dict(
            os.environ,
            {"LONGBRIDGE_BROKER_RECONCILIATION_ENABLED": "true"},
            clear=False,
        ):
            for account_region in ("PAPER", "HK", "SG"):
                module.RUNTIME_SETTINGS = types.SimpleNamespace(account_region=account_region)
                with self.subTest(account_region=account_region):
                    with module.app.test_request_context("/reconcile", method="POST"):
                        body, status, _headers = module.handle_broker_reconciliation()
                    self.assertEqual(status, 503)
                    self.assertEqual(
                        json.loads(body)["reason"],
                        "broker_reconciliation_collector_unavailable",
                    )

    def test_broker_reconciliation_uses_only_read_only_context_builder(self):
        module = load_module()
        from longbridge_platform.application import broker_reconciliation as reconciliation_module

        observed = {}

        class FakeComposer:
            def build_read_only_broker_contexts(self):
                observed["read_only_contexts_called"] = True
                return "quote-context", "trade-context"

        module.RUNTIME_SETTINGS = types.SimpleNamespace(
            account_region="PAPER",
            runtime_target=types.SimpleNamespace(
                platform_id="longbridge",
                strategy_profile=module.STRATEGY_PROFILE,
                account_scope="PAPER",
                live_continuity=types.SimpleNamespace(
                    state="RECONCILE_ONLY",
                    baseline_id="longbridge-paper-baseline",
                    baseline_target_sha256="2" * 64,
                ),
            ),
        )
        module.fetch_account_snapshot_token_with_metadata = lambda *_args, **_kwargs: self.fail(
            "reconciliation must not read snapshot token metadata"
        )
        module.build_composer = lambda **_kwargs: FakeComposer()
        observations = reconciliation_module.LongBridgeReconciliationObservations(
            account_scope={"configured_scope": "PAPER", "account_channels": ["cash"]},
            account_identity_match=False,
            positions=(),
            cash=(),
            open_orders=(),
            recent_executions=(),
            positions_complete=True,
            cash_complete=True,
            open_orders_complete=False,
            recent_executions_complete=True,
        )

        class MarkerStore:
            def calculate_recent_ledger_digest(self, **_kwargs):
                return "7" * 64, 0

        module.READ_ONLY_BROKER_RECONCILIATION_COLLECTOR = (
            lambda quote_context, trade_context, *, account_scope: (
                observed.update(
                    contexts=(quote_context, trade_context),
                    account_scope=account_scope,
                )
                or observations
            )
        )

        with patch.object(
            reconciliation_module,
            "build_execution_marker_store_from_env",
            lambda **_kwargs: MarkerStore(),
        ), patch.dict(
            os.environ, {"LONGBRIDGE_BROKER_RECONCILIATION_ENABLED": "true"}, clear=False
        ):
            with module.app.test_request_context("/reconcile", method="POST"):
                body, status, _headers = module.handle_broker_reconciliation()

        self.assertEqual(status, 200)
        self.assertEqual(
            json.loads(body)["schema_version"], "longbridge_reconciliation_candidate.v1"
        )
        self.assertTrue(observed["read_only_contexts_called"])
        self.assertEqual(observed["contexts"], ("quote-context", "trade-context"))
        self.assertEqual(observed["account_scope"], "PAPER")

    def test_handle_probe_checks_account_snapshot_without_success_notification(self):
        module = load_module()
        observed = {"override": None, "events": [], "notifications": []}
        snapshot = types.SimpleNamespace(
            buying_power=123.0,
            total_equity=456.0,
            positions=(types.SimpleNamespace(symbol="SOXL"),),
        )

        class FakePortfolioPort:
            def get_portfolio_snapshot(self):
                observed["snapshot_called"] = True
                return snapshot

        class FakeRuntime:
            def __init__(self):
                self.bootstrap = lambda: ("quote-context", "trade-context", {"trend": "ok"})
                self.portfolio_port_factory = lambda quote_context, trade_context: FakePortfolioPort()

        class FakeComposer:
            def build_reporting_adapters(self):
                return types.SimpleNamespace(
                    start_run=lambda: (types.SimpleNamespace(run_id="run-001"), {"status": "pending"}),
                    log_event=lambda context, event, **fields: observed["events"].append((event, fields)),
                    persist_execution_report=lambda report: observed.setdefault("report", dict(report)) or "/tmp/report.json",
                )

            def build_rebalance_runtime(self, *, silent_cycle_notifications=False):
                observed["silent_cycle_notifications"] = silent_cycle_notifications
                return FakeRuntime()

            def build_notification_adapters(self):
                raise AssertionError("probe success should stay silent")

            def load_strategy_plugin_signals(self, *_args, **_kwargs):
                raise AssertionError("health probe should not load strategy plugins")

            def attach_strategy_plugin_report(self, *_args, **_kwargs):
                raise AssertionError("health probe should not attach strategy plugin reports")

        module.build_composer = lambda *, dry_run_only_override=None: observed.__setitem__("override", dry_run_only_override) or FakeComposer()

        with module.app.test_request_context("/probe", method="POST"):
            body, status = module.handle_probe()

        self.assertEqual(status, 200)
        self.assertEqual(body, "Probe OK")
        self.assertTrue(observed["override"])
        self.assertTrue(observed["silent_cycle_notifications"])
        self.assertTrue(observed["snapshot_called"])
        self.assertEqual(
            [event for event, _fields in observed["events"]],
            ["health_probe_received", "health_probe_completed"],
        )
        self.assertEqual(observed["report"]["status"], "ok")
        self.assertEqual(observed["report"]["summary"]["buying_power"], 123.0)
        self.assertEqual(observed["report"]["summary"]["total_equity"], 456.0)
        self.assertEqual(observed["report"]["summary"]["positions_count"], 1)

    def test_probe_archives_real_portfolio_balance_once_with_bound_source(self):
        from longbridge_platform.application.broker_reconciliation import build_account_snapshot_source_binding
        from longbridge_platform.application.account_snapshot import cycle_history_observation
        from longbridge_platform.application.runtime_bootstrap_adapters import LongBridgeRuntimeBootstrap
        from longbridge_platform.application.runtime_composer import LongBridgeRuntimeComposer
        from scripts import record_daily_account_snapshot as history

        module = load_module()
        events, orders, balance_calls, uploads, parsed_objects, context_tokens = [], [], [], [], [], []
        stock_calls = []
        response = [types.SimpleNamespace(
            currency="USD", net_assets="100.25", total_cash="80",
            cash_infos=[
                types.SimpleNamespace(currency="USD", available_cash="50", frozen_cash="0", settling_cash="0"),
                types.SimpleNamespace(currency="HKD", available_cash="25", frozen_cash="0", settling_cash="0"),
            ],
        )]

        class TradeContext:
            def account_balance(self, **kwargs):
                balance_calls.append(kwargs)
                return response

            def stock_positions(self):
                stock_calls.append(1)
                return types.SimpleNamespace(channels=[])

        trade_context = TradeContext()
        quote_context = types.SimpleNamespace(quote=lambda _symbols: [])

        class FakeBlob:
            def upload_from_string(self, body, *, content_type, if_generation_match, timeout, retry):
                uploads.append((json.loads(body), content_type, if_generation_match, timeout, retry))

        store = types.SimpleNamespace(
            client=types.SimpleNamespace(bucket=lambda _name: types.SimpleNamespace(blob=lambda _name: FakeBlob())),
            _parse_uri=lambda uri: parsed_objects.append(("generic-history-bucket", uri.removeprefix("gs://generic-history-bucket/"))) or parsed_objects[-1],
        )
        module.fetch_account_snapshot_token_with_metadata = lambda project, secret: types.SimpleNamespace(
            value="opaque-token", version_name="projects/generic-project/secrets/generic-token/versions/7"
        )
        env_values = {"K_SERVICE": "generic-service", "K_REVISION": "revision-synthetic"}
        bootstrap = LongBridgeRuntimeBootstrap(
            project_id="generic-project", secret_name="generic-token", token_refresh_threshold_days=0,
            fetch_token_from_secret_fn=lambda *_args: self.fail("snapshot must use token metadata"),
            refresh_token_if_needed_fn=lambda *_args, **_kwargs: self.fail("snapshot must not refresh"),
            build_contexts_fn=lambda _key, _secret, token: (context_tokens.append(token), (quote_context, trade_context))[1],
            calculate_strategy_indicators_fn=lambda _quote: {},
            env_reader=lambda key, default="": env_values.get(key, default),
        )
        composer_stub = types.SimpleNamespace(
            project_id="generic-project", secret_name="generic-token", token_refresh_threshold_days=0,
            fetch_token_with_metadata_fn=module.fetch_account_snapshot_token_with_metadata,
            fetch_token_from_secret_fn=lambda *_args: self.fail("snapshot must use token metadata"),
            refresh_token_if_needed_fn=lambda *_args, **_kwargs: self.fail("snapshot must not refresh"),
            build_contexts_fn=lambda _key, _secret, token: (context_tokens.append(token), (quote_context, trade_context))[1],
            bootstrap_builder=lambda **_kwargs: bootstrap,
            account_region="HK", env_reader=lambda key, default="": env_values.get(key, default),
        )
        composer_stub._build_order_free_bootstrap = lambda: bootstrap

        class FakeComposer:
            project_id = "generic-project"
            strategy_adapters = types.SimpleNamespace(calculate_strategy_indicators=lambda _quote: {})

            def build_reporting_adapters(self):
                return types.SimpleNamespace(
                    start_run=lambda: (types.SimpleNamespace(run_id="synthetic"), {"status": "pending"}),
                    log_event=lambda _ctx, event, **fields: events.append((event, fields)),
                    persist_execution_report=lambda _report: "synthetic-report",
                )

            def build_rebalance_runtime(self, **_kwargs):
                def build_portfolio(_quote, trade):
                    class Portfolio:
                        def get_portfolio_snapshot(self):
                            return module.fetch_strategy_account_state(quote_context, trade, []) | {
                                "buying_power": 50, "total_equity": 100, "positions": (),
                            }
                    return Portfolio()
                return types.SimpleNamespace(portfolio_port_factory=build_portfolio)

            def build_account_snapshot_broker_contexts(self):
                return LongBridgeRuntimeComposer.build_account_snapshot_broker_contexts(composer_stub)

            def build_notification_adapters(self):
                raise AssertionError("successful probe must stay silent")

        module.build_composer = lambda **_kwargs: FakeComposer()
        expected_binding = build_account_snapshot_source_binding(
            version_name="projects/generic-project/secrets/generic-token/versions/7",
            project_id="generic-project", service="generic-service", revision="revision-synthetic",
            account_scope="HK",
        )
        with patch.dict(os.environ, {
            "ACCOUNT_HISTORY_RECORDING_ENABLED": "true",
            "ACCOUNT_HISTORY_EXPECTED_SCOPE": "HK", "ACCOUNT_HISTORY_TARGET_ID": "hk",
            "ACCOUNT_HISTORY_GCS_PREFIX": "gs://generic-history-bucket/longbridge/account_snapshots",
            "GOOGLE_CLOUD_PROJECT": "generic-project", "K_REVISION": "revision-synthetic",
        }, clear=False), patch.object(module, "_open_account_history_store", lambda _project: store), patch.object(module, "submit_order", side_effect=lambda *args, **kwargs: orders.append((args, kwargs))):
            with module.app.test_request_context("/probe", method="POST"):
                result = module.run_probe()

        self.assertEqual(result, ("Probe OK", 200))
        self.assertEqual(balance_calls, [{"currency": "USD"}])
        self.assertEqual(stock_calls, [1])
        self.assertEqual(context_tokens, ["opaque-token"])
        self.assertEqual(len(uploads), 1)
        payload, content_type, generation, timeout, retry = uploads[0]
        self.assertEqual(payload["source_binding"], expected_binding)
        self.assertEqual(payload["broker_reported_balances"], [{"currency": "USD", "net_assets": "100.25", "total_cash": "80"}])
        self.assertEqual({row["currency"] for row in payload["cash"]}, {"USD", "HKD"})
        self.assertEqual(payload["broker_reported_positions"], [])
        self.assertIs(payload["broker_reported_positions_complete"], True)
        started = datetime.fromisoformat(payload["observed_started_at"])
        finished = datetime.fromisoformat(payload["observed_finished_at"])
        self.assertIsNotNone(started.utcoffset())
        self.assertIsNotNone(finished.utcoffset())
        self.assertGreaterEqual(finished, started)
        config = history._Config("generic-project", "region", "service", "https://service.run.app", "gs://generic-history-bucket/longbridge/account_snapshots", "generic-history-bucket", "longbridge/account_snapshots", "hk", "HK", expected_binding["id"], "job", "resource")
        self.assertEqual(len(parsed_objects), 1)
        bucket_name, actual_object_name = parsed_objects[0]
        self.assertEqual(bucket_name, "generic-history-bucket")
        candidate = {"name": actual_object_name}
        history._validate_history_object(payload, config, candidate, started, datetime.now(timezone.utc))
        self.assertEqual((content_type, generation, timeout, retry), ("application/json", 0, 20.0, None))
        self.assertEqual(orders, [])
        self.assertIsNone(cycle_history_observation())
        self.assertIn(("health_probe_completed", unittest.mock.ANY), [(name, fields) for name, fields in events])

    def test_probe_unknown_history_upload_fails_closed_without_re_read_or_archive_success(self):
        import io
        from contextlib import redirect_stdout
        from longbridge_platform.application.broker_reconciliation import build_account_snapshot_source_binding
        from longbridge_platform.application.account_snapshot import cycle_history_observation

        module = load_module()
        events, balance_calls, upload_calls, notifications = [], [], [], []
        response = [types.SimpleNamespace(currency="USD", net_assets="100", total_cash="80", cash_infos=[
            types.SimpleNamespace(currency="USD", available_cash="50", frozen_cash="0", settling_cash="0")
        ])]

        class TradeContext:
            def account_balance(self, **kwargs):
                balance_calls.append(kwargs)
                return response

            def stock_positions(self):
                return types.SimpleNamespace(channels=[])

        trade = TradeContext()
        class Blob:
            def upload_from_string(self, *_args, **_kwargs):
                upload_calls.append(1)
                raise RuntimeError("redacted storage detail")
        store = types.SimpleNamespace(client=types.SimpleNamespace(bucket=lambda _name: types.SimpleNamespace(blob=lambda _name: Blob())), _parse_uri=lambda _uri: ("generic-history-bucket", "history/object.json"))
        module.fetch_account_snapshot_token_with_metadata = lambda *_args: types.SimpleNamespace(value="opaque", version_name="projects/generic-project/secrets/generic-token/versions/8")

        class Composer:
            project_id = "generic-project"
            strategy_adapters = types.SimpleNamespace(calculate_strategy_indicators=lambda _quote: {})
            def build_reporting_adapters(self):
                return types.SimpleNamespace(start_run=lambda: (None, {"status": "pending"}), log_event=lambda _ctx, event, **fields: events.append((event, fields)), persist_execution_report=lambda _report: "report")
            def build_rebalance_runtime(self, **_kwargs):
                return types.SimpleNamespace(portfolio_port_factory=lambda _quote, _trade: types.SimpleNamespace(get_portfolio_snapshot=lambda: None))
            def build_account_snapshot_broker_contexts(self):
                version = module.fetch_account_snapshot_token_with_metadata("generic-project", "generic-token").version_name
                binding = build_account_snapshot_source_binding(version_name=version, project_id=self.project_id, service="generic-service", revision=os.getenv("K_REVISION"), account_scope="HK")
                return types.SimpleNamespace(quote=lambda _symbols: []), trade, binding
            def build_notification_adapters(self):
                return types.SimpleNamespace(publish_cycle_notification=lambda **payload: notifications.append(payload))

        module.build_composer = lambda **_kwargs: Composer()
        output = io.StringIO()
        with patch.dict(os.environ, {"ACCOUNT_HISTORY_RECORDING_ENABLED": "true", "ACCOUNT_HISTORY_EXPECTED_SCOPE": "HK", "ACCOUNT_HISTORY_TARGET_ID": "hk", "ACCOUNT_HISTORY_GCS_PREFIX": "gs://generic-history-bucket/longbridge/account_snapshots", "GOOGLE_CLOUD_PROJECT": "generic-project", "K_REVISION": "revision-synthetic"}, clear=False), patch.object(module, "_open_account_history_store", lambda _project: store), redirect_stdout(output):
            with module.app.test_request_context("/probe", method="POST"):
                result = module.run_probe()
        self.assertEqual(result, ("Error", 500))
        self.assertEqual(balance_calls, [{"currency": "USD"}])
        self.assertEqual(upload_calls, [1])
        self.assertFalse(any(name == "health_probe_completed" for name, _fields in events))
        self.assertIn("account_history status=error category=store_unknown", output.getvalue())
        self.assertNotIn("account_history status=recorded", output.getvalue())
        self.assertIsNone(cycle_history_observation())

    def test_handle_probe_rejects_get_without_running_broker_probe(self):
        module = load_module()
        observed = {"called": False}

        def fake_run_probe():
            observed["called"] = True

        module.run_probe = fake_run_probe

        with module.app.test_request_context("/probe", method="GET"):
            body, status = module.handle_probe()

        self.assertEqual(status, 405)
        self.assertEqual(body, "Method Not Allowed")
        self.assertFalse(observed["called"])

    def test_handle_probe_failure_sends_notification(self):
        module = load_module()
        observed = {"events": [], "notifications": []}

        class FakeRuntime:
            def bootstrap(self):
                raise RuntimeError("probe failed " + "x" * 5000)

        class FakeNotifications:
            def publish_cycle_notification(self, **kwargs):
                observed["notifications"].append(kwargs)

        class FakeComposer:
            def build_reporting_adapters(self):
                return types.SimpleNamespace(
                    start_run=lambda: (types.SimpleNamespace(run_id="run-001"), {"status": "pending"}),
                    log_event=lambda context, event, **fields: observed["events"].append((event, fields)),
                    persist_execution_report=lambda report: observed.setdefault("report", dict(report)) or "/tmp/report.json",
                )

            def build_rebalance_runtime(self, *, silent_cycle_notifications=False):
                return FakeRuntime()

            def build_notification_adapters(self):
                return FakeNotifications()

            def load_strategy_plugin_signals(self, *_args, **_kwargs):
                raise AssertionError("health probe should not load strategy plugins")

            def attach_strategy_plugin_report(self, *_args, **_kwargs):
                raise AssertionError("health probe should not attach strategy plugin reports")

        module.build_composer = lambda *, dry_run_only_override=None: FakeComposer()

        with module.app.test_request_context("/probe", method="POST"):
            body, status = module.handle_probe()

        self.assertEqual(status, 500)
        self.assertEqual(body, "Error")
        self.assertEqual(observed["report"]["status"], "error")
        self.assertEqual(observed["report"]["errors"][0]["stage"], "health_probe")
        self.assertEqual(
            [event for event, _fields in observed["events"]],
            ["health_probe_received", "health_probe_failed"],
        )
        self.assertEqual(len(observed["notifications"]), 1)
        notification = observed["notifications"][0]
        self.assertNotIn("probe failed", notification["detailed_text"])
        self.assertNotIn("Traceback", notification["detailed_text"])
        self.assertNotIn("Traceback", notification["compact_text"])
        self.assertIn("RuntimeError", notification["compact_text"])
        self.assertNotIn("probe failed", notification["compact_text"])
        self.assertLessEqual(len(notification["compact_text"]), 3500)

    def test_run_probe_records_safe_step_and_bounded_error_code(self):
        module = load_module()
        from quant_platform_kit.common.runtime_logging import RuntimeLogContext
        from quant_platform_kit.common.runtime_reports import write_runtime_report_json

        class ProviderError(Exception):
            def __init__(self, code):
                super().__init__("sensitive provider detail token=private-value")
                self.code = code

        class BrokenCodeError(Exception):
            def __init__(self):
                super().__init__("sensitive getter detail token=private-value")

            @property
            def code(self):
                raise RuntimeError("getter leaked token=private-value")

        class MissingCodeError(Exception):
            pass

        cases = (
            ("portfolio_snapshot", ProviderError(4207), 4207, "known"),
            ("bootstrap", BrokenCodeError(), None, "unknown"),
            ("bootstrap", MissingCodeError("sensitive missing-code token=private-value"), None, "unknown"),
            ("bootstrap", ProviderError("4207"), None, "unknown"),
            ("bootstrap", ProviderError(True), None, "unknown"),
            ("bootstrap", ProviderError(4.2), None, "unknown"),
            ("bootstrap", ProviderError(-(2**31)), -(2**31), "known"),
            ("bootstrap", ProviderError(2**31 - 1), 2**31 - 1, "known"),
            ("bootstrap", ProviderError(-(2**31) - 1), None, "unknown"),
            ("bootstrap", ProviderError(2**31), None, "unknown"),
        )
        for expected_step, failure, expected_code, expected_code_status in cases:
            with self.subTest(step=expected_step, code=expected_code_status):
                observed = {"logs": []}
                with tempfile.TemporaryDirectory() as report_dir:
                    report_path = Path(report_dir) / "report.json"

                    class FakeRuntime:
                        def bootstrap(self):
                            if expected_step == "bootstrap":
                                raise failure
                            return "quote-context", "trade-context", {}

                        def portfolio_port_factory(self, *_args):
                            return types.SimpleNamespace(get_portfolio_snapshot=lambda: (_ for _ in ()).throw(failure))

                    class FakeComposer:
                        def build_reporting_adapters(self):
                            def persist(report):
                                write_runtime_report_json(report, output_path=report_path)
                                observed["report"] = json.loads(report_path.read_text())
                                return str(report_path)

                            context = RuntimeLogContext(
                                platform="synthetic", deploy_target="synthetic", service_name="synthetic",
                                strategy_profile="synthetic", run_id="synthetic",
                            )
                            return types.SimpleNamespace(
                                start_run=lambda: (context, {"status": "pending"}),
                                log_event=lambda ctx, event, **fields: module.emit_runtime_log(
                                    ctx, event, printer=observed["logs"].append, **fields
                                ),
                                persist_execution_report=persist,
                            )

                        def build_rebalance_runtime(self, **_kwargs):
                            return FakeRuntime()

                        def build_notification_adapters(self):
                            return types.SimpleNamespace(publish_cycle_notification=lambda **_kwargs: None)

                    module.build_composer = lambda **_kwargs: FakeComposer()
                    with module.app.test_request_context("/probe", method="POST"):
                        self.assertEqual(module.run_probe(), ("Error", 500))

                    error = observed["report"]["errors"][0]
                    self.assertEqual(error["stage"], "health_probe")
                    self.assertEqual(error["message"], "health_probe_failed")
                    self.assertEqual(error["probe_step"], expected_step)
                    self.assertEqual(error["error_code_status"], expected_code_status)
                    if expected_code is None:
                        self.assertNotIn("error_code", error)
                    else:
                        self.assertEqual(error["error_code"], expected_code)
                    failed_log = next(json.loads(line) for line in observed["logs"] if '"event": "health_probe_failed"' in line)
                    self.assertEqual(failed_log["probe_step"], expected_step)
                    self.assertEqual(failed_log["error_code_status"], expected_code_status)
                    if expected_code is None:
                        self.assertNotIn("error_code", failed_log)
                    else:
                        self.assertEqual(failed_log["error_code"], expected_code)
                    serialized = json.dumps({"report": observed["report"], "logs": observed["logs"]})
                    self.assertNotIn("sensitive provider detail", serialized)
                    self.assertNotIn("sensitive getter detail", serialized)
                    self.assertNotIn("sensitive missing-code", serialized)
                    self.assertNotIn("private-value", serialized)

    def test_run_probe_records_account_history_failure_steps(self):
        from quant_platform_kit.common.runtime_reports import write_runtime_report_json

        class ProviderError(Exception):
            def __init__(self, code):
                super().__init__("sensitive history failure token=private-value")
                self.code = code

        for expected_step in ("balance", "archive", "indicators"):
            with self.subTest(step=expected_step):
                module = load_module()
                observed = {"balance_calls": 0}
                failure = ProviderError(9307)

                class TradeContext:
                    def account_balance(self, **_kwargs):
                        observed["balance_calls"] += 1
                        if expected_step == "balance":
                            raise failure
                        return []

                trade_context = TradeContext()

                class FakeComposer:
                    strategy_adapters = types.SimpleNamespace(
                        calculate_strategy_indicators=lambda _quote: (
                            (_ for _ in ()).throw(failure)
                            if expected_step == "indicators" else {"synthetic": "ok"}
                        )
                    )

                    def build_reporting_adapters(self):
                        def persist(report):
                            write_runtime_report_json(report, output_path=report_path)
                            observed["report"] = json.loads(report_path.read_text())
                            return str(report_path)

                        return types.SimpleNamespace(
                            start_run=lambda: (types.SimpleNamespace(run_id="synthetic"), {"status": "pending"}),
                            log_event=lambda *_args, **_kwargs: None,
                            persist_execution_report=persist,
                        )

                    def build_rebalance_runtime(self, **_kwargs):
                        return types.SimpleNamespace(
                            portfolio_port_factory=lambda *_args: types.SimpleNamespace(
                                get_portfolio_snapshot=lambda: types.SimpleNamespace(
                                    positions=(), buying_power=0, total_equity=0,
                                )
                            )
                        )

                    def build_account_snapshot_broker_contexts(self):
                        return "quote-context", trade_context, {"source": "synthetic"}

                    def build_notification_adapters(self):
                        return types.SimpleNamespace(publish_cycle_notification=lambda **_kwargs: None)

                with tempfile.TemporaryDirectory() as report_dir:
                    report_path = Path(report_dir) / "report.json"
                    module.ACCOUNT_REGION = "HK"
                    module.build_composer = lambda **_kwargs: FakeComposer()
                    module.begin_natural_cycle_history = lambda: "synthetic-history"
                    module.end_natural_cycle_history = lambda _capture: None
                    module.read_cycle_account_balance = lambda reader: reader()
                    module.cycle_history_observation = lambda: {
                        "projection": {"broker_reported_balances": [], "cash": []},
                        "started": datetime(2026, 10, 2, tzinfo=timezone.utc),
                        "finished": datetime(2026, 10, 2, tzinfo=timezone.utc),
                    }

                    def record_history(*_args, **_kwargs):
                        if expected_step == "archive":
                            raise failure
                        return types.SimpleNamespace(status="recorded", category=None)

                    module.record_projected_daily_account = record_history
                    with patch.dict(os.environ, {"ACCOUNT_HISTORY_RECORDING_ENABLED": "true"}, clear=False):
                        with module.app.test_request_context("/probe", method="POST"):
                            self.assertEqual(module.run_probe(), ("Error", 500))

                self.assertEqual(observed["balance_calls"], 1)
                error = observed["report"]["errors"][0]
                self.assertEqual(error["stage"], "health_probe")
                self.assertEqual(error["probe_step"], expected_step)
                self.assertEqual(error["error_code_status"], "known")
                self.assertEqual(error["error_code"], 9307)
                serialized = json.dumps(observed["report"])
                self.assertNotIn("sensitive history failure", serialized)
                self.assertNotIn("private-value", serialized)

    @patch.dict(os.environ, {"LONGBRIDGE_EXECUTION_STATE_CLOUD_URI": "gs://unit-test-execution/claims"})
    def test_run_strategy_emits_structured_runtime_events(self):
        module = load_module()
        observed = []

        module.build_run_id = lambda: "run-001"
        module.emit_runtime_log = lambda context, event, **fields: observed.append((context.run_id, event, fields))
        module.is_market_open_now = lambda **_kwargs: True
        module.run_rebalance_cycle = lambda **_kwargs: None

        module.run_strategy()

        self.assertEqual(
            [event for _run_id, event, _fields in observed],
            ["strategy_cycle_started", "strategy_cycle_completed"],
        )
        self.assertTrue(all(run_id == "run-001" for run_id, _event, _fields in observed))

    @patch.dict(os.environ, {"LONGBRIDGE_EXECUTION_STATE_CLOUD_URI": "gs://unit-test-execution/claims"})
    def test_run_strategy_market_hours_tuple_without_error_does_not_warn(self):
        module = load_module()
        observed = []

        module.emit_runtime_log = (
            lambda context, event, **fields: observed.append((event, fields))
        )
        module.is_market_open_now = lambda **_kwargs: (True, None)
        module.run_rebalance_cycle = lambda **_kwargs: None

        self.assertTrue(module.run_strategy())
        self.assertNotIn(
            "market_hours_check_failed",
            [event for event, _fields in observed],
        )

    @patch.dict(os.environ, {}, clear=True)
    def test_run_strategy_without_durable_claim_store_never_enters_cycle(self):
        module = load_module()
        cycles = []
        events = []
        module.is_market_open_now = lambda **_kwargs: True
        module.run_rebalance_cycle = lambda **_kwargs: cycles.append("called")
        module.emit_runtime_log = lambda _context, event, **_kwargs: events.append(event)

        self.assertFalse(module.run_strategy())
        self.assertEqual(cycles, [])
        self.assertIn("strategy_cycle_failed", events)
        self.assertNotIn("strategy_cycle_completed", events)

    def test_run_strategy_error_notification_is_compact_and_bounded(self):
        module = load_module()
        observed = {}

        class FakeComposer:
            def build_reporting_adapters(self):
                return types.SimpleNamespace(
                    start_run=lambda: (
                        types.SimpleNamespace(run_id="run-001"),
                        {"status": "pending"},
                    ),
                    log_event=lambda *args, **kwargs: None,
                    persist_execution_report=lambda report: (
                        observed.update({"report": report})
                        or types.SimpleNamespace(local_path="/tmp/report.json")
                    ),
                )

            def build_notification_adapters(self, *, delivery_events=None):
                def publish_cycle_notification(**kwargs):
                    observed.update(kwargs)
                    if delivery_events is not None:
                        delivery_events.append(
                            {
                                "sink": "telegram",
                                "delivery_status": "sent",
                                "transport_acknowledged": True,
                                "compact_text_sha256": "a" * 64,
                                "compact_text_length": len(kwargs["compact_text"]),
                            }
                        )
                    return True

                return types.SimpleNamespace(
                    publish_cycle_notification=publish_cycle_notification
                )

            def load_strategy_plugin_signals(self, *_args, **_kwargs):
                return (), None

            def attach_strategy_plugin_report(self, *_args, **_kwargs):
                return None

            def with_prefix(self, message):
                return message

            def build_rebalance_runtime(self, **_kwargs):
                return types.SimpleNamespace()

            def build_rebalance_config(self, **_kwargs):
                return types.SimpleNamespace()

        module.build_composer = lambda *, dry_run_only_override=None: FakeComposer()
        module.is_market_open_now = lambda **_kwargs: True
        module.run_rebalance_cycle = lambda **_kwargs: (_ for _ in ()).throw(
            RuntimeError("x" * 5000)
        )

        self.assertFalse(module.run_strategy())
        self.assertNotIn("Traceback", observed["detailed_text"])
        self.assertNotIn("Traceback", observed["compact_text"])
        self.assertIn("RuntimeError", observed["compact_text"])
        self.assertNotIn("x" * 100, repr(observed))
        self.assertLessEqual(len(observed["compact_text"]), 3500)
        delivery_summary = observed["report"]["summary"][
            "notification_delivery_summary"
        ]
        self.assertEqual(delivery_summary["sent_count"], 1)
        self.assertTrue(delivery_summary["all_acknowledged"])

    def test_run_strategy_sends_escalated_strategy_plugin_alert(self):
        module = load_module()
        signal = types.SimpleNamespace(
            plugin="crisis_response_shadow",
            effective_mode="shadow",
            canonical_route="true_crisis",
            suggested_action="defend",
            would_trade_if_enabled=True,
            as_of="2026-05-24",
        )
        observed = {"email_alerts": [], "sms_alerts": []}

        class FakeComposer:
            def build_reporting_adapters(self):
                return types.SimpleNamespace(
                    start_run=lambda: (types.SimpleNamespace(run_id="run-001"), {"status": "pending"}),
                    log_event=lambda *args, **kwargs: None,
                    persist_execution_report=lambda report: types.SimpleNamespace(local_path="/tmp/report.json"),
                )

            def build_notification_adapters(self):
                return types.SimpleNamespace(publish_cycle_notification=lambda **_kwargs: None)

            def load_strategy_plugin_signals(self, *_args, **_kwargs):
                return (signal,), None

            def attach_strategy_plugin_report(self, *_args, **_kwargs):
                return None

            def with_prefix(self, message):
                return message

            def build_rebalance_runtime(self, *, silent_cycle_notifications=False):
                return types.SimpleNamespace()

            def build_rebalance_config(
                self,
                *,
                strategy_plugin_signals=(),
                strategy_plugin_error=None,
                notification_title_key="",
                cash_only_execution=True,
                live_execution_session_authorized=False,
            ):
                return types.SimpleNamespace()

        module.build_composer = lambda *, dry_run_only_override=None: FakeComposer()
        module.is_market_open_now = lambda **_kwargs: True
        module.run_rebalance_cycle = lambda **_kwargs: None

        observed["alerts"] = []

        def fake_dispatch(signals, **kwargs):
            observed["alerts"].append((tuple(signals), kwargs))
            return types.SimpleNamespace(attach_to_report=lambda _report: None)

        module.dispatch_strategy_plugin_alerts = fake_dispatch

        module.run_strategy()

        self.assertEqual(observed["alerts"][0][0], (signal,))
        self.assertIn("longbridge", observed["alerts"][0][1]["context_label"])
        self.assertIs(observed["alerts"][0][1]["notification_settings"], module.RUNTIME_SETTINGS)
        self.assertIsNotNone(observed["alerts"][0][1]["state_settings"])

    @patch.dict(os.environ, {"LONGBRIDGE_EXECUTION_STATE_CLOUD_URI": "gs://unit-test-execution/claims"})
    def test_run_strategy_force_runs_when_market_closed(self):
        module = load_module()
        observed = []

        module.build_run_id = lambda: "run-001"
        module.emit_runtime_log = lambda context, event, **fields: observed.append((context.run_id, event, fields))
        module.is_market_open_now = lambda **_kwargs: False
        module.run_rebalance_cycle = lambda **_kwargs: observed.append(("rebalance", "called", {}))

        module.run_strategy(force_run=True)

        events = [event for _run_id, event, _fields in observed]
        self.assertIn("market_hours_bypassed", events)
        self.assertIn("strategy_cycle_completed", events)
        self.assertIn(("rebalance", "called", {}), observed)

    def test_run_strategy_real_session_guard_refuses_night_session_without_cycle(self):
        module = load_module()
        from longbridge_platform.entrypoints import cloud_run as real_cloud_run

        observed = _new_session_guard_observation()
        clock = _SessionGuardClock
        clock.set_et("2026-12-07T20:30:00")
        _install_session_guard_stubs(module, real_cloud_run, observed)
        module.run_rebalance_cycle = _cycle_recording_only(observed)

        with isolated_session_env(), \
                patch.object(module, "datetime", clock), \
                patch.object(real_cloud_run, "datetime", clock), \
                _session_guard_notifications_stub(module):
            self.assertTrue(module.run_strategy())

        self.assertEqual(observed["cycles"], [])
        self.assertIn("outside_market_hours", observed["events"])
        self.assertEqual(
            observed["finalized"],
            [
                {
                    "status": "skipped",
                    "summary": None,
                    "diagnostics": {"skip_reason": "market_closed"},
                }
            ],
        )
        self.assertEqual(len(observed["persisted_reports"]), 1)
        self.assertEqual(observed["persisted_reports"][0]["status"], "skipped")
        self.assertEqual(observed["notifications"], [])

    def test_regular_close_submission_after_admission_is_refused_at_submit(self):
        module = load_module()
        from longbridge_platform.entrypoints import cloud_run as real_cloud_run

        observed = _new_session_guard_observation()
        clock = _SessionGuardClock
        clock.set_et("2026-12-07T15:59:59")
        _install_session_guard_stubs(
            module,
            real_cloud_run,
            observed,
            execution_port_factory=_guarded_execution_port_factory(clock, observed),
        )
        module.run_rebalance_cycle = _cycle_submitting_via_guarded_port(
            clock, observed, real_cloud_run, "2026-12-07T16:00:05"
        )

        with isolated_session_env(), \
                patch.object(module, "datetime", clock), \
                patch.object(real_cloud_run, "datetime", clock), \
                _session_guard_notifications_stub(module):
            self.assertTrue(
                real_cloud_run.is_market_open_now(
                    calendar_name="NYSE", timezone_name="America/New_York"
                )[0]
            )
            self.assertTrue(module.run_strategy())

        self.assertEqual(observed["cycles"], [{"invoked": True}])
        self.assertTrue(observed["admission_live_session_authorized"])
        self.assertTrue(observed["production_live_session_authorized"])
        self.assertFalse(observed["submission_time_market_open"])
        self.assertEqual(observed["session_guard_reason"], "FUSE_SESSION_BLOCKED")
        self.assertFalse(observed["cycle_action_done"])
        self.assertEqual(observed["broker_submits"], [])

    def test_half_day_close_submission_after_admission_is_refused_at_submit(self):
        module = load_module()
        from longbridge_platform.entrypoints import cloud_run as real_cloud_run

        observed = _new_session_guard_observation()
        clock = _SessionGuardClock
        clock.set_et("2026-11-27T12:59:59")
        _install_session_guard_stubs(
            module,
            real_cloud_run,
            observed,
            execution_port_factory=_guarded_execution_port_factory(clock, observed),
        )
        module.run_rebalance_cycle = _cycle_submitting_via_guarded_port(
            clock, observed, real_cloud_run, "2026-11-27T13:00:05"
        )

        with isolated_session_env(), \
                patch.object(module, "datetime", clock), \
                patch.object(real_cloud_run, "datetime", clock), \
                _session_guard_notifications_stub(module):
            self.assertTrue(
                real_cloud_run.is_market_open_now(
                    calendar_name="NYSE", timezone_name="America/New_York"
                )[0]
            )
            self.assertTrue(module.run_strategy())

        self.assertEqual(observed["cycles"], [{"invoked": True}])
        self.assertTrue(observed["admission_live_session_authorized"])
        self.assertTrue(observed["production_live_session_authorized"])
        self.assertFalse(observed["submission_time_market_open"])
        self.assertEqual(observed["session_guard_reason"], "FUSE_SESSION_BLOCKED")
        self.assertFalse(observed["cycle_action_done"])
        self.assertEqual(observed["broker_submits"], [])

    def test_force_run_kwarg_does_not_authorize_submission_outside_session(self):
        module = load_module()
        from longbridge_platform.entrypoints import cloud_run as real_cloud_run

        observed = _new_session_guard_observation()
        clock = _SessionGuardClock
        clock.set_et("2026-12-07T20:30:00")
        _install_session_guard_stubs(
            module,
            real_cloud_run,
            observed,
            execution_port_factory=_guarded_execution_port_factory(clock, observed),
        )
        module.run_rebalance_cycle = _cycle_submitting_via_guarded_port(
            clock, observed, real_cloud_run
        )

        with isolated_session_env(), \
                patch.object(module, "datetime", clock), \
                patch.object(real_cloud_run, "datetime", clock), \
                _session_guard_notifications_stub(module):
            self.assertTrue(module.run_strategy(force_run=True))

        self.assertIn("market_hours_bypassed", observed["events"])
        self.assertFalse(observed["config_kwargs"]["live_execution_session_authorized"])
        self.assertEqual(observed["cycles"], [{"invoked": True}])
        self.assertFalse(observed["admission_live_session_authorized"])
        self.assertFalse(observed["production_live_session_authorized"])
        self.assertFalse(observed["submission_time_market_open"])
        self.assertEqual(observed["session_guard_reason"], "FUSE_SESSION_BLOCKED")
        self.assertFalse(observed["cycle_action_done"])
        self.assertEqual(observed["broker_submits"], [])

    def test_session_guard_refusal_reason_is_recorded_in_report_summary(self):
        module = load_module()
        cycle_result = types.SimpleNamespace(
            logs=(),
            skip_logs=(),
            note_logs=(),
            dry_run_orders=(),
            pending_orders=(),
            quote_snapshots=(),
            action_done=False,
            execution={
                "execution_status": "blocked",
                "blocked_reason": "FUSE_SESSION_BLOCKED",
                "session_guard_reason_code": "FUSE_SESSION_BLOCKED",
            },
            allocation={},
        )

        with patch.object(
            module.unified_notifications,
            "cycle_facts",
            return_value=("blocked_run", {}),
        ):
            summary = module._summarize_cycle_result_for_report(
                cycle_result, dry_run=False
            )

        self.assertEqual(summary["execution_status"], "blocked")
        self.assertEqual(summary["blocked_reason"], "FUSE_SESSION_BLOCKED")
        self.assertEqual(summary["session_guard_reason_code"], "FUSE_SESSION_BLOCKED")

    def test_profile_submit_order_forwards_pre_place_check_keyword(self):
        module = load_module()
        captured = {}

        def sentinel():
            return None

        def fake_submit_order(t_ctx, symbol, **kwargs):
            captured.update({"t_ctx": t_ctx, "symbol": symbol, **kwargs})
            return types.SimpleNamespace(status="submitted")

        with patch.object(module, "submit_order", side_effect=fake_submit_order):
            module._profile_submit_order(
                "trade-context",
                "SOXL.US",
                pre_place_check=sentinel,
                order_kind="market",
                side="buy",
                quantity=1,
            )

        self.assertIs(captured["pre_place_check"], sentinel)

    def test_production_profile_adapter_forwards_the_port_bound_check(self):
        """Drive the real adapter and the real profile submit wrapper.

        ``_declares_pre_place_check`` inspects the wrapper signature.  If the
        wrapper stops naming ``pre_place_check`` (for example by accepting only
        ``**kwargs``), the adapter silently stops passing the last-moment check;
        this test then sees ``None`` at the submit boundary and fails.
        """
        module = load_module()
        from longbridge_platform.application.runtime_broker_adapters import (
            build_runtime_broker_adapters,
        )
        from quant_platform_kit.common.models import ExecutionReport

        captured = {}

        def fake_submit_order(_trade_context, symbol, *, pre_place_check=None, **kwargs):
            captured["pre_place_check"] = pre_place_check
            captured["symbol"] = symbol
            captured["kwargs"] = kwargs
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
            submit_order_fn=module._profile_submit_order,
            clock=lambda: datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc),
            market_calendar="NYSE",
            market_timezone="America/New_York",
        )
        port = adapters.build_execution_port("trade-context")

        with patch.object(module, "submit_order", side_effect=fake_submit_order):
            report = port.submit_order(
                OrderIntent(symbol="SOXL.US", side="buy", quantity=1, order_type="market")
            )

        self.assertEqual(report.status, "submitted")
        self.assertEqual(captured["symbol"], "SOXL.US")
        self.assertEqual(captured["pre_place_check"], port.require_open_now)

    def test_run_strategy_validation_only_uses_dry_run_composer(self):
        module = load_module()
        observed = {"override": None, "notification_title_key": None}

        class FakeComposer:
            def build_reporting_adapters(self):
                return types.SimpleNamespace(
                    start_run=lambda: (types.SimpleNamespace(run_id="run-001"), {"status": "pending"}),
                    log_event=lambda *args, **kwargs: None,
                    persist_execution_report=lambda report: types.SimpleNamespace(local_path="/tmp/report.json"),
                )

            def build_notification_adapters(self):
                return types.SimpleNamespace(publish_cycle_notification=lambda **_kwargs: None)

            def load_strategy_plugin_signals(self, *_args, **_kwargs):
                return (), None

            def attach_strategy_plugin_report(self, *_args, **_kwargs):
                return None

            def with_prefix(self, message):
                return message

            def build_rebalance_runtime(self, *, silent_cycle_notifications=False):
                observed["silent_cycle_notifications"] = silent_cycle_notifications
                return types.SimpleNamespace()

            def build_rebalance_config(
                self,
                *,
                strategy_plugin_signals=(),
                strategy_plugin_error=None,
                notification_title_key="",
                cash_only_execution=True,
                live_execution_session_authorized=False,
            ):
                observed["notification_title_key"] = notification_title_key
                return types.SimpleNamespace()

        module.build_composer = lambda *, dry_run_only_override=None: observed.__setitem__("override", dry_run_only_override) or FakeComposer()
        module.is_market_open_now = lambda **_kwargs: False
        module.run_rebalance_cycle = lambda **_kwargs: None
        module.persist_execution_report = lambda report: types.SimpleNamespace(local_path="/tmp/report.json")
        module.build_run_id = lambda: "run-001"

        module.run_strategy(force_run=True, validation_only=True)

        self.assertTrue(observed["override"])
        self.assertTrue(observed["silent_cycle_notifications"])
        self.assertEqual(observed["notification_title_key"], "")

    def test_run_strategy_dry_run_sets_dry_run_notification_title(self):
        module = load_module()
        observed = {"notification_title_key": None}

        class FakeComposer:
            def build_reporting_adapters(self):
                return types.SimpleNamespace(
                    start_run=lambda: (types.SimpleNamespace(run_id="run-001"), {"status": "pending"}),
                    log_event=lambda *args, **kwargs: None,
                    persist_execution_report=lambda report: types.SimpleNamespace(local_path="/tmp/report.json"),
                )

            def build_notification_adapters(self):
                return types.SimpleNamespace(publish_cycle_notification=lambda **_kwargs: None)

            def load_strategy_plugin_signals(self, *_args, **_kwargs):
                return (), None

            def attach_strategy_plugin_report(self, *_args, **_kwargs):
                return None

            def with_prefix(self, message):
                return message

            def build_rebalance_runtime(self, *, silent_cycle_notifications=False):
                return types.SimpleNamespace()

            def build_rebalance_config(
                self,
                *,
                strategy_plugin_signals=(),
                strategy_plugin_error=None,
                notification_title_key="",
                cash_only_execution=True,
                live_execution_session_authorized=False,
            ):
                observed["notification_title_key"] = notification_title_key
                return types.SimpleNamespace()

        module.build_composer = lambda *, dry_run_only_override=None: FakeComposer()
        module.is_market_open_now = lambda **_kwargs: False
        module.run_rebalance_cycle = lambda **_kwargs: None

        module.run_strategy(force_run=True, validation_only=True, validation_label="dry_run")

        self.assertEqual(observed["notification_title_key"], "dry_run_title")

    @patch.dict(os.environ, {"LONGBRIDGE_EXECUTION_STATE_CLOUD_URI": "gs://unit-test-execution/claims"})
    def test_run_strategy_persists_machine_readable_report(self):
        module = load_module()
        observed_reports = []

        module.build_run_id = lambda: "run-001"
        module.emit_runtime_log = lambda *args, **kwargs: None
        module.is_market_open_now = lambda **_kwargs: True
        module.run_rebalance_cycle = lambda **_kwargs: None
        module.persist_runtime_report = (
            lambda report, **_kwargs: observed_reports.append(dict(report)) or types.SimpleNamespace(
                local_path="/tmp/runtime-report.json",
                gcs_uri=None,
            )
        )

        module.run_strategy()

        self.assertEqual(len(observed_reports), 1)
        report = observed_reports[0]
        self.assertEqual(report["platform"], "longbridge")
        self.assertEqual(report["run_source"], "cloud_run")
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["strategy_profile"], module.STRATEGY_PROFILE)
        self.assertEqual(report["account_scope"], module.ACCOUNT_REGION)
        self.assertEqual(report["summary"]["managed_symbols"], list(module.MANAGED_SYMBOLS))
        self.assertEqual(report["summary"]["strategy_display_name"], module.STRATEGY_DISPLAY_NAME)
        self.assertEqual(report["summary"]["strategy_display_name_localized"], module.strategy_display_name)
        self.assertEqual(report["summary"]["execution_timing_contract"], "next_trading_day")
        self.assertTrue(report["summary"]["signal_date"])
        self.assertTrue(report["summary"]["effective_date"])

    def test_cycle_result_summary_counts_dry_run_order_previews(self):
        module = load_module()
        cycle_result = types.SimpleNamespace(
            logs=("dry-run sell", "dry-run buy"),
            skip_logs=("skip",),
            note_logs=("note",),
            action_done=True,
            execution={
                "signal_date": "2026-07-31",
                "execution_timing_contract": "monthly_snapshot_window",
                "durable_execution_command": {
                    "command_id": "cmd-paper-1",
                    "consumer_authorized": False,
                    "runtime_command_gate": {"enforcement": "observe", "would_block": True},
                },
            },
            dry_run_orders=(
                {"symbol": "02800.HK", "side": "buy", "quantity": 100, "status": "dry_run"},
                {"symbol": "03033.HK", "side": "buy", "quantity": 200, "status": "dry_run"},
            ),
            quote_snapshots=(
                {"symbol": "02800.HK", "last_price": 30.0, "currency": "HKD"},
                {"symbol": "03033.HK", "last_price": 20.0, "currency": "HKD"},
            ),
        )

        summary = module._summarize_cycle_result_for_report(cycle_result, dry_run=True)

        self.assertTrue(summary["action_done"])
        self.assertEqual(summary["order_events_count"], 2)
        self.assertEqual(summary["orders_previewed_count"], 2)
        self.assertEqual(summary["orders_skipped_count"], 1)
        self.assertEqual(summary["notes_count"], 1)
        self.assertTrue(summary["dry_run_order_preview_available"])
        self.assertEqual(summary["signal_date"], "2026-07-31")
        self.assertEqual(summary["execution_timing_contract"], "monthly_snapshot_window")
        self.assertEqual(summary["orders_previewed"][0]["symbol"], "02800.HK")
        self.assertEqual(summary["quote_snapshot"]["quotes"][0]["symbol"], "02800.HK")
        self.assertEqual(summary["durable_execution_command"]["command_id"], "cmd-paper-1")
        self.assertTrue(summary["durable_execution_command"]["runtime_command_gate"]["would_block"])

    def test_cycle_result_summary_keeps_broker_submission_pending_until_reconciled(self):
        module = load_module()
        cycle_result = types.SimpleNamespace(
            logs=("pending broker order",),
            skip_logs=(),
            note_logs=(),
            action_done=True,
            execution={"durable_live_execution_command": {
                "command_id": "next-session-command", "status": "QUEUED",
            }},
            dry_run_orders=(),
            pending_orders=(
                {
                    "symbol": "SOXL.US",
                    "side": "sell",
                    "quantity": 1,
                    "status": "pending_reconciliation",
                    "broker_order_id": "lb-order-pending",
                },
            ),
            quote_snapshots=(),
        )

        summary = module._summarize_cycle_result_for_report(cycle_result, dry_run=False)

        self.assertFalse(summary["action_done"])
        self.assertTrue(summary["broker_submission_done"])
        self.assertEqual(summary["execution_status"], "pending_reconciliation")
        self.assertEqual(summary["order_events_count"], 0)
        self.assertEqual(summary["orders_pending_count"], 1)
        self.assertEqual(summary["orders_pending"][0]["broker_order_id"], "lb-order-pending")
        self.assertEqual(summary["durable_live_execution_command"]["status"], "QUEUED")

    def test_cycle_result_summary_projects_fixed_live_command_binding_block(self):
        module = load_module()
        cycle_result = types.SimpleNamespace(
            logs=(), skip_logs=(), note_logs=("blocked",), action_done=False,
            execution={
                "execution_status": "blocked",
                "blocked_reason": "durable_live_execution_command_binding_invalid",
                "durable_live_execution_command": {"status": "BLOCKED_INVALID_BINDING"},
            },
            dry_run_orders=(), pending_orders=(), quote_snapshots=(),
        )

        summary = module._summarize_cycle_result_for_report(cycle_result, dry_run=False)

        self.assertEqual(summary["execution_status"], "blocked")
        self.assertEqual(summary["blocked_reason"], "durable_live_execution_command_binding_invalid")
        cycle_result.execution["blocked_reason"] = "SYNTHETIC_SECRET_DO_NOT_EMIT"
        self.assertEqual(
            module._summarize_cycle_result_for_report(cycle_result, dry_run=False)["blocked_reason"],
            "unknown",
        )

    def test_notification_delivery_log_summary_records_sent_dry_run_without_raw_text(self):
        module = load_module()

        payload = module._build_notification_delivery_log_for_report(
            platform="longbridge",
            strategy_profile="hk_low_vol_dividend_quality_snapshot",
            run_id="run-001",
            dry_run=True,
            orders_previewed_count=2,
            delivery_events=[
                {
                    "sink": "telegram",
                    "delivery_status": "sent",
                    "compact_text_sha256": "a" * 64,
                    "compact_text_length": 42,
                }
            ],
        )

        self.assertEqual(payload["notification_schema_version"], "hk_live_enablement_notification.v1")
        self.assertEqual(payload["notification_event_type"], "hk_snapshot_live_enablement_dry_run")
        self.assertEqual(payload["notification_correlation_id"], "run-001")
        self.assertEqual(payload["locales"], ["en", "zh-Hans"])
        self.assertEqual(payload["profile"], "hk_low_vol_dividend_quality_snapshot")
        self.assertEqual(payload["platform"], "longbridge")
        self.assertEqual(payload["orders_previewed"], 2)
        self.assertTrue(payload["notification_redacts_sensitive_fields"])
        self.assertNotIn("compact_text", payload["delivery_events"][0])

    def test_notification_delivery_log_summary_stays_empty_without_sent_event(self):
        module = load_module()

        payload = module._build_notification_delivery_log_for_report(
            platform="longbridge",
            strategy_profile="hk_low_vol_dividend_quality_snapshot",
            run_id="run-001",
            dry_run=True,
            orders_previewed_count=2,
            delivery_events=[],
        )

        self.assertEqual(payload, {})

    def test_notification_delivery_summary_keeps_failed_transport_receipt(self):
        module = load_module()

        payload = module._build_notification_delivery_summary(
            [
                {
                    "sink": "telegram",
                    "delivery_status": "failed",
                    "transport_acknowledged": False,
                    "error_type": "RuntimeError",
                    "compact_text_sha256": "a" * 64,
                    "compact_text_length": 42,
                }
            ]
        )

        self.assertEqual(payload["attempted_count"], 1)
        self.assertEqual(payload["sent_count"], 0)
        self.assertEqual(payload["failed_count"], 1)
        self.assertFalse(payload["all_acknowledged"])
        self.assertEqual(payload["delivery_events"][0]["error_type"], "RuntimeError")
        self.assertNotIn("compact_text", payload["delivery_events"][0])


if __name__ == "__main__":
    unittest.main()


class SanitizedRuntimeErrorTests(unittest.TestCase):
    marker = "SYNTHETIC_SECRET_DO_NOT_EMIT"

    def test_paper_only_live_conflict_reports_configuration_phase_without_running_cycle(self):
        from longbridge_platform.application.durable_execution_commands import resolve_paper_execution_command_producer_enabled

        for language in ("zh-CN", "en"):
            with self.subTest(language=language):
                module = load_module(notify_lang=language)
                report, events, notifications = {"status": "pending"}, [], []
                reporting = types.SimpleNamespace(
                    start_run=lambda: (types.SimpleNamespace(run_id="synthetic-run"), report),
                    log_event=lambda *args, **kwargs: events.append(kwargs),
                    persist_execution_report=lambda payload: "/tmp/synthetic-report.json",
                )
                composer = types.SimpleNamespace(
                    build_reporting_adapters=lambda: reporting,
                    build_notification_adapters=lambda **kwargs: types.SimpleNamespace(
                        publish_cycle_notification=lambda **payload: notifications.append(payload)),
                    load_strategy_plugin_signals=lambda *args: ((), None),
                    attach_strategy_plugin_report=lambda *args, **kwargs: None,
                    with_prefix=lambda text: text,
                    build_rebalance_runtime=lambda **kwargs: types.SimpleNamespace(),
                    build_rebalance_config=lambda **kwargs: resolve_paper_execution_command_producer_enabled(
                        env_reader=lambda name, default="": "true", dry_run_only=False),
                )
                module.build_composer = lambda **kwargs: composer
                module.is_market_open_now = lambda **kwargs: True
                module.dca_execution_unsupported_reason = lambda *args: None
                with patch.object(module, "run_rebalance_cycle") as cycle:
                    self.assertFalse(module.run_strategy())
                cycle.assert_not_called()
                self.assertEqual(report["diagnostics"]["failure_phase"], "runtime_configuration")
                self.assertEqual(report["diagnostics"]["failure_reason"], "paper_live_conflict")
                failure = next(event for event in events if event.get("failure_reason"))
                self.assertEqual(failure["failure_reason"], "paper_live_conflict")
                text = notifications[0]["compact_text"]
                self.assertIn("模拟专用" if language.startswith("zh") else "paper-only", text)
                self.assertIn("配置检查" if language.startswith("zh") else "configuration", text)
                self.assertNotIn("Traceback", text)

    def test_unknown_failure_text_is_not_used_as_a_diagnostic_reason(self):
        module = load_module(notify_lang="zh-CN")
        exc = RuntimeError(self.marker)
        self.assertEqual(module._runtime_failure_reason(exc), "unknown")
        text = module._compact_error_notification(exc, phase="strategy_cycle")
        self.assertIn("策略执行", text)
        self._assert_sanitized(text)

    def test_empty_validation_journal_has_fixed_diagnostic_reason(self):
        module = load_module()
        self.assertEqual(module._runtime_failure_reason(RuntimeError("validation_journal_empty")),
                         "validation_journal_empty")

    def _raise_sensitive(self, *args, **kwargs):
        raise RuntimeError(self.marker)

    def _assert_sanitized(self, output):
        self.assertNotIn(self.marker, output)
        self.assertNotIn("Traceback", output)
        self.assertTrue("RuntimeError" in output or "runtime_setup_failed" in output)

    def test_compact_and_route_failure_omit_exception_body(self):
        import io
        from contextlib import redirect_stdout, redirect_stderr
        for language in ("en", "zh"):
            with self.subTest(language=language):
                module = load_module(notify_lang=language)
                sent = []
                module.TG_TOKEN, module.TG_CHAT_ID = "fake-token", "fake-chat"
                module.requests.post = lambda *args, **kwargs: sent.append(kwargs["json"])
                module.run_strategy = self._raise_sensitive
                output = io.StringIO()
                with redirect_stdout(output), redirect_stderr(output):
                    with module.app.test_request_context("/run", method="POST"):
                        result = module.handle_trigger()
                self.assertEqual(result, ("Error", 500))
                self._assert_sanitized(output.getvalue() + repr(sent))
                self._assert_sanitized(module._compact_error_notification(RuntimeError(self.marker)))

    def test_strategy_and_probe_failures_sanitize_all_output_sinks(self):
        import io
        from contextlib import redirect_stdout, redirect_stderr
        for probe in (False, True):
            for persist_failure in (False, True):
                with self.subTest(probe=probe, persist_failure=persist_failure):
                    module = load_module()
                    events, notifications, reports = [], [], []
                    report = {"status": "pending", "dry_run": True}
                    def persist(payload):
                        reports.append(dict(payload))
                        if persist_failure:
                            self._raise_sensitive()
                        return "/tmp/synthetic-report.json"
                    reporting = types.SimpleNamespace(
                        start_run=lambda: (types.SimpleNamespace(run_id="synthetic-run"), report),
                        log_event=lambda *args, **kwargs: events.append(kwargs),
                        persist_execution_report=persist,
                    )
                    composer = types.SimpleNamespace(
                        build_reporting_adapters=lambda: reporting,
                        build_notification_adapters=lambda **kwargs: types.SimpleNamespace(
                            publish_cycle_notification=lambda **payload: notifications.append(payload)),
                        load_strategy_plugin_signals=lambda *args: ((), None),
                        attach_strategy_plugin_report=lambda *args, **kwargs: None,
                        with_prefix=lambda text: text,
                        build_rebalance_runtime=lambda **kwargs: types.SimpleNamespace(bootstrap=self._raise_sensitive),
                        build_rebalance_config=lambda **kwargs: types.SimpleNamespace(),
                    )
                    module.build_composer = lambda **kwargs: composer
                    module.is_market_open_now = lambda **kwargs: True
                    module.dca_execution_unsupported_reason = lambda *args, **kwargs: None
                    module.run_rebalance_cycle = self._raise_sensitive
                    output = io.StringIO()
                    with patch.object(module, "submit_order") as submit, redirect_stdout(output), redirect_stderr(output):
                        result = module.run_probe() if probe else module.run_strategy(force_run=True, validation_only=True)
                    self.assertEqual(result, ("Error", 500) if probe else False)
                    submit.assert_not_called()
                    self.assertEqual(report["status"], "error")
                    self.assertEqual(report["errors"][0]["stage"], "health_probe" if probe else "strategy_cycle")
                    self.assertTrue(notifications)
                    self.assertEqual(len(reports), 1)
                    self._assert_sanitized(output.getvalue() + repr(events) + repr(notifications) + repr(reports))

    def test_probe_setup_failure_without_composer_is_sanitized(self):
        import io
        from contextlib import redirect_stdout, redirect_stderr
        module = load_module()
        module.build_composer = self._raise_sensitive
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            self.assertEqual(module.run_probe(), ("Error", 500))
        self._assert_sanitized(output.getvalue())
