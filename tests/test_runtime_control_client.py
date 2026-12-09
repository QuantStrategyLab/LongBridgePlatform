"""Unit tests for fail-closed Console runtime-control-config client and /run gate."""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace
import urllib.error
from unittest.mock import patch

import pytest

from quant_platform_kit.common.runtime_reports import finalize_runtime_report
from longbridge_platform.application.runtime_control_client import (
    EXPECTED_SCHEMA,
    RuntimeControlDecision,
    fetch_runtime_control_config,
    is_explicit_control_plane_pause,
)


class _FakeResp:
    def __init__(self, payload: object, status: int = 200) -> None:
        self.status = status
        self._raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")

    def read(self, _limit: int = -1) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


class _FakeOpener:
    def __init__(self, response: _FakeResp | Exception) -> None:
        self.response = response
        self.urls: list[str] = []

    def open(self, req: object, timeout: float = 5.0) -> _FakeResp:
        self.urls.append(getattr(req, "full_url", ""))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def _base_env(**extra: str) -> dict[str, str]:
    env = {
        "RUNTIME_CONTROL_CONFIG_ENDPOINT": "https://console.example/api/internal/runtime-control-config",
        "RUNTIME_CONTROL_CONFIG_READ_TOKEN": "synthetic_control_token_0001",
    }
    env.update(extra)
    return env


def test_unconfigured_control_plane_is_pass_through() -> None:
    dec = fetch_runtime_control_config(platform="longbridge", account="sg", env={})
    assert dec.configured is False
    assert dec.trading_enabled is True
    assert dec.reason == "control_plane_not_configured"


def test_active_live_enables_trading_including_null_profile() -> None:
    payload = {
        "ok": True,
        "schema_version": EXPECTED_SCHEMA,
        "control": {
            "found": True,
            "observation_role": "active",
            "execution_mode": "live",
            "strategy_profile": None,
            "trading_enabled": True,
            "risk_tier": None,
            "revision": 3,
        },
    }
    opener = _FakeOpener(_FakeResp(payload))
    dec = fetch_runtime_control_config(platform="longbridge", account="hk", env=_base_env(), opener=opener)
    assert dec.ok is True
    assert dec.trading_enabled is True
    assert dec.reason == "control_plane_active"
    assert "platform=longbridge&account=hk" in opener.urls[0]


@pytest.mark.parametrize(
    ("role", "mode", "profile", "raw_enabled"),
    [
        ("paused", "paused", "soxl_soxx_trend_income", False),
        ("snapshot_only", "snapshot_only", "snapshot_only", False),
        ("active", "paper", "soxl_soxx_trend_income", True),
        ("active", "live", "snapshot_only", True),
    ],
)
def test_non_live_or_snapshot_states_disable_trading(
    role: str, mode: str, profile: str, raw_enabled: bool
) -> None:
    payload = {
        "ok": True,
        "schema_version": EXPECTED_SCHEMA,
        "control": {
            "found": True,
            "observation_role": role,
            "execution_mode": mode,
            "strategy_profile": profile,
            "trading_enabled": raw_enabled,
            "risk_tier": None,
            "revision": 1,
        },
    }
    dec = fetch_runtime_control_config(
        platform="longbridge",
        account="sg",
        env=_base_env(),
        opener=_FakeOpener(_FakeResp(payload)),
    )
    assert dec.configured is True
    assert dec.trading_enabled is False


def test_fail_closed_on_network_http_and_schema_errors() -> None:
    for bad in (
        urllib.error.HTTPError("https://console.example", 503, "down", None, None),
        TimeoutError("boom"),
        _FakeResp(b"not-json"),
        _FakeResp({"ok": True, "schema_version": "wrong", "control": {}}),
        _FakeResp({"ok": True, "schema_version": EXPECTED_SCHEMA, "control": {"found": "yes"}}),
    ):
        dec = fetch_runtime_control_config(
            platform="longbridge",
            account="sg",
            env=_base_env(),
            opener=_FakeOpener(bad),
        )
        assert dec.configured is True
        assert dec.ok is False
        assert dec.trading_enabled is False


