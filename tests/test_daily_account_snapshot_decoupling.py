"""Unit tests for scheduler job override and pre-publish error status clarity."""

from __future__ import annotations

from datetime import datetime, timezone
import pytest

from longbridge_platform.application.runtime_target_manifest import load_runtime_target_manifest
from scripts import record_daily_account_snapshot as mod


def _sg_env(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, str], str]:
    monkeypatch.setenv("GCP_PROJECT_ID", "synthetic-project-123")
    sg = next(t for t in load_runtime_target_manifest().targets if t.id == "sg")
    env = {
        "ACCOUNT_HISTORY_RECORDING_ENABLED": "true",
        "ACCOUNT_HISTORY_OBSERVATION_MODE": "scheduler_archive",
        "ACCOUNT_HISTORY_GCS_PREFIX": mod._EXPECTED_GCS_PREFIX,
        "GOOGLE_CLOUD_PROJECT": "synthetic-project-123",
        "ACCOUNT_HISTORY_TARGET_ID": "sg",
        "ACCOUNT_HISTORY_EXPECTED_SCOPE": mod._EXPECTED_TARGETS["sg"][0],
        "ACCOUNT_HISTORY_EXPECTED_SOURCE_BINDING_ID": "a" * 64,
        "ACCOUNT_HISTORY_SERVICE_URL": f"https://{sg.service}-1234567890.{sg.region}.run.app",
    }
    return env, sg.service


def test_config_allows_service_prefixed_scheduler_override_and_rejects_cross_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, service = _sg_env(monkeypatch)

    default_cfg = mod._config(env)
    assert default_cfg.scheduler_job == f"{service}-probe-scheduler"

    override_name = f"{service}-snapshot-probe"
    override_cfg = mod._config({**env, "ACCOUNT_HISTORY_SCHEDULER_JOB": override_name})
    assert override_cfg.scheduler_job == override_name
    assert override_cfg.scheduler_resource.endswith(f"/jobs/{override_name}")

    # Cross-target or non-service-prefixed names must be rejected to preserve target isolation.
    for bad in ("other-service-probe-scheduler", "../evil/path", f"{service}-UPPER"):
        with pytest.raises(mod._Rejected) as exc:
            mod._config({**env, "ACCOUNT_HISTORY_SCHEDULER_JOB": bad})
        assert exc.value.category == "config_invalid"

    # Also verify public entrypoint converts bad override into a rejected config_invalid result.
    bad_result = mod.record_daily_account_snapshot(
        {**env, "ACCOUNT_HISTORY_SCHEDULER_JOB": "other-service-probe-scheduler"},
        open_store=lambda *_a, **_kw: None,
        session_factory=lambda: None,
        http_post=lambda *_a, **_kw: None,
        now_reader=lambda: datetime.now(timezone.utc),
    )
    assert bad_result.status == "error"
    assert bad_result.category == "config_invalid"
    assert bad_result.publish_status == "rejected"


def test_pre_publish_errors_report_skipped_while_disabled_stays_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, _ = _sg_env(monkeypatch)

    disabled = mod.record_daily_account_snapshot(
        {**env, "ACCOUNT_HISTORY_RECORDING_ENABLED": "false"},
        open_store=lambda *_a, **_kw: None,
        session_factory=lambda: None,
        http_post=lambda *_a, **_kw: None,
        now_reader=lambda: datetime.now(timezone.utc),
    )
    assert disabled.status == "disabled"
    assert disabled.publish_status == "disabled"

    wrong_mode = mod.record_daily_account_snapshot(
        {**env, "ACCOUNT_HISTORY_OBSERVATION_MODE": "independent_get"},
        open_store=lambda *_a, **_kw: None,
        session_factory=lambda: None,
        http_post=lambda *_a, **_kw: None,
        now_reader=lambda: datetime.now(timezone.utc),
    )
    assert wrong_mode.status == "error"
    assert wrong_mode.category == "independent_entrypoint_required"
    assert wrong_mode.publish_status == "skipped"

    class _FailingSession:
        def get(self, *_args, **_kwargs):
            raise RuntimeError("boom")

        def close(self) -> None:
            pass

    result = mod.record_daily_account_snapshot(
        env,
        open_store=lambda *_a, **_kw: None,
        session_factory=_FailingSession,
        http_post=lambda *_a, **_kw: None,
        now_reader=lambda: datetime.now(timezone.utc),
    )
    assert result.status == "error"
    assert result.category == "scheduler_read_failed"
    assert result.publish_status == "skipped"
