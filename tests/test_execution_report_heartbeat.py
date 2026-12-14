import subprocess
import datetime as dt
import json
import os
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WORKFLOW = ROOT / ".github/workflows/execution-report-heartbeat.yml"

from scripts import execution_report_heartbeat as heartbeat  # noqa: E402


def test_account_history_workflow_only_reads_and_masks_protected_source_binding():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "vars.ACCOUNT_HISTORY_EXPECTED_SOURCE_BINDING_ID" not in workflow
    assert "vars.ACCOUNT_HISTORY_SERVICE_URL" not in workflow
    assert "${{ secrets.ACCOUNT_HISTORY_EXPECTED_SOURCE_BINDING_ID }}" in workflow
    assert "printf '::add-mask::%s\\n' \"$ACCOUNT_HISTORY_EXPECTED_SOURCE_BINDING_ID\"" in workflow
    record_step = workflow[workflow.index("name: Record and sync daily account snapshot") :]
    assert record_step.index("printf '::add-mask::%s\\n'") < record_step.index(
        "uv run --no-sync python scripts/record_daily_account_snapshot.py"
    )


def test_record_step_passes_runtime_bucket_that_the_expected_prefix_is_built_from():
    # record_daily_account_snapshot derives its expected GCS prefix from QSL_RUNTIME_BUCKET.
    # Without it the prefix is "gs:///..." and every scheduled run fails with config_invalid.
    workflow = WORKFLOW.read_text(encoding="utf-8")
    start = workflow.index("name: Record and sync daily account snapshot")
    step = workflow[start : workflow.index("      - name:", start + 1)]
    assert "QSL_RUNTIME_BUCKET: ${{ secrets.QSL_DIGEST_BUCKET }}" in step
    assert "ACCOUNT_HISTORY_GCS_PREFIX: ${{ vars.ACCOUNT_HISTORY_GCS_PREFIX }}" in step


def test_expected_account_history_prefix_follows_runtime_bucket(monkeypatch):
    import importlib

    from scripts import record_daily_account_snapshot as recorder

    try:
        monkeypatch.delenv("QSL_RUNTIME_BUCKET")
        assert importlib.reload(recorder)._EXPECTED_GCS_PREFIX == "gs:///longbridge/account_snapshots"
        monkeypatch.setenv("QSL_RUNTIME_BUCKET", "example-runtime-bucket")
        assert importlib.reload(recorder)._EXPECTED_GCS_PREFIX == (
            "gs://example-runtime-bucket/longbridge/account_snapshots"
        )
    finally:
        monkeypatch.setenv("QSL_RUNTIME_BUCKET", "example-runtime-bucket")
        importlib.reload(recorder)


def test_sg_permission_inspection_is_opt_in_target_limited_and_skips_pipeline():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "inspect_sg_probe_permissions:" in workflow
    assert "type: boolean" in workflow
    assert "default: false" in workflow
    assert "default: \"all\"" in workflow
    assert '"$INSPECT_SG_PROBE_PERMISSIONS" == \'true\' && "$MATRIX_TARGET" != \'sg\'' in workflow
    assert workflow.index("SG probe permission inspection requires target=sg") < workflow.index(
        "python3 scripts/render_runtime_target_matrix.py"
    )
    assert "name: Inspect SG probe project permissions" in workflow
    assert "if: ${{ env.INSPECT_SG_PROBE_PERMISSIONS == 'true' }}" in workflow
    assert workflow.index("name: Inspect SG probe project permissions") < workflow.index(
        "name: Record and sync daily account snapshot"
    )
    assert "python scripts/record_daily_account_snapshot.py --inspect-sg-probe-permissions" in workflow
    assert "env.INSPECT_SG_PROBE_PERMISSIONS != 'true'" in workflow
    assert "name: Check recent execution report\n        if: ${{ !inputs.snapshot_only && env.INSPECT_SG_PROBE_PERMISSIONS != 'true' }}" in workflow


