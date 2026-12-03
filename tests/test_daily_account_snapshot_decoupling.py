"""Unit tests for scheduler job override and pre-publish error status clarity."""

from __future__ import annotations

from datetime import datetime, timezone
import pytest

from scripts import record_daily_account_snapshot as mod


def _base_env(monkeypatch: pytest.MonkeyPatch, *, target_id: str = "sg") -> dict[str, str]:
    monkeypatch.setenv("GCP_PROJECT_ID", "synthetic-project-123")
    return {
        "ACCOUNT_HISTORY_RECORDING_ENABLED": "true",
        "ACCOUNT_HISTORY_OBSERVATION_MODE": "scheduler_archive",
        "ACCOUNT_HISTORY_GCS_PREFIX": mod._EXPECTED_GCS_PREFIX,
        "GOOGLE_CLOUD_PROJECT": "synthetic-project-123",
        "ACCOUNT_HISTORY_TARGET_ID": target_id,
        "ACCOUNT_HISTORY_EXPECTED_SCOPE": mod._EXPECTED_TARGETS[target_id][0],
        "ACCOUNT_HISTORY_EXPECTED_SOURCE_BINDING_ID": "a" * 64,
        "ACCOUNT_HISTORY_SERVICE_URL": "https://longbridge-sg-trader-abc123-as.a.run.app",
    }


def test_config_allows_optional_scheduler_job_override(monkeypatch: pytest.MonkeyPatch) -> None:
    env = _base_env(monkeypatch)
    # Match whatever service the manifest declares for sg so _service_url validates cleanly.
    from longbridge_platform.application.runtime_target_manifest import load_runtime_target_manifest

    sg = next(t for t in load_runtime_target_manifest().targets if t.id == "sg")
    env["ACCOUNT_HISTORY_SERVICE_URL"] = f"https://{sg.service}-1234567890.{sg.region}.run.app"

    default_cfg = mod._config(env)
    assert default_cfg.scheduler_job == f"{sg.service}-probe-scheduler"

    env_override = {**env, "ACCOUNT_HISTORY_SCHEDULER_JOB": "custom-sg-probe-job"}
    override_cfg = mod._config(env_override)
    assert override_cfg.scheduler_job == "custom-sg-probe-job"
    assert override_cfg.scheduler_resource.endswith("/jobs/custom-sg-probe-job")

    env_bad = {**env, "ACCOUNT_HISTORY_SCHEDULER_JOB": "../evil/path"}
    with pytest.raises(mod._Rejected) as exc:
        mod._config(env_bad)
    assert exc.value.category == "config_invalid"


def test_pre_publish_scheduler_error_reports_skipped_not_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    env = _base_env(monkeypatch)
    from longbridge_platform.application.runtime_target_manifest import load_runtime_target_manifest

    sg = next(t for t in load_runtime_target_manifest().targets if t.id == "sg")
    env["ACCOUNT_HISTORY_SERVICE_URL"] = f"https://{sg.service}-1234567890.{sg.region}.run.app"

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
