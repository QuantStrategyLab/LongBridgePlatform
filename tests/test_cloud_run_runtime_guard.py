from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
from types import SimpleNamespace

from scripts import cloud_run_runtime_guard as guard
from scripts import execution_report_heartbeat as heartbeat


def test_runtime_guard_notification_language_is_configurable(monkeypatch):
    monkeypatch.setenv("NOTIFY_LANG", "zh-CN")

    assert guard._notice("runtime_guard_scheduler_log_query_failed") == "Cloud Scheduler 日志查询失败"


def _clear_runtime_guard_env(monkeypatch):
    for name in (
        "RUNTIME_GUARD_CLOUD_RUN_SERVICES",
        "CLOUD_RUN_SERVICES",
        "CLOUD_RUN_SERVICE",
        "CLOUD_RUN_SERVICE_TARGETS_JSON",
        "CLOUD_RUN_REGION",
        "RUNTIME_TARGET_ENABLED",
    ):
        monkeypatch.delenv(name, raising=False)


def test_load_services_prefers_explicit_service_over_target_list(monkeypatch):
    _clear_runtime_guard_env(monkeypatch)
    monkeypatch.setenv("CLOUD_RUN_SERVICE", "longbridge-quant-hk-service")
    monkeypatch.setenv(
        "CLOUD_RUN_SERVICE_TARGETS_JSON",
        json.dumps(
            {
                "targets": [
                    {"service": "longbridge-quant-paper-service"},
                    {"service": "longbridge-quant-sg-service"},
                ]
            }
        ),
    )

    assert guard._load_services() == ["longbridge-quant-hk-service"]


def test_load_services_falls_back_to_target_list(monkeypatch):
    _clear_runtime_guard_env(monkeypatch)
    monkeypatch.setenv(
        "CLOUD_RUN_SERVICE_TARGETS_JSON",
        json.dumps(
            {
                "targets": [
                    {"service": "longbridge-quant-paper-service"},
                    {"runtime_target": {"service_name": "longbridge-quant-sg-service"}},
                ]
            }
        ),
    )

    assert guard._load_services() == [
        "longbridge-quant-paper-service",
        "longbridge-quant-sg-service",
    ]


def test_cloud_run_log_filter_includes_region_when_available():
    log_filter = guard._cloud_run_log_filter(
        "longbridge-quant-paper-service",
        "2026-07-01T12:00:00Z",
        "asia-east1",
    )

    assert 'resource.labels.service_name="longbridge-quant-paper-service"' in log_filter
    assert 'resource.labels.location="asia-east1"' in log_filter
    assert 'timestamp >= "2026-07-01T12:00:00Z"' in log_filter


def test_scheduler_job_pattern_includes_service_alias():
    pattern = guard._scheduler_job_pattern_for_services(["longbridge-quant-hk-service"])

    assert re.search(pattern, "longbridge-quant-hk-service-scheduler")
    assert re.search(pattern, "longbridge-quant-hk-scheduler")
    assert not re.search(pattern, "longbridge-quant-sg-scheduler")


def test_telegram_token_falls_back_to_secret_manager(monkeypatch):
    monkeypatch.delenv("TELEGRAM_TOKEN", raising=False)
    monkeypatch.delenv("TG_TOKEN", raising=False)
    monkeypatch.setenv("TELEGRAM_TOKEN_SECRET_NAME", "platform-telegram-token")
    monkeypatch.setenv("GCP_PROJECT_ID", "fake-project")
    observed = {}

    def fake_run_gcloud(command):
        observed["command"] = command
        return subprocess.CompletedProcess(command, 0, stdout="secret-token\n", stderr="")

    monkeypatch.setattr(guard, "_run_gcloud", fake_run_gcloud)

    assert guard._telegram_token() == "secret-token"
    assert observed["command"] == [
        "gcloud",
        "secrets",
        "versions",
        "access",
        "latest",
        "--secret",
        "platform-telegram-token",
        "--project",
        "fake-project",
    ]