def test_archive_inspection_is_manual_target_limited_and_skips_heartbeat_job():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "inspect_sg_account_snapshot:" in workflow
    assert "inspect_paper_account_snapshot:" in workflow
    assert "snapshot_triggered_at:" in workflow
    assert "snapshot_inspection_completed_at:" in workflow
    assert workflow.count("default: false") >= 2
    assert "INSPECT_SG_ACCOUNT_SNAPSHOT" in workflow
    assert "INSPECT_PAPER_ACCOUNT_SNAPSHOT" in workflow
    assert '"$INSPECT_SG_ACCOUNT_SNAPSHOT" == \'true\' && ( "$MATRIX_TARGET" != \'sg\' || "$INSPECT_SG_PROBE_PERMISSIONS" == \'true\' )' in workflow
    assert '"$INSPECT_PAPER_ACCOUNT_SNAPSHOT" == \'true\' && ( "$MATRIX_TARGET" != \'paper\' || "$INSPECT_SG_PROBE_PERMISSIONS" == \'true\' )' in workflow
    assert '"$INSPECT_SG_ACCOUNT_SNAPSHOT" == \'true\' && "$INSPECT_PAPER_ACCOUNT_SNAPSHOT" == \'true\'' in workflow
    assert "heartbeat:\n    needs: resolve-matrix\n    if: ${{ needs.resolve-matrix.result == 'success' && (github.event_name != 'workflow_dispatch' || (inputs.inspect_sg_account_snapshot != true && inputs.inspect_paper_account_snapshot != true)) }}" in workflow
    job = workflow[workflow.index("  inspect-account-snapshot:") :]
    assert "github.event_name == 'workflow_dispatch' && ((inputs.inspect_sg_account_snapshot == true && inputs.target == 'sg') || (inputs.inspect_paper_account_snapshot == true && inputs.target == 'paper'))" in job
    assert "environment: ${{ matrix.target.environment }}" in job
    assert "ACCOUNT_HISTORY_TARGET_ID: ${{ matrix.target.id }}" in job
    assert "ACCOUNT_HISTORY_EXPECTED_SCOPE: ${{ matrix.target.label }}" in job
    assert "ACCOUNT_HISTORY_EXPECTED_SOURCE_BINDING_ID: ${{ secrets.ACCOUNT_HISTORY_EXPECTED_SOURCE_BINDING_ID }}" in job
    assert "--inspect-archived-account-snapshot --target \"$ACCOUNT_HISTORY_TARGET_ID\" --triggered-at \"$ACCOUNT_HISTORY_INSPECTION_TRIGGERED_AT\"" in job
    assert "--completed-at \"$ACCOUNT_HISTORY_INSPECTION_COMPLETED_AT\"" in job
    assert "cloudscheduler" not in job.lower()
    assert "ACCOUNT_FACTS_SYNC_TOKEN" not in job


def _clear_runtime_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith("RUNTIME_HEARTBEAT_") or name in {
            "CLOUD_RUN_SERVICE",
            "CLOUD_RUN_SERVICES",
            "CLOUD_RUN_SERVICE_TARGETS_JSON",
            "EXECUTION_REPORT_GCS_URI",
            "FIRSTRADE_GCS_STATE_BUCKET",
            "FIRSTRADE_STATE_PREFIX",
            "GCP_PROJECT_ID",
            "GOOGLE_CLOUD_PROJECT",
            "RUNTIME_TARGET_ENABLED",
            "RUNTIME_TARGET_JSON",
        }:
            monkeypatch.delenv(name, raising=False)


def test_explicit_required_services_override_target_derived_services(monkeypatch):
    _clear_runtime_env(monkeypatch)
    monkeypatch.setenv("RUNTIME_HEARTBEAT_REQUIRED_SERVICES", "svc-daily-a,svc-daily-b")
    monkeypatch.setenv(
        "CLOUD_RUN_SERVICE_TARGETS_JSON",
        json.dumps(
            {
                "targets": [
                    {"service": "svc-daily-a"},
                    {"service": "svc-monthly"},
                ]
            }
        ),
    )

    assert heartbeat._load_required_services() == ["svc-daily-a", "svc-daily-b"]


def test_required_services_fall_back_to_cloud_run_targets(monkeypatch):
    _clear_runtime_env(monkeypatch)
    monkeypatch.setenv(
        "CLOUD_RUN_SERVICE_TARGETS_JSON",
        json.dumps(
            {
                "targets": [
                    {"service": "svc-a"},
                    {"runtime_target": {"service_name": "svc-b"}},
                    {"service": "svc-a"},
                ]
            }
        ),
    )

    assert heartbeat._load_required_services() == ["svc-a", "svc-b"]