class _NormalPathReached(Exception):
    pass


class _PausedReporting:
    def __init__(self) -> None:
        self.report = {
            "run_id": "run-paused",
            "dry_run": False,
            "status": "pending",
            "started_at": "2026-12-09T00:00:00+00:00",
            "summary": {},
            "diagnostics": {},
        }
        self.events: list[tuple[str, dict]] = []
        self.persisted: list[dict] = []
        self.report_gcs_prefix_uri = ""

    def start_run(self):
        return SimpleNamespace(run_id=self.report["run_id"]), self.report

    def log_event(self, _context, event, **fields):
        self.events.append((event, fields))

    def persist_execution_report(self, report):
        self.persisted.append(report)
        return "gs://example-reports/synthetic/paused.json"


class _PausedNotifications:
    def __init__(self) -> None:
        self.digest_persisted: list[tuple[dict, dict]] = []

    def cycle_facts(self, result, *, dry_run=False):
        assert result is None
        return "routine_cycle", {
            "schema_version": "qsl.notification_cycle.v1",
            "order_count": 0,
            "fill_count": 0,
            "routine": True,
            "dry_run": dry_run,
        }

    def enabled(self):
        return True

    def report_archive_confirmed(self, report, persisted_path, prefix):
        return True

    def persist_archived_report(self, report, *, env):
        self.digest_persisted.append((report, env))
        return True

    def recover_runtime(self, **_kwargs):
        pass


class _PausedComposer:
    def __init__(self, reporting) -> None:
        self.reporting = reporting
        self.broker_built = False

    def build_reporting_adapters(self):
        return self.reporting

    def build_notification_adapters(self, **_kwargs):
        raise AssertionError("notification adapters must not be built for an explicit pause")

    def build_rebalance_runtime(self, **_kwargs):
        self.broker_built = True
        raise AssertionError("broker runtime must not be built for an explicit pause")


class _NormalPathComposer:
    def build_reporting_adapters(self):
        raise _NormalPathReached


def _decision(role, *, reason=None, trading_enabled=False, ok=True, found=True, mode=None):
    return RuntimeControlDecision(
        configured=True,
        ok=ok,
        found=found,
        observation_role=role,
        execution_mode=mode or role,
        strategy_profile="soxl_soxx_trend_income",
        trading_enabled=trading_enabled,
        risk_tier=None,
        revision=1,
        reason=reason or f"control_plane_{role}",
    )


def _fake_main(composer):
    return SimpleNamespace(
        _v7_application_candidate_bound=lambda: False,
        RUNTIME_SETTINGS=SimpleNamespace(
            runtime_target_enabled=True,
            account_region="SG",
            strategy_plugin_mounts_json=None,
        ),
        os=SimpleNamespace(environ={}),
        datetime=datetime,
        build_composer=lambda **_kwargs: composer,
        unified_notifications=_PausedNotifications(),
        finalize_runtime_report=finalize_runtime_report,
        validation_cycle_observation=SimpleNamespace(current=lambda: None),
        attach_terminal_fallback_execution_receipt=lambda report: report.setdefault(
            "execution_receipt", {"receipt": "terminal"}
        ),
        _runtime_failure_reason=lambda _exc: "synthetic",
        append_runtime_report_error=lambda *_args, **_kwargs: None,
        MARKET="US",
        MARKET_CALENDAR="XNYS",
        MARKET_TIMEZONE="America/New_York",
        STRATEGY_PROFILE="synthetic_profile",
    )