def test_cloud_run_log_query_retries_transient_google_error(monkeypatch):
    attempts = []
    sleeps = []

    def fake_run_gcloud(command):
        attempts.append(command)
        if len(attempts) == 1:
            return subprocess.CompletedProcess(
                command,
                1,
                stdout="",
                stderr='HttpError: {"error": {"code": 500, "status": "INTERNAL"}}',
            )
        return subprocess.CompletedProcess(command, 0, stdout="[]", stderr="")

    monkeypatch.setenv("RUNTIME_GUARD_LOG_QUERY_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("RUNTIME_GUARD_LOG_QUERY_RETRY_SECONDS", "0")
    monkeypatch.setattr(guard, "_run_gcloud", fake_run_gcloud)
    monkeypatch.setattr(guard.time, "sleep", lambda seconds: sleeps.append(seconds))

    assert guard._run_gcloud_logging("project-1", 'resource.type="cloud_run_revision"', 10) == []
    assert len(attempts) == 2
    assert sleeps == [0.0]


def test_cloud_run_log_query_does_not_retry_permission_error(monkeypatch):
    attempts = []

    def fake_run_gcloud(command):
        attempts.append(command)
        return subprocess.CompletedProcess(
            command,
            1,
            stdout="",
            stderr="ERROR: permission_denied (403)",
        )

    monkeypatch.setattr(guard, "_run_gcloud", fake_run_gcloud)

    try:
        guard._run_gcloud_logging("project-1", 'resource.type="cloud_run_revision"', 10)
    except RuntimeError as exc:
        assert "permission_denied" in str(exc)
    else:
        raise AssertionError("permission errors must fail without retry")
    assert len(attempts) == 1


def test_heartbeat_activity_label_identifies_no_trade_and_rebalance():
    assert heartbeat._report_activity_label(
        {"summary": {"execution_status": "no_action", "action_done": False, "broker_submission_done": False}}
    ) == "no trade"
    assert heartbeat._report_activity_label(
        {"summary": {"action_done": True, "broker_submission_done": True}}
    ) == "rebalance action recorded"


def test_heartbeat_scanner_does_not_send_delayed_success(monkeypatch):
    sent = []
    monkeypatch.setattr(heartbeat, "_send_telegram", lambda message: sent.append(message) or True)
    monkeypatch.setenv("RUNTIME_HEARTBEAT_NOTIFY_ON_SUCCESS", "true")
    heartbeat._notify_normal_heartbeat("LongBridge SG", "no trade")
    assert sent == []


def test_cloud_run_log_since_uses_latest_ready_revision(monkeypatch):
    monkeypatch.setenv("CLOUD_RUN_REGION", "us-central1")
    observed = []

    def fake_run_gcloud(command):
        observed.append(command)
        if command[1:4] == ["run", "services", "describe"]:
            payload = {"status": {"latestReadyRevisionName": "longbridge-quant-hk-service-00002"}}
        else:
            payload = {"metadata": {"creationTimestamp": "2026-07-01T06:50:04.123Z"}}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(guard, "_run_gcloud", fake_run_gcloud)

    fallback = dt.datetime(2026, 7, 1, 6, 0, tzinfo=dt.timezone.utc)
    result = guard._cloud_run_log_since("fake-project", "longbridge-quant-hk-service", fallback)

    assert result == dt.datetime(2026, 7, 1, 6, 50, 4, 123000, tzinfo=dt.timezone.utc)
    assert observed[0] == [
        "gcloud",
        "run",
        "services",
        "describe",
        "longbridge-quant-hk-service",
        "--project",
        "fake-project",
        "--region",
        "us-central1",
        "--format=json",
    ]
    assert observed[1][1:5] == ["run", "revisions", "describe", "longbridge-quant-hk-service-00002"]


def test_region_for_service_prefers_target_region(monkeypatch):
    monkeypatch.setenv("CLOUD_RUN_REGION", "us-central1")
    monkeypatch.setenv(
        "CLOUD_RUN_SERVICE_TARGETS_JSON",
        json.dumps(
            {
                "targets": [
                    {"service": "longbridge-quant-hk-service", "region": "asia-east1"},
                ]
            }
        ),
    )

    assert guard._region_for_service("longbridge-quant-hk-service") == "asia-east1"


def test_load_services_ignores_disabled_runtime_targets(monkeypatch):
    monkeypatch.delenv("RUNTIME_GUARD_CLOUD_RUN_SERVICES", raising=False)
    monkeypatch.delenv("CLOUD_RUN_SERVICES", raising=False)
    monkeypatch.delenv("CLOUD_RUN_SERVICE", raising=False)
    monkeypatch.setenv(
        "CLOUD_RUN_SERVICE_TARGETS_JSON",
        json.dumps(
            {
                "targets": [
                    {"service": "enabled-service", "RUNTIME_TARGET_ENABLED": "true"},
                    {"service": "disabled-service", "RUNTIME_TARGET_ENABLED": "false"},
                    {"service": "disabled-lower-service", "runtime_target_enabled": "false"},
                ]
            }
        ),
    )

    assert guard._load_services() == ["enabled-service"]


def test_scheduler_entry_since_uses_matching_service_revision_window():
    fallback = dt.datetime(2026, 7, 1, 1, 0, tzinfo=dt.timezone.utc)
    service_since = dt.datetime(2026, 7, 1, 2, 0, tzinfo=dt.timezone.utc)
    entry = {"resource": {"labels": {"job_id": "enabled-service-scheduler"}}}

    assert (
        guard._scheduler_entry_since(entry, {"enabled-service": service_since}, fallback)
        == service_since
    )
    assert (
        guard._scheduler_entry_since(entry, {"other-service": service_since}, fallback)
        == fallback
    )


def test_scheduler_failure_matching_cloud_run_failure_is_duplicate():
    scheduler_entry = {
        "timestamp": "2026-07-29T19:45:03Z",
        "resource": {"labels": {"job_id": "test-scheduler"}},
    }
    cloud_run_failures = {
        "test-service": [
            {
                "timestamp": "2026-07-29T19:45:01Z",
                "resource": {"labels": {"service_name": "test-service"}},
            }
        ]
    }

    assert guard._is_duplicate_scheduler_failure(
        scheduler_entry,
        cloud_run_failures,
    )


def test_scheduler_failure_for_other_service_is_not_duplicate():
    scheduler_entry = {
        "timestamp": "2026-07-29T19:45:03Z",
        "resource": {"labels": {"job_id": "other-platform-scheduler"}},
    }
    cloud_run_failures = {
        "test-service": [
            {
                "timestamp": "2026-07-29T19:45:01Z",
                "resource": {"labels": {"service_name": "test-service"}},
            }
        ]
    }

    assert not guard._is_duplicate_scheduler_failure(
        scheduler_entry,
        cloud_run_failures,
    )


def test_services_without_success_are_reported_individually():
    assert guard._services_without_success(
        ["healthy-service", "silent-service"],
        {"healthy-service": 1, "silent-service": 0},
        {"healthy-service", "silent-service"},
    ) == ["silent-service"]


def test_monitor_dispatch_capacity_warning_is_not_failure_by_default(monkeypatch):
    monkeypatch.delenv("RUNTIME_GUARD_IGNORE_MONITOR_DISPATCH_CAPACITY_WARNINGS", raising=False)
    entry = {
        "severity": "WARNING",
        "httpRequest": {
            "status": 429,
            "requestUrl": "https://example.run.app/monitor-dispatch",
        },
        "textPayload": "The request was aborted because there was no available instance.",
    }

    assert guard._is_failure(entry) is False


def test_monitor_dispatch_capacity_warning_can_be_counted(monkeypatch):
    monkeypatch.setenv("RUNTIME_GUARD_IGNORE_MONITOR_DISPATCH_CAPACITY_WARNINGS", "false")
    entry = {
        "severity": "WARNING",
        "httpRequest": {
            "status": 429,
            "requestUrl": "https://example.run.app/monitor-dispatch",
        },
        "textPayload": "The request was aborted because there was no available instance.",
    }

    assert guard._is_failure(entry) is True


def test_strategy_request_capacity_warning_still_fails(monkeypatch):
    monkeypatch.delenv("RUNTIME_GUARD_IGNORE_MONITOR_DISPATCH_CAPACITY_WARNINGS", raising=False)
    entry = {
        "severity": "WARNING",
        "httpRequest": {
            "status": 429,
            "requestUrl": "https://example.run.app/dry-run",
        },
        "textPayload": "The request was aborted because there was no available instance.",
    }

    assert guard._is_failure(entry) is True


def test_scheduler_job_matching_rejects_prefixed_service_names():
    pattern = guard._scheduler_job_pattern_for_services(["test-service"])
    entry = {
        "timestamp": "2026-07-29T19:45:03Z",
        "resource": {
            "labels": {"job_id": "test-secondary-service-scheduler"}
        },
    }
    failures = {
        "test-service": [{"timestamp": "2026-07-29T19:45:01Z"}],
    }
    fallback = dt.datetime(2026, 7, 29, 19, 0, tzinfo=dt.timezone.utc)
    service_since = dt.datetime(2026, 7, 29, 19, 30, tzinfo=dt.timezone.utc)

    assert not re.search(pattern, "test-secondary-service-scheduler")
    assert guard._scheduler_entry_since(
        entry,
        {"test-service": service_since},
        fallback,
    ) == fallback
    assert guard._is_duplicate_scheduler_failure(entry, failures) is False


def test_explicit_disabled_service_is_removed_using_target_defaults(monkeypatch):
    _clear_runtime_guard_env(monkeypatch)
    monkeypatch.setenv("CLOUD_RUN_SERVICES", "enabled-service,disabled-service")
    monkeypatch.setenv(
        "CLOUD_RUN_SERVICE_TARGETS_JSON",
        json.dumps(
            {
                "defaults": {"runtime_target_enabled": False},
                "targets": [
                    {
                        "service": "enabled-service",
                        "runtime_target_enabled": True,
                    },
                    {"service": "disabled-service"},
                ],
            }
        ),
    )

    assert guard._load_services() == ["enabled-service"]


def test_enabled_runtime_target_with_empty_services_is_configuration_failure(monkeypatch):
    _clear_runtime_guard_env(monkeypatch)
    monkeypatch.delenv("RUNTIME_TARGET_ENABLED", raising=False)
    monkeypatch.setenv("RUNTIME_TARGET_ENABLED", "true")

    assert guard._load_services() == []
    assert guard._enabled_runtime_target_configured() is True
    issues: list[str] = []
    details: list[str] = []
    guard._record_missing_monitor_services([], issues, details)
    assert issues == [guard._notice("runtime_guard_service_configuration_error")]
    assert details
    assert "secret" not in details[0].lower()
    assert "token" not in details[0].lower()


def test_disabled_runtime_target_with_empty_services_stays_compatible(monkeypatch):
    _clear_runtime_guard_env(monkeypatch)
    monkeypatch.delenv("RUNTIME_TARGET_ENABLED", raising=False)
    monkeypatch.setenv(
        "CLOUD_RUN_SERVICE_TARGETS_JSON",
        json.dumps(
            {
                "targets": [
                    {"service": "disabled-service", "RUNTIME_TARGET_ENABLED": "false"},
                ]
            }
        ),
    )

    assert guard._load_services() == []
    assert guard._enabled_runtime_target_configured() is False
    issues: list[str] = []
    details: list[str] = []
    guard._record_missing_monitor_services([], issues, details)
    assert issues == []
    assert details == []


def test_enabled_target_filtered_to_empty_services_is_configuration_failure(monkeypatch):
    _clear_runtime_guard_env(monkeypatch)
    monkeypatch.delenv("RUNTIME_TARGET_ENABLED", raising=False)
    monkeypatch.setenv("CLOUD_RUN_SERVICES", "disabled-service")
    monkeypatch.setenv(
        "CLOUD_RUN_SERVICE_TARGETS_JSON",
        json.dumps(
            {
                "targets": [
                    {"service": "enabled-service", "RUNTIME_TARGET_ENABLED": "true"},
                    {"service": "disabled-service", "RUNTIME_TARGET_ENABLED": "false"},
                ]
            }
        ),
    )

    assert guard._load_services() == []
    assert guard._enabled_runtime_target_configured() is True
    issues: list[str] = []
    details: list[str] = []
    guard._record_missing_monitor_services([], issues, details)
    assert issues
    assert details


def test_valid_monitor_services_skip_empty_configuration_issue(monkeypatch):
    _clear_runtime_guard_env(monkeypatch)
    monkeypatch.delenv("RUNTIME_TARGET_ENABLED", raising=False)
    monkeypatch.setenv(
        "CLOUD_RUN_SERVICE_TARGETS_JSON",
        json.dumps(
            {
                "targets": [
                    {"service": "enabled-service", "RUNTIME_TARGET_ENABLED": "true"},
                ]
            }
        ),
    )

    services = guard._load_services()
    assert services == ["enabled-service"]
    issues: list[str] = []
    details: list[str] = []
    guard._record_missing_monitor_services(services, issues, details)
    assert issues == []
    assert details == []


def test_absent_enabled_configuration_keeps_empty_services_compatible(monkeypatch):
    _clear_runtime_guard_env(monkeypatch)
    monkeypatch.delenv("RUNTIME_TARGET_ENABLED", raising=False)

    assert guard._load_services() == []
    assert guard._enabled_runtime_target_configured() is False
    issues: list[str] = []
    details: list[str] = []
    guard._record_missing_monitor_services([], issues, details)
    assert issues == []
    assert details == []


def test_runtime_guard_keeps_provider_audit_payload_out_of_notification(monkeypatch):
    monkeypatch.setenv("GCP_PROJECT_ID", "synthetic-project")
    monkeypatch.setenv("NOTIFY_LANG", "zh")
    monkeypatch.setenv("RUNTIME_GUARD_CHECK_SCHEDULER", "false")
    monkeypatch.setenv("RUNTIME_GUARD_IGNORE_PRE_READY_REVISION_LOGS", "false")
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://example.test")
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/runtime")
    monkeypatch.setenv("GITHUB_RUN_ID", "1")
    monkeypatch.setattr(guard, "_load_services", lambda: ["synthetic-service"])
    monkeypatch.setattr(guard, "_run_gcloud_logging", lambda *args: [{
        "severity": "ERROR",
        "protoPayload": {"@type": "google.cloud.audit.AuditLog", "authenticationInfo": {"principalEmail": "example@example.test"}},
    }])
    monkeypatch.setattr(guard.alert_dedupe, "decide", lambda **kwargs: SimpleNamespace(send=True, log_line=lambda: "synthetic-decision"))
    messages = []
    monkeypatch.setattr(guard, "_send_telegram", lambda message: messages.append(message) or True)

    assert guard.main() == 1
    assert len(messages) == 1
    assert "失败日志" in messages[0]
    assert "https://example.test/example/runtime/actions/runs/1" in messages[0]
    assert "AuditLog" not in messages[0]
    assert "principalEmail" not in messages[0]
    assert "example@example.test" not in messages[0]


def test_main_alerts_when_enabled_target_has_no_monitorable_services(monkeypatch):
    monkeypatch.setenv("GCP_PROJECT_ID", "example-project")
    monkeypatch.setenv("NOTIFY_LANG", "en")
    monkeypatch.setenv("RUNTIME_TARGET_ENABLED", "true")
    monkeypatch.delenv("CLOUD_RUN_SERVICE", raising=False)
    monkeypatch.delenv("CLOUD_RUN_SERVICES", raising=False)
    monkeypatch.delenv("RUNTIME_GUARD_CLOUD_RUN_SERVICES", raising=False)
    monkeypatch.setenv("CLOUD_RUN_SERVICE_TARGETS_JSON", '{"targets": [{"enabled": true}]}')
    monkeypatch.setenv("RUNTIME_GUARD_CHECK_SCHEDULER", "false")
    monkeypatch.setattr(
        guard.alert_dedupe,
        "decide",
        lambda **kwargs: SimpleNamespace(send=True, log_line=lambda: "synthetic-decision"),
    )
    messages = []
    monkeypatch.setattr(guard, "_send_telegram", lambda message: messages.append(message) or True)

    assert guard.main() == 1
    assert len(messages) == 1
    assert "configuration" in messages[0].lower() or "service" in messages[0].lower()