def test_target_derived_required_services_respect_scope_and_enabled_flag(monkeypatch):
    _clear_runtime_env(monkeypatch)
    monkeypatch.setenv("RUNTIME_HEARTBEAT_ACCOUNT_SCOPE", "SG")
    monkeypatch.setenv("CLOUD_RUN_SERVICE", "longbridge-quant-sg-service")
    monkeypatch.setenv(
        "CLOUD_RUN_SERVICE_TARGETS_JSON",
        json.dumps(
            {
                "targets": [
                    {
                        "service": "longbridge-quant-sg-service",
                        "account_scope": "SG",
                        "runtime_target_enabled": "true",
                    },
                    {
                        "service": "longbridge-quant-hk-service",
                        "account_scope": "HK",
                        "runtime_target_enabled": "false",
                    },
                    {
                        "service": "longbridge-quant-paper-service",
                        "account_scope": "PAPER",
                        "runtime_target_enabled": "true",
                    },
                ]
            }
        ),
    )

    assert heartbeat._load_required_services() == ["longbridge-quant-sg-service"]


def test_disabled_target_removes_matching_cloud_run_service_candidate(monkeypatch):
    _clear_runtime_env(monkeypatch)
    monkeypatch.setenv("RUNTIME_HEARTBEAT_ACCOUNT_SCOPE", "HK")
    monkeypatch.setenv("CLOUD_RUN_SERVICE", "longbridge-quant-hk-service")
    monkeypatch.setenv(
        "CLOUD_RUN_SERVICE_TARGETS_JSON",
        json.dumps(
            {
                "targets": [
                    {
                        "service": "longbridge-quant-hk-service",
                        "account_scope": "HK",
                        "runtime_target_enabled": "false",
                    }
                ]
            }
        ),
    )

    assert heartbeat._load_required_services() == []


def test_explicit_required_services_skip_disabled_targets(monkeypatch):
    _clear_runtime_env(monkeypatch)
    monkeypatch.setenv(
        "RUNTIME_HEARTBEAT_REQUIRED_SERVICES",
        "longbridge-enabled-service,longbridge-disabled-service",
    )
    monkeypatch.setenv(
        "CLOUD_RUN_SERVICE_TARGETS_JSON",
        json.dumps(
            {
                "defaults": {"runtime_target_enabled": "false"},
                "targets": [
                    {
                        "service": "longbridge-enabled-service",
                        "runtime_target_enabled": "true",
                    },
                    {
                        "service": "longbridge-disabled-service",
                    },
                ]
            }
        ),
    )

    assert heartbeat._load_required_services() == ["longbridge-enabled-service"]


def test_all_explicit_required_services_disabled_skips(monkeypatch):
    _clear_runtime_env(monkeypatch)
    monkeypatch.setenv("RUNTIME_HEARTBEAT_REQUIRED_SERVICES", "longbridge-disabled-service")
    monkeypatch.setenv(
        "CLOUD_RUN_SERVICE_TARGETS_JSON",
        json.dumps(
            {
                "targets": [
                    {
                        "service": "longbridge-disabled-service",
                        "runtime_target_enabled": "false",
                    }
                ]
            }
        ),
    )

    required, skip_reason, scheduler_checked = heartbeat._resolve_required_services(
        project="project-1",
        since=dt.datetime(2026, 6, 20, 0, 0, tzinfo=dt.timezone.utc),
        now=dt.datetime(2026, 6, 20, 1, 0, tzinfo=dt.timezone.utc),
    )

    assert required == []
    assert skip_reason == "all explicitly required heartbeat services are disabled"
    assert scheduler_checked is False


def test_scheduler_aware_required_services_only_include_due_main_schedulers(monkeypatch):
    _clear_runtime_env(monkeypatch)
    monkeypatch.setenv(
        "CLOUD_RUN_SERVICE_TARGETS_JSON",
        json.dumps(
            {
                "targets": [
                    {"service": "svc-daily"},
                    {"service": "svc-monthly"},
                ]
            }
        ),
    )
    monkeypatch.setattr(
        heartbeat,
        "_list_scheduler_jobs",
        lambda **_kwargs: [
            {
                "state": "ENABLED",
                "schedule": "45 15 * * 1-5",
                "timeZone": "America/New_York",
                "httpTarget": {"uri": "https://svc-daily.example.run.app/"},
            },
            {
                "state": "ENABLED",
                "schedule": "45 15 26 * *",
                "timeZone": "America/New_York",
                "httpTarget": {"uri": "https://svc-monthly.example.run.app/"},
            },
            {
                "state": "ENABLED",
                "schedule": "35 9,15 25-30 * *",
                "timeZone": "America/New_York",
                "httpTarget": {"uri": "https://svc-monthly.example.run.app/probe"},
            },
        ],
    )

    required = heartbeat._load_required_services(
        project="project-1",
        since=dt.datetime(2026, 6, 5, 0, 0, tzinfo=dt.timezone.utc),
        now=dt.datetime(2026, 6, 6, 2, 0, tzinfo=dt.timezone.utc),
    )

    assert required == ["svc-daily"]