@pytest.mark.parametrize(("role", "mode"), [("paused", "paused"), ("snapshot_only", "snapshot_only")])
def test_explicit_pause_early_exit_records_no_op_without_broker(
    monkeypatch: pytest.MonkeyPatch, role: str, mode: str
) -> None:
    from longbridge_platform import http_routes

    reporting = _PausedReporting()
    composer = _PausedComposer(reporting)
    fake_main = _fake_main(composer)
    decision = _decision(role)
    monkeypatch.setattr(http_routes, "main", fake_main)
    monkeypatch.setattr(
        "longbridge_platform.application.runtime_control_client.fetch_runtime_control_config",
        lambda **_kwargs: decision,
    )

    assert http_routes.run_strategy() is True

    report = reporting.report
    assert report["status"] == "ok"
    assert report["summary"]["execution_status"] == "no_op"
    assert report["summary"]["no_op_reason"] == "control_plane_paused"
    assert report["summary"]["broker_submission_done"] is False
    assert report["summary"]["orders_submitted"] == 0
    assert report["diagnostics"]["runtime_control"]["observation_role"] == role
    assert report["diagnostics"]["runtime_control"]["execution_mode"] == mode
    assert report["diagnostics"]["skip_reason"] == "control_plane_paused"
    assert reporting.persisted == [report]
    assert fake_main.unified_notifications.digest_persisted[0][0] is report
    assert composer.broker_built is False
    assert [event for event, _fields in reporting.events] == ["strategy_cycle_paused"]


def test_explicit_dry_run_ignores_a_paused_control_plane(monkeypatch: pytest.MonkeyPatch) -> None:
    from longbridge_platform import http_routes

    fake_main = _fake_main(_NormalPathComposer())
    monkeypatch.setattr(http_routes, "main", fake_main)
    paused = _decision("paused")
    fetch_calls: list[dict] = []

    def _fetch(**kwargs):
        fetch_calls.append(kwargs)
        return paused

    monkeypatch.setattr(
        "longbridge_platform.application.runtime_control_client.fetch_runtime_control_config",
        _fetch,
    )
    with pytest.raises(_NormalPathReached):
        http_routes.run_strategy(force_run=True, validation_only=True, validation_label="dry_run")
    assert fetch_calls == []


def test_control_plane_error_does_not_record_a_paused_no_op(monkeypatch: pytest.MonkeyPatch) -> None:
    from longbridge_platform import http_routes

    composer_calls: list[dict] = []

    def _composer(**_kwargs):
        composer_calls.append(_kwargs)
        raise AssertionError("fail-closed states must not build the runtime composer")

    fake_main = _fake_main(SimpleNamespace())
    fake_main.build_composer = _composer
    decision = _decision("paused", reason="control_plane_unreachable", ok=False, found=False)
    assert is_explicit_control_plane_pause(decision) is False
    monkeypatch.setattr(http_routes, "main", fake_main)
    monkeypatch.setattr(
        "longbridge_platform.application.runtime_control_client.fetch_runtime_control_config",
        lambda **_kwargs: decision,
    )

    assert http_routes.run_strategy() is True
    assert composer_calls == []


def test_active_control_plane_does_not_early_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    from longbridge_platform import http_routes

    decision = _decision("active", reason="control_plane_active", trading_enabled=True, mode="live")
    assert is_explicit_control_plane_pause(decision) is False
    monkeypatch.setattr(http_routes, "main", _fake_main(_NormalPathComposer()))
    monkeypatch.setattr(
        "longbridge_platform.application.runtime_control_client.fetch_runtime_control_config",
        lambda **_kwargs: decision,
    )
    with pytest.raises(_NormalPathReached):
        http_routes.run_strategy()


class _ProjectionMemoryStore:
    """Minimal compare-and-set store used by the real notification adapter."""

    def __init__(self) -> None:
        self.backing: dict[str, tuple[object, object]] = {}

    def read(self, key):
        return self.backing.get(key, (None, None))

    def compare_and_set(self, key, version, value):
        current, _ = self.backing.get(key, (None, None))
        if current != version:
            return False
        self.backing[key] = ((current or 0) + 1, value)
        return True


