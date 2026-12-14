import importlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/execution-report-heartbeat.yml"


def test_record_step_passes_runtime_bucket_that_the_expected_prefix_is_built_from():
    # record_daily_account_snapshot derives its expected GCS prefix from QSL_RUNTIME_BUCKET.
    # Without it the prefix is "gs:///..." and every scheduled run fails with config_invalid.
    workflow = WORKFLOW.read_text(encoding="utf-8")
    start = workflow.index("name: Record and sync daily account snapshot")
    step = workflow[start : workflow.index("      - name:", start + 1)]
    assert "QSL_RUNTIME_BUCKET: ${{ secrets.QSL_DIGEST_BUCKET }}" in step
    assert "ACCOUNT_HISTORY_GCS_PREFIX: ${{ vars.ACCOUNT_HISTORY_GCS_PREFIX }}" in step


def test_expected_account_history_prefix_follows_runtime_bucket(monkeypatch):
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