def test_scheduler_aware_required_services_include_monthly_service_when_due(monkeypatch):
    _clear_runtime_env(monkeypatch)
    monkeypatch.setenv(
        "CLOUD_RUN_SERVICE_TARGETS_JSON",
        json.dumps({"targets": [{"service": "svc-monthly"}]}),
    )
    monkeypatch.setattr(
        heartbeat,
        "_list_scheduler_jobs",
        lambda **_kwargs: [
            {
                "state": "ENABLED",
                "schedule": "45 15 26 * *",
                "timeZone": "America/New_York",
                "httpTarget": {"uri": "https://svc-monthly.example.run.app/"},
            },
        ],
    )

    required = heartbeat._load_required_services(
        project="project-1",
        since=dt.datetime(2026, 6, 26, 19, 0, tzinfo=dt.timezone.utc),
        now=dt.datetime(2026, 6, 26, 20, 0, tzinfo=dt.timezone.utc),
    )

    assert required == ["svc-monthly"]


def test_scheduler_aware_required_services_fall_back_to_named_scheduler_describe(monkeypatch):
    _clear_runtime_env(monkeypatch)
    monkeypatch.setenv("CLOUD_RUN_SERVICE", "svc-monthly")
    monkeypatch.setattr(
        heartbeat,
        "_list_scheduler_jobs",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("cloudscheduler.jobs.list denied")),
    )
    monkeypatch.setattr(
        heartbeat,
        "_describe_scheduler_job",
        lambda job_name, **_kwargs: {
            "state": "ENABLED",
            "schedule": "45 15 1-7 * *",
            "timeZone": "America/New_York",
            "httpTarget": {"uri": "https://svc-monthly.example.run.app/"},
        }
        if job_name == "svc-monthly-scheduler"
        else None,
    )

    required, skip_reason, scheduler_checked = heartbeat._resolve_required_services(
        project="project-1",
        since=dt.datetime(2026, 6, 10, 0, 0, tzinfo=dt.timezone.utc),
        now=dt.datetime(2026, 6, 10, 2, 0, tzinfo=dt.timezone.utc),
    )

    assert required == []
    assert skip_reason and "no configured Cloud Scheduler main job was due" in skip_reason
    assert scheduler_checked is True


def test_scheduler_aware_named_fallback_uses_service_alias(monkeypatch):
    _clear_runtime_env(monkeypatch)
    monkeypatch.setenv("CLOUD_RUN_SERVICE", "longbridge-quant-hk-service")
    monkeypatch.setattr(
        heartbeat,
        "_list_scheduler_jobs",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("cloudscheduler.jobs.list denied")),
    )
    requested_job_names = []

    def fake_describe_scheduler_job(job_name, **_kwargs):
        requested_job_names.append(job_name)
        if job_name != "longbridge-quant-hk-scheduler":
            return None
        return {
            "state": "ENABLED",
            "schedule": "45 15 1-7 * *",
            "timeZone": "Asia/Hong_Kong",
            "httpTarget": {"uri": "https://longbridge-quant-hk-service.example.run.app/"},
        }

    monkeypatch.setattr(heartbeat, "_describe_scheduler_job", fake_describe_scheduler_job)

    required, skip_reason, scheduler_checked = heartbeat._resolve_required_services(
        project="project-1",
        since=dt.datetime(2026, 6, 10, 0, 0, tzinfo=dt.timezone.utc),
        now=dt.datetime(2026, 6, 10, 2, 0, tzinfo=dt.timezone.utc),
    )

    assert requested_job_names == [
        "longbridge-quant-hk-service-scheduler",
        "longbridge-quant-hk-scheduler",
    ]
    assert required == []
    assert skip_reason and "no configured Cloud Scheduler main job was due" in skip_reason
    assert scheduler_checked is True