class _ProjectionReporting:
    report_gcs_prefix_uri = "gs://example-reports/archive"

    def __init__(self, env, *, persist_error=None) -> None:
        self.env = env
        self.persist_error = persist_error
        self.count = 0
        self.reports: list[dict] = []

    def start_run(self):
        self.count += 1
        target = json.loads(self.env["RUNTIME_TARGET_JSON"])
        run_id = f"run-paused-{self.count}"
        report = {
            "schema_version": "runtime_report.v1",
            "platform": target["platform_id"],
            "strategy_profile": target["strategy_profile"],
            "service_name": target["service_name"],
            "runtime_target": target,
            "dry_run": target["dry_run_only"],
            "run_id": run_id,
            "started_at": f"2026-12-09T00:0{self.count}:00+00:00",
            "status": "pending",
            "summary": {},
            "diagnostics": {},
            "errors": [],
        }
        self.reports.append(report)
        return SimpleNamespace(run_id=run_id), report

    def log_event(self, _context, _event, **_fields):
        return None

    def persist_execution_report(self, report):
        if self.persist_error is not None:
            raise self.persist_error
        path = f"{self.report_gcs_prefix_uri}/{report['run_id']}.json"
        report.setdefault("artifacts", {})["runtime_report_cloud_uri"] = path
        return path


class _ProjectionComposer:
    def __init__(self, reporting) -> None:
        self.reporting = reporting
        self.broker_built = False

    def build_reporting_adapters(self):
        return self.reporting

    def build_notification_adapters(self, **_kwargs):
        raise AssertionError("notification adapters must not be built for an explicit pause")

    def build_rebalance_runtime(self, **_kwargs):
        self.broker_built = True
        raise AssertionError("broker runtime must not be built for an explicit pause")


class _AdapterInitFailingComposer:
    def __init__(self, reporting) -> None:
        self.reporting = reporting

    def build_reporting_adapters(self):
        return self.reporting

    def build_notification_adapters(self, **_kwargs):
        raise RuntimeError("synthetic notification adapter init failure")


def _projection_env(*, enabled: bool = True) -> dict[str, str]:
    target = {
        "platform_id": "longbridge",
        "strategy_profile": "synthetic-core",
        "service_name": "synthetic-service",
        "account_scope": "SG",
        "account_selector": ["synthetic-selector"],
        "deployment_selector": "synthetic-slot",
        "dry_run_only": False,
    }
    return {
        "LONGBRIDGE_UNIFIED_NOTIFICATION_ENABLED": "true" if enabled else "false",
        "RUNTIME_TARGET_ENABLED": "true",
        "RUNTIME_TARGET_JSON": json.dumps(target),
        "DIGEST_TARGET_ID": "synthetic-target",
        "DIGEST_OPAQUE_ACCOUNT_UID": "synthetic-uid",
        "DIGEST_MATRIX_TARGET_ID": "synthetic-target",
        "DIGEST_MATRIX_ACCOUNT_SCOPE": "SG",
        "DIGEST_CANDIDATES_GCS_URI": "gs://example-candidates/candidates",
        "DIGEST_STORE_TARGET": "synthetic-slot",
        "QSL_NOTIFICATION_MARKER_GCS_URI": "gs://example-markers/markers",
    }


def _projection_main(env, composer, notifications):
    fake_main = _fake_main(composer)
    fake_main.os = __import__("os")
    fake_main.unified_notifications = notifications
    return fake_main