def test_main_skips_when_no_scheduler_main_job_is_due(monkeypatch, capsys):
    _clear_runtime_env(monkeypatch)
    monkeypatch.setenv("GCP_PROJECT_ID", "fake-project")
    monkeypatch.setenv("RUNTIME_HEARTBEAT_NAME", "Monthly runtime")
    monkeypatch.setenv("RUNTIME_HEARTBEAT_REPORT_PLATFORM", "longbridge")
    monkeypatch.setenv("CLOUD_RUN_SERVICE", "longbridge-monthly-service")
    monkeypatch.setenv("RUNTIME_HEARTBEAT_GCS_URIS", "gs://bucket/execution-reports")
    monkeypatch.setattr(
        heartbeat,
        "_list_scheduler_jobs",
        lambda **_kwargs: [
            {
                "state": "ENABLED",
                "schedule": "45 15 1-7 * *",
                "timeZone": "America/New_York",
                "httpTarget": {"uri": "https://longbridge-monthly-service.example.run.app/"},
            },
        ],
    )
    monkeypatch.setattr(
        heartbeat,
        "_list_gcs_objects",
        lambda *_args, **_kwargs: pytest.fail("GCS should not be queried when no scheduler job is due"),
    )

    result = heartbeat.main(now=dt.datetime(2026, 6, 10, 1, 35, tzinfo=dt.timezone.utc))

    assert result == 0
    output = capsys.readouterr().out
    assert "Execution report heartbeat skipped for Monthly runtime" in output
    assert "no configured Cloud Scheduler main job was due" in output


def test_main_skips_when_runtime_target_is_disabled(monkeypatch, capsys):
    _clear_runtime_env(monkeypatch)
    monkeypatch.setenv("RUNTIME_HEARTBEAT_NAME", "Disabled runtime")
    monkeypatch.setenv("RUNTIME_TARGET_ENABLED", "false")
    monkeypatch.setattr(
        heartbeat,
        "_list_gcs_objects",
        lambda *_args, **_kwargs: pytest.fail("GCS should not be queried for disabled targets"),
    )

    result = heartbeat.main(now=dt.datetime(2026, 6, 20, 1, 35, tzinfo=dt.timezone.utc))

    assert result == 0
    output = capsys.readouterr().out
    assert "Execution report heartbeat skipped for Disabled runtime" in output
    assert "runtime target is disabled" in output


def test_main_skips_when_runtime_target_json_is_disabled(monkeypatch, capsys):
    _clear_runtime_env(monkeypatch)
    monkeypatch.setenv("RUNTIME_HEARTBEAT_NAME", "Disabled runtime")
    monkeypatch.setenv(
        "RUNTIME_TARGET_JSON",
        json.dumps({"runtime_target_enabled": False}),
    )
    monkeypatch.setattr(
        heartbeat,
        "_list_gcs_objects",
        lambda *_args, **_kwargs: pytest.fail("GCS should not be queried for disabled targets"),
    )

    result = heartbeat.main(now=dt.datetime(2026, 6, 20, 23, 10, tzinfo=dt.timezone.utc))

    assert result == 0
    output = capsys.readouterr().out
    assert "Execution report heartbeat skipped for Disabled runtime" in output
    assert "runtime target is disabled" in output


def test_main_skips_outside_runtime_target_scheduler_day_for_scoped_target(
    monkeypatch,
    capsys,
):
    _clear_runtime_env(monkeypatch)
    monkeypatch.setenv("RUNTIME_HEARTBEAT_NAME", "LongBridge PAPER runtime")
    monkeypatch.setenv("RUNTIME_HEARTBEAT_ACCOUNT_SCOPE", "PAPER")
    monkeypatch.setenv(
        "CLOUD_RUN_SERVICE_TARGETS_JSON",
        json.dumps(
            {
                "targets": [
                    {
                        "service": "longbridge-quant-sg-service",
                        "account_scope": "SG",
                        "runtime_target_enabled": "true",
                        "runtime_target": {
                            "scheduler": {
                                "timezone": "America/New_York",
                                "main_time": "45 15 * * *",
                            }
                        },
                    },
                    {
                        "service": "longbridge-quant-paper-service",
                        "account_scope": "PAPER",
                        "runtime_target_enabled": "true",
                        "runtime_target": {
                            "scheduler": {
                                "timezone": "America/New_York",
                                "main_time": "45 15 1-7 * *",
                            }
                        },
                    },
                ]
            }
        ),
    )
    monkeypatch.setattr(
        heartbeat,
        "_list_gcs_objects",
        lambda *_args, **_kwargs: pytest.fail("GCS should not be queried outside scheduler window"),
    )

    result = heartbeat.main(now=dt.datetime(2026, 6, 20, 23, 10, tzinfo=dt.timezone.utc))

    assert result == 0
    output = capsys.readouterr().out
    assert "Execution report heartbeat skipped for LongBridge PAPER runtime" in output
    assert "longbridge-quant-paper-service" in output
    assert "expected day(s)=1,2,3,4,5,6,7" in output


def test_runtime_target_scheduler_does_not_skip_when_any_active_target_runs_daily(
    monkeypatch,
):
    _clear_runtime_env(monkeypatch)
    monkeypatch.setenv(
        "CLOUD_RUN_SERVICE_TARGETS_JSON",
        json.dumps(
            {
                "targets": [
                    {
                        "service": "longbridge-quant-sg-service",
                        "runtime_target_enabled": "true",
                        "runtime_target": {
                            "scheduler": {
                                "timezone": "America/New_York",
                                "main_time": "45 15 * * *",
                            }
                        },
                    },
                    {
                        "service": "longbridge-quant-paper-service",
                        "runtime_target_enabled": "true",
                        "runtime_target": {
                            "scheduler": {
                                "timezone": "America/New_York",
                                "main_time": "45 15 1-7 * *",
                            }
                        },
                    },
                ]
            }
        ),
    )

    now = dt.datetime(2026, 6, 20, 23, 10, tzinfo=dt.timezone.utc)
    reason = heartbeat._runtime_target_scheduler_skip_reason(
        now - dt.timedelta(hours=36),
        now,
    )

    assert reason is None


def test_runtime_target_scheduler_does_not_skip_when_lookback_includes_scheduler_day(
    monkeypatch,
):
    _clear_runtime_env(monkeypatch)
    monkeypatch.setenv(
        "RUNTIME_TARGET_JSON",
        json.dumps(
            {
                "service_name": "longbridge-quant-paper-service",
                "scheduler": {
                    "timezone": "America/New_York",
                    "main_time": "45 15 1-7 * *",
                },
            }
        ),
    )

    reason = heartbeat._runtime_target_scheduler_skip_reason(
        dt.datetime(2026, 6, 7, 20, 0, tzinfo=dt.timezone.utc),
        dt.datetime(2026, 6, 8, 20, 0, tzinfo=dt.timezone.utc),
    )

    assert reason is None


def test_main_skips_outside_expected_day_of_month_window(monkeypatch, capsys):
    _clear_runtime_env(monkeypatch)
    monkeypatch.setenv("RUNTIME_HEARTBEAT_NAME", "Monthly runtime")
    monkeypatch.setenv("RUNTIME_HEARTBEAT_EXPECTED_DAY_OF_MONTH", "1-7")
    monkeypatch.setenv("RUNTIME_HEARTBEAT_EXPECTED_TIMEZONE", "America/New_York")

    monkeypatch.setattr(
        heartbeat,
        "_list_gcs_objects",
        lambda *_args, **_kwargs: pytest.fail("GCS should not be queried outside the expected window"),
    )

    result = heartbeat.main(now=dt.datetime(2026, 6, 10, 1, 35, tzinfo=dt.timezone.utc))

    assert result == 0
    output = capsys.readouterr().out
    assert "Execution report heartbeat skipped for Monthly runtime" in output
    assert "outside expected day-of-month window 1-7 in America/New_York" in output
    assert "local_date=2026-06-09" in output


def test_main_skips_outside_expected_window_even_when_scheduler_is_due(monkeypatch, capsys):
    _clear_runtime_env(monkeypatch)
    monkeypatch.setenv("GCP_PROJECT_ID", "fake-project")
    monkeypatch.setenv("RUNTIME_HEARTBEAT_NAME", "Monthly runtime")
    monkeypatch.setenv("RUNTIME_HEARTBEAT_REPORT_PLATFORM", "longbridge")
    monkeypatch.setenv("CLOUD_RUN_SERVICE", "longbridge-monthly-service")
    monkeypatch.setenv("RUNTIME_HEARTBEAT_GCS_URIS", "gs://bucket/execution-reports")
    monkeypatch.setenv("RUNTIME_HEARTBEAT_EXPECTED_DAY_OF_MONTH", "1-7")
    monkeypatch.setenv("RUNTIME_HEARTBEAT_EXPECTED_TIMEZONE", "America/New_York")
    monkeypatch.setattr(
        heartbeat,
        "_list_scheduler_jobs",
        lambda **_kwargs: [
            {
                "state": "ENABLED",
                "schedule": "* * * * *",
                "timeZone": "America/New_York",
                "httpTarget": {"uri": "https://longbridge-monthly-service.example.run.app/"},
            },
        ],
    )
    monkeypatch.setattr(
        heartbeat,
        "_list_gcs_objects",
        lambda *_args, **_kwargs: pytest.fail("GCS should not be queried outside the expected window"),
    )

    result = heartbeat.main(now=dt.datetime(2026, 6, 20, 1, 35, tzinfo=dt.timezone.utc))

    assert result == 0
    output = capsys.readouterr().out
    assert "Execution report heartbeat skipped for Monthly runtime" in output
    assert "outside expected day-of-month window 1-7 in America/New_York" in output
    assert "local_date=2026-06-19" in output