def _route_fallback_result(monkeypatch: pytest.MonkeyPatch, http_routes, fake_main, handler, route_label):
    from longbridge_platform import notifications_runtime

    notified: list[tuple[str, str]] = []
    fake_main.t = lambda key, **_kwargs: key
    fake_main.validation_cycle_observation = SimpleNamespace(current=lambda: None)
    fake_main._notify_runtime_error = (
        lambda exc, *, route_label: notified.append((type(exc).__name__, route_label)) or False
    )
    fake_main._handle_route_runtime_error = notifications_runtime._handle_route_runtime_error
    monkeypatch.setattr(notifications_runtime, "main", fake_main)
    result = notifications_runtime._route_with_runtime_error_fallback(
        handler, success_body="OK", route_label=route_label
    )
    return result, notified


@pytest.mark.parametrize("role", ["paused", "snapshot_only"])
def test_paused_run_projects_as_a_canonical_non_run(
    monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    import os

    from longbridge_platform import http_routes

    from longbridge_platform.notifications import unified

    env = _projection_env()
    stores: dict[str, _ProjectionMemoryStore] = {}
    monkeypatch.setattr(
        unified,
        "GCSNotificationStore",
        lambda prefix: stores.setdefault(prefix, _ProjectionMemoryStore()),
    )
    recovery_calls: list[dict] = []
    monkeypatch.setattr(unified, "recover_runtime", lambda **kwargs: recovery_calls.append(kwargs))
    reporting = _ProjectionReporting(env)
    composer = _ProjectionComposer(reporting)
    fake_main = _projection_main(env, composer, unified)
    monkeypatch.setattr(http_routes, "main", fake_main)
    monkeypatch.setattr(
        "longbridge_platform.application.runtime_control_client.fetch_runtime_control_config",
        lambda **_kwargs: _decision(role),
    )

    with patch.dict(os.environ, env, clear=True):
        assert http_routes.run_strategy() is True
        assert http_routes.run_strategy() is True

    assert recovery_calls == []
    assert composer.broker_built is False
    assert all(report["dry_run"] is True for report in reporting.reports)
    assert all(
        report["summary"]["notification_digest"]["dry_run"] is True
        for report in reporting.reports
    )
    candidate = next(
        value
        for _version, value in stores[env["DIGEST_CANDIDATES_GCS_URI"]].backing.values()
    )
    rows = candidate["runs"]
    assert len(rows) == 1
    row = rows[0]
    assert row["actually_ran"] is False
    assert row["cycle_count"] == 0
    assert row["execution_status"] == "not_run"
    assert row["reason_code"] == "paused"
    assert row["status"] == "ok"

    from longbridge_platform.notifications.digest_snapshot.digest_candidates import project_reports

    qpk_row = project_reports(
        [reporting.reports[-1]],
        expected_target=json.loads(env["RUNTIME_TARGET_JSON"]),
        opaque_account_uid="synthetic-uid",
        target_id="synthetic-target",
        now=datetime.fromisoformat("2026-12-09T12:00:00+00:00"),
    )["runs"][0]
    assert (
        qpk_row["actually_ran"],
        qpk_row["cycle_count"],
        qpk_row["execution_status"],
        qpk_row["reason_code"],
        qpk_row["status"],
    ) == (False, 0, "not_run", "paused", "ok")


def test_paused_run_does_not_recover_an_active_runtime_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from longbridge_platform import http_routes

    from longbridge_platform.notifications import unified

    env = _projection_env()
    stores: dict[str, _ProjectionMemoryStore] = {}
    monkeypatch.setattr(
        unified,
        "GCSNotificationStore",
        lambda prefix: stores.setdefault(prefix, _ProjectionMemoryStore()),
    )
    marker_store = stores.setdefault(env["QSL_NOTIFICATION_MARKER_GCS_URI"], _ProjectionMemoryStore())
    seed_report = {
        "schema_version": "runtime_report.v1",
        "platform": "longbridge",
        "strategy_profile": "synthetic-core",
        "service_name": "synthetic-service",
        "runtime_target": json.loads(env["RUNTIME_TARGET_JSON"]),
        "dry_run": False,
        "run_id": "run-marker-seed",
        "started_at": "2026-12-09T00:00:00+00:00",
        "status": "ok",
    }
    event = unified.make_event(
        "real_error", env=env, report=seed_report, incident="runtime_failure:strategy_cycle:unknown"
    )
    decision, _tracker = unified.observe_incident(
        event, state="strategy_cycle", severity=1, env=env, store=marker_store
    )
    marker_key = decision.incident_key
    assert marker_store.read(marker_key)[1]["active"] is True

    reporting = _ProjectionReporting(env)
    composer = _ProjectionComposer(reporting)
    fake_main = _projection_main(env, composer, unified)
    monkeypatch.setattr(http_routes, "main", fake_main)
    monkeypatch.setattr(
        "longbridge_platform.application.runtime_control_client.fetch_runtime_control_config",
        lambda **_kwargs: _decision("paused"),
    )

    with patch.dict(os.environ, env, clear=True):
        assert http_routes.run_strategy() is True

    assert marker_store.read(marker_key)[1]["active"] is True


def test_paused_report_persistence_failure_returns_500_and_alerts(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from longbridge_platform import http_routes

    from longbridge_platform.notifications import unified

    env = _projection_env()
    reporting = _ProjectionReporting(env, persist_error=OSError("synthetic report write failure"))
    composer = _ProjectionComposer(reporting)
    fake_main = _projection_main(env, composer, unified)
    monkeypatch.setattr(http_routes, "main", fake_main)
    monkeypatch.setattr(
        "longbridge_platform.application.runtime_control_client.fetch_runtime_control_config",
        lambda **_kwargs: _decision("paused"),
    )

    with patch.dict(os.environ, env, clear=True):
        result, notified = _route_fallback_result(
            monkeypatch, http_routes, fake_main, http_routes.run_strategy, "POST /run"
        )

    assert result == ("Error", 500)
    assert ("OSError", "POST /run") in notified


def test_disabled_unified_notifications_never_write_a_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from longbridge_platform import http_routes

    from longbridge_platform.notifications import unified

    env = _projection_env(enabled=False)
    stores: dict[str, _ProjectionMemoryStore] = {}
    monkeypatch.setattr(
        unified,
        "GCSNotificationStore",
        lambda prefix: stores.setdefault(prefix, _ProjectionMemoryStore()),
    )
    reporting = _ProjectionReporting(env)
    composer = _ProjectionComposer(reporting)
    fake_main = _projection_main(env, composer, unified)
    monkeypatch.setattr(http_routes, "main", fake_main)
    monkeypatch.setattr(
        "longbridge_platform.application.runtime_control_client.fetch_runtime_control_config",
        lambda **_kwargs: _decision("paused"),
    )

    with patch.dict(os.environ, env, clear=True):
        assert http_routes.run_strategy() is True

    assert env["DIGEST_CANDIDATES_GCS_URI"] not in stores
    assert env["QSL_NOTIFICATION_MARKER_GCS_URI"] not in stores


@pytest.mark.parametrize("validation_only,route_label", [(False, "POST /run"), (True, "POST /dry-run")])
def test_adapter_init_failure_still_alerts_on_active_and_dry_run(
    monkeypatch: pytest.MonkeyPatch, validation_only: bool, route_label: str
) -> None:
    import os

    from longbridge_platform import http_routes

    from longbridge_platform.notifications import unified

    env = _projection_env(enabled=False)
    reporting = _ProjectionReporting(env)
    composer = _AdapterInitFailingComposer(reporting)
    fake_main = _projection_main(env, composer, unified)
    monkeypatch.setattr(http_routes, "main", fake_main)

    def handler():
        return http_routes.run_strategy(
            force_run=True,
            validation_only=validation_only,
            validation_label="dry_run",
        )

    with patch.dict(os.environ, env, clear=True):
        result, notified = _route_fallback_result(
            monkeypatch, http_routes, fake_main, handler, route_label
        )

    assert result == ("Error", 500)
    assert (("RuntimeError", route_label)) in notified