def test_main_checks_reports_inside_expected_day_of_month_window(monkeypatch, capsys):
    _clear_runtime_env(monkeypatch)
    monkeypatch.setenv("GCP_PROJECT_ID", "fake-project")
    monkeypatch.setenv("RUNTIME_HEARTBEAT_NAME", "Monthly runtime")
    monkeypatch.setenv("RUNTIME_HEARTBEAT_REPORT_PLATFORM", "longbridge")
    monkeypatch.setenv("RUNTIME_HEARTBEAT_ACCOUNT_SCOPE", "MONTHLY")
    monkeypatch.setenv("RUNTIME_HEARTBEAT_REQUIRED_SERVICES", "longbridge-monthly-service")
    monkeypatch.setenv("RUNTIME_HEARTBEAT_GCS_URIS", "gs://bucket/execution-reports")
    monkeypatch.setenv("RUNTIME_HEARTBEAT_EXPECTED_DAY_OF_MONTH", "1-7")
    monkeypatch.setenv("RUNTIME_HEARTBEAT_EXPECTED_TIMEZONE", "America/New_York")

    observed = {}

    def fake_list_gcs_objects(gcs_glob, *, project):
        observed["gcs_glob"] = gcs_glob
        observed["project"] = project
        return [
            {
                "url": "gs://bucket/execution-reports/longbridge/profile/MONTHLY/2026-06/report.json",
                "metadata": {"updated": "2026-06-04T23:20:00Z"},
            }
        ]

    def fake_cat_gcs_json(uri, *, project):
        observed["cat_uri"] = uri
        observed["cat_project"] = project
        return {
            "platform": "longbridge",
            "account_scope": "MONTHLY",
            "service_name": "longbridge-monthly-service",
            "status": "ok",
        }

    monkeypatch.setattr(heartbeat, "_list_gcs_objects", fake_list_gcs_objects)
    monkeypatch.setattr(heartbeat, "_cat_gcs_json", fake_cat_gcs_json)

    result = heartbeat.main(now=dt.datetime(2026, 6, 4, 23, 30, tzinfo=dt.timezone.utc))

    assert result == 0
    assert observed["gcs_glob"] == "gs://bucket/execution-reports/longbridge/**/2026-06/*.json"
    assert observed["project"] == "fake-project"
    assert observed["cat_project"] == "fake-project"
    assert observed["cat_uri"].endswith("/report.json")
    output = capsys.readouterr().out
    assert "Execution report heartbeat OK for Monthly runtime" in output
    assert "longbridge-monthly-service@2026-06-04T23:20:00+00:00" in output

def test_report_with_failed_notification_delivery_is_rejected():
    accepted, reason = heartbeat._is_accepted_report(
        {
            "status": "ok",
            "summary": {
                "notification_delivery_summary": {
                    "event_count": 1,
                    "sent_count": 0,
                    "failed_count": 1,
                    "all_acknowledged": False,
                }
            },
        }
    )

    assert accepted is False
    assert "notification delivery not acknowledged" in reason


def test_telegram_token_falls_back_to_secret_manager(monkeypatch):
    monkeypatch.delenv("TELEGRAM_TOKEN", raising=False)
    monkeypatch.delenv("TG_TOKEN", raising=False)
    monkeypatch.setenv("TELEGRAM_TOKEN_SECRET_NAME", "platform-telegram-token")
    monkeypatch.setenv("GCP_PROJECT_ID", "fake-project")
    observed = {}

    def fake_run_gcloud(command):
        observed["command"] = command
        return subprocess.CompletedProcess(command, 0, stdout="secret-token\n", stderr="")

    monkeypatch.setattr(heartbeat, "_run_gcloud", fake_run_gcloud)

    assert heartbeat._telegram_token() == "secret-token"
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


def test_incomplete_target_schedule_uses_deployed_scheduler_cron(monkeypatch):
    targets = [
        {
            "service": "longbridge-service",
            "scheduler": {
                "main_time": "45 15",
                "timezone": "America/New_York",
            },
        }
    ]
    monkeypatch.setattr(
        heartbeat,
        "_describe_scheduler_job",
        lambda job_name, **_kwargs: (
            {
                "schedule": "45 15 25-29 * *",
                "timeZone": "America/New_York",
            }
            if job_name == "longbridge-service-scheduler"
            else None
        ),
    )

    hydrated = heartbeat._hydrate_runtime_target_schedules(
        targets,
        project="test-project",
    )

    assert hydrated[0]["scheduler"]["main_time"] == "45 15 25-29 * *"


def test_target_profile_uses_deployed_canonical_runtime_target(monkeypatch):
    monkeypatch.setattr(
        heartbeat,
        "_describe_cloud_run_service",
        lambda *_args, **_kwargs: {
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "env": [
                                    {
                                        "name": "RUNTIME_TARGET_JSON",
                                        "value": json.dumps(
                                            {
                                                "strategy_profile": (
                                                    "global_etf_rotation"
                                                )
                                            }
                                        ),
                                    }
                                ]
                            }
                        ]
                    }
                }
            }
        },
    )

    hydrated = heartbeat._hydrate_runtime_target_profiles(
        [
            {
                "service": "longbridge-service",
                "strategy_profile": "global_macro_etf_rotation",
            }
        ],
        project="test-project",
    )

    assert hydrated[0]["strategy_profile"] == "global_etf_rotation"


def test_main_skips_when_all_configured_targets_are_disabled(monkeypatch, capsys):
    _clear_runtime_env(monkeypatch)
    monkeypatch.setenv("RUNTIME_HEARTBEAT_NAME", "LongBridge disabled targets")
    monkeypatch.setenv("RUNTIME_HEARTBEAT_NOTIFY_ON_SUCCESS", "true")
    messages = []
    monkeypatch.setattr(heartbeat, "_send_telegram", lambda message: messages.append(message))
    monkeypatch.setenv(
        "CLOUD_RUN_SERVICE_TARGETS_JSON",
        json.dumps(
            {
                "defaults": {"runtime_target_enabled": False},
                "targets": [{"service": "disabled-service"}],
            }
        ),
    )
    monkeypatch.setattr(
        heartbeat,
        "_list_gcs_objects",
        lambda *_args, **_kwargs: pytest.fail("GCS should not be queried"),
    )

    assert heartbeat.main(
        now=dt.datetime(2026, 6, 20, 23, 10, tzinfo=dt.timezone.utc)
    ) == 0
    assert "no enabled runtime target matches this heartbeat" in capsys.readouterr().out
    assert messages == []


def test_base_report_uris_excludes_firstrade_state_bucket(monkeypatch):
    _clear_runtime_env(monkeypatch)
    monkeypatch.setenv("EXECUTION_REPORT_GCS_URI", "gs://example-bucket/execution-reports")
    monkeypatch.setenv("FIRSTRADE_STATE_BUCKET", "example-state-bucket")

    assert heartbeat._base_report_uris() == ["gs://example-bucket/execution-reports"]


def test_load_required_service_candidates_explicit_override_short_circuits(monkeypatch):
    _clear_runtime_env(monkeypatch)
    monkeypatch.setenv("RUNTIME_HEARTBEAT_REQUIRED_SERVICES", "svc-explicit,svc-disabled")
    monkeypatch.setenv("CLOUD_RUN_SERVICES", "svc-cloud-run")
    monkeypatch.setenv(
        "CLOUD_RUN_SERVICE_TARGETS_JSON",
        json.dumps(
            {
                "targets": [
                    {"service": "svc-enabled", "runtime_target_enabled": True},
                    {"service": "svc-disabled", "runtime_target_enabled": False},
                ]
            }
        ),
    )

    services, explicit = heartbeat._load_required_service_candidates()
    assert explicit is True
    assert services == ["svc-explicit"]


def test_is_accepted_report_strict_gate_and_mixed_case_env(monkeypatch):
    _clear_runtime_env(monkeypatch)
    accepted, reason = heartbeat._is_accepted_report(
        {"status": "ok", "summary": {"execution_status": "risk_blocked"}, "errors": ["boom"]}
    )
    assert accepted is False
    assert reason == "rejected execution_status=risk_blocked"

    accepted, reason = heartbeat._is_accepted_report(
        {"status": "ok", "execution_status": "blocked"}
    )
    assert accepted is False
    assert reason == "rejected execution_status=blocked"

    accepted, reason = heartbeat._is_accepted_report(
        {"status": "ok", "notification_error": "telegram down"}
    )
    assert accepted is False
    assert "notification" in reason.lower()

    monkeypatch.setenv("RUNTIME_HEARTBEAT_ACCEPT_STATUSES", "CUSTOM_OK")
    monkeypatch.setenv("RUNTIME_HEARTBEAT_ACCEPT_STAGES", "custom_stage")
    assert heartbeat._is_accepted_report({"status": "custom_ok"}) == (True, "status=custom_ok")
    assert heartbeat._is_accepted_report({"stage": "CUSTOM_STAGE"}) == (True, "stage=CUSTOM_STAGE")
