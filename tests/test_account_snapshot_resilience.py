"""Source-kind coexistence coverage for account snapshot history readers."""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from longbridge_platform.application import daily_account_history as history  # noqa: E402
from scripts import publish_archived_account_history as archive  # noqa: E402
from scripts import record_daily_account_snapshot as recorder  # noqa: E402


T0 = datetime(2026, 9, 28, 12, 0, tzinfo=UTC)
BINDING = "a" * 64
VALID_KINDS = [history.SOURCE_KIND, history.STABLE_SOURCE_KIND]
INVALID_KINDS = [
    pytest.param("deployment_scope_unknown", id="unknown"),
    pytest.param({}, id="dict"),
    pytest.param([], id="list"),
]
BALANCES = [{"currency": "USD", "net_assets": "10.25", "total_cash": "3"}]
CASH = [{"currency": "HKD", "available_cash": "1", "frozen_cash": "0", "settling_cash": "0"}]

PRODUCER_CONFIG = history._ProducerConfig(
    "gs://example-bucket/account_snapshots", "hk", "HK", "example-project",
)
PROJECTION_CONFIG = recorder._IndependentConfig(
    project_id="example-project",
    region="asia-east2",
    service="example-hk-reader",
    service_url="https://example-hk-reader-abc123-uc.a.run.app",
    source_binding_id=BINDING,
    target_id="hk",
    account_scope="HK",
)
READER_CONFIG = recorder._Config(
    project_id="example-project",
    region="asia-east2",
    service="example-paper-reader",
    service_url="https://example-paper-reader-abc123-uc.a.run.app",
    prefix="gs://example-bucket/account_snapshots",
    bucket="example-bucket",
    prefix_path="account_snapshots",
    target_id="paper",
    expected_scope="PAPER",
    source_binding_id=BINDING,
    scheduler_job="example-paper-reader-probe-scheduler",
    scheduler_resource="projects/example-project/locations/asia-east2/jobs/example-paper-reader-probe-scheduler",
)
ARCHIVE_NOW = datetime(2026, 10, 26, tzinfo=UTC)
ARCHIVE_ENV = {
    "ACCOUNT_HISTORY_TARGET_ID": "paper",
    "ACCOUNT_HISTORY_EXPECTED_SCOPE": "PAPER",
    "ARCHIVE_SOURCE_SHA256": hashlib.sha256(BINDING.encode()).hexdigest(),
    "ARCHIVE_FROM": "2026-09-01",
    "ARCHIVE_TO": "2026-09-30",
    "ACCOUNT_HISTORY_GCS_PREFIX": "gs://example-bucket/account_snapshots",
    "ACCOUNT_FACTS_SYNC_URL": "https://example.invalid/api/account-facts/sync",
    "ACCOUNT_FACTS_SYNC_TOKEN": "synthetic-test-token",
}


def test_valid_source_kinds_has_one_legacy_and_one_stable_entry():
    assert history.VALID_SOURCE_KINDS == frozenset(
        {"deployment_scope_token_version", "deployment_scope_stable"}
    )
    assert history.SOURCE_KIND in history.VALID_SOURCE_KINDS
    assert history.STABLE_SOURCE_KIND in history.VALID_SOURCE_KINDS


@pytest.mark.parametrize("kind", VALID_KINDS)
def test_producer_accepts_both_kinds_and_preserves_binding_kind(kind):
    now = datetime.now(UTC)
    body, _ = history._producer_history_object(
        PRODUCER_CONFIG,
        {"kind": kind, "status": "bound", "id": BINDING},
        BALANCES,
        CASH,
        now,
        now,
    )
    assert json.loads(body)["source_binding"] == {
        "kind": kind, "status": "bound", "id": BINDING,
    }


@pytest.mark.parametrize("kind", INVALID_KINDS)
def test_producer_rejects_unknown_and_unhashable_kinds(kind):
    now = datetime.now(UTC)
    with pytest.raises(history._Rejected) as raised:
        history._producer_history_object(
            PRODUCER_CONFIG,
            {"kind": kind, "status": "bound", "id": BINDING},
            BALANCES,
            CASH,
            now,
            now,
        )
    assert raised.value.category == "source_unbound"


def _snapshot_payload(kind):
    return {
        "schema_version": history.SNAPSHOT_SCHEMA,
        "status": "partial",
        "account_scope": "HK",
        "observed_started_at": (T0 + timedelta(seconds=1)).isoformat(),
        "observed_finished_at": (T0 + timedelta(seconds=2)).isoformat(),
        "snapshot_atomic": False,
        "broker_reported_balances": BALANCES,
        "cash": CASH,
        "positions": [],
        "positions_complete": True,
        "cash_complete": True,
        "no_order": True,
        "live_authority_granted": False,
        "source_binding": {"kind": kind, "status": "bound", "id": BINDING},
    }


def _project(payload):
    return recorder._project_independent_history(
        payload, PROJECTION_CONFIG, T0, T0 + timedelta(seconds=5),
    )


@pytest.mark.parametrize("kind", VALID_KINDS)
def test_snapshot_projection_accepts_both_kinds_and_preserves_binding_kind(kind):
    record = _project(_snapshot_payload(kind))
    assert record["source_binding"] == {"kind": kind, "status": "bound", "id": BINDING}


@pytest.mark.parametrize("kind", INVALID_KINDS)
def test_snapshot_projection_rejects_unknown_and_unhashable_kinds(kind):
    with pytest.raises(recorder._Rejected) as raised:
        _project(_snapshot_payload(kind))
    assert raised.value.category == "snapshot_invalid"


def _history_payload(kind, *, started, finished, target_id="paper", scope="PAPER"):
    return {
        "schema_version": history.HISTORY_SCHEMA,
        "snapshot_schema_version": history.SNAPSHOT_SCHEMA,
        "account_scope": scope,
        "target_id": target_id,
        "source_binding": {"kind": kind, "status": "bound", "id": BINDING},
        "observed_started_at": started.isoformat(),
        "observed_finished_at": finished.isoformat(),
        "snapshot_atomic": False,
        "observation_date": started.date().isoformat(),
        "broker_reported_balances": BALANCES,
        "cash": CASH,
    }


def _history_candidate(payload, *, generation=7):
    started = datetime.fromisoformat(payload["observed_started_at"])
    finished = datetime.fromisoformat(payload["observed_finished_at"])
    name = (
        f"account_snapshots/{payload['target_id']}/{BINDING}/"
        f"{started.date().isoformat()}/{recorder._filename_for(finished)}"
    )
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return {"name": name, "generation": generation, "size": len(raw)}, raw


def _validate_history(payload):
    candidate, _ = _history_candidate(payload)
    return recorder._validate_history_object(
        payload, READER_CONFIG, candidate, T0, T0 + timedelta(seconds=5),
    )


@pytest.mark.parametrize("kind", VALID_KINDS)
def test_history_validator_accepts_both_kinds(kind):
    payload = _history_payload(
        kind, started=T0 + timedelta(seconds=1), finished=T0 + timedelta(seconds=2),
    )
    assert _validate_history(payload)["source_binding"]["kind"] == kind


@pytest.mark.parametrize("kind", INVALID_KINDS)
def test_history_validator_rejects_unknown_and_unhashable_kinds(kind):
    payload = _history_payload(
        kind, started=T0 + timedelta(seconds=1), finished=T0 + timedelta(seconds=2),
    )
    with pytest.raises(recorder._Rejected) as raised:
        _validate_history(payload)
    assert raised.value.category == "gcs_object_invalid"


class _Page(list):
    def __init__(self, objects=(), prefixes=()):
        super().__init__(objects)
        self.prefixes = set(prefixes)


class _Listing:
    def __init__(self, page, prefixes=()):
        self._page = page
        self.prefixes = set(prefixes)
        self.next_page_token = None

    @property
    def pages(self):
        return iter([self._page])


class _Blob:
    def __init__(self, payload, generation=7):
        self.raw = json.dumps(payload, separators=(",", ":")).encode()
        started = datetime.fromisoformat(payload["observed_started_at"])
        finished = datetime.fromisoformat(payload["observed_finished_at"])
        self.name = (
            f"account_snapshots/{payload['target_id']}/{BINDING}/"
            f"{started.date().isoformat()}/{recorder._filename_for(finished)}"
        )
        self.generation = generation
        self.size = len(self.raw)

    def download_as_bytes(self, **kwargs):
        assert kwargs["if_generation_match"] == self.generation
        return self.raw


class _Storage:
    def __init__(self, objects):
        self.client = self
        self.objects = list(objects)

    def list_blobs(self, bucket, **kwargs):
        assert bucket == "example-bucket"
        prefix = kwargs["prefix"]
        if kwargs.get("delimiter") == "/":
            prefixes = {
                f"{prefix}{obj.name[len(prefix):].split('/', 1)[0]}/"
                for obj in self.objects
                if obj.name.startswith(prefix) and "/" in obj.name[len(prefix):]
            }
            return _Listing(_Page(prefixes=prefixes), prefixes=prefixes)
        return _Listing(_Page([obj for obj in self.objects if obj.name.startswith(prefix)]))

    def bucket(self, bucket):
        assert bucket == "example-bucket"
        return self

    def blob(self, name, *, generation):
        return next(
            obj for obj in self.objects
            if obj.name == name and obj.generation == generation
        )


def _inspect(objects, monkeypatch):
    monkeypatch.setattr(recorder, "_config", lambda _env: READER_CONFIG)
    return recorder.inspect_archived_account_snapshot(
        {"GITHUB_EVENT_NAME": "workflow_dispatch"},
        target="paper",
        triggered_at=T0.isoformat(),
        completed_at=(T0 + timedelta(seconds=5)).isoformat(),
        open_store=lambda _project: _Storage(objects),
        now_reader=lambda: T0 + timedelta(seconds=10),
        monotonic=lambda: 0.0,
    )


def test_history_listing_accepts_mixed_kinds_within_the_observation_window(monkeypatch):
    legacy = _Blob(_history_payload(
        history.SOURCE_KIND,
        started=T0 + timedelta(seconds=1),
        finished=T0 + timedelta(seconds=2),
    ))
    stable = _Blob(_history_payload(
        history.STABLE_SOURCE_KIND,
        started=T0 + timedelta(seconds=3),
        finished=T0 + timedelta(seconds=4),
    ))
    result = _inspect([legacy, stable], monkeypatch)
    assert result["candidate_count"] == 2
    assert result["historical_window_match_count"] == 2
    assert result["source_binding_matches"] is True
    assert all(
        observation["source_binding_matches"] is True
        and observation["object_path_matches"] is True
        and observation["reason"] == "historical_match_currently_fresh"
        for observation in result["observations"]
    )


@pytest.mark.parametrize("kind", INVALID_KINDS)
def test_history_listing_rejects_unknown_and_unhashable_kinds(kind, monkeypatch):
    payload = _history_payload(
        kind, started=T0 + timedelta(seconds=1), finished=T0 + timedelta(seconds=2),
    )
    result = _inspect([_Blob(payload)], monkeypatch)
    assert result["candidate_count"] == 1
    assert result["historical_window_match_count"] == 0
    assert result["source_binding_matches"] is False
    assert result["observations"][0]["reason"] == "source_binding_mismatch"


def _archive_blob(payload):
    raw = json.dumps(payload, separators=(",", ":")).encode()
    finished = datetime.fromisoformat(payload["observed_finished_at"]).astimezone(UTC)
    blob = SimpleNamespace(
        name=(
            f"account_snapshots/{payload['target_id']}/{BINDING}/"
            f"{payload['observation_date']}/{finished.strftime('%H%M%S%fZ.json')}"
        ),
        generation="7",
        size=len(raw),
    )
    return blob, raw


@pytest.mark.parametrize("kind", VALID_KINDS)
def test_archive_publish_validation_accepts_both_kinds(kind):
    cfg = archive.configuration(ARCHIVE_ENV, ARCHIVE_NOW)
    payload = _history_payload(
        kind, started=T0 + timedelta(seconds=1), finished=T0 + timedelta(seconds=2),
    )
    blob, raw = _archive_blob(payload)
    assert archive.validate_bytes(raw, blob, "2026-09-28", cfg, ARCHIVE_NOW) == payload


@pytest.mark.parametrize("kind", INVALID_KINDS)
def test_archive_publish_validation_rejects_unknown_and_unhashable_kinds(kind):
    cfg = archive.configuration(ARCHIVE_ENV, ARCHIVE_NOW)
    payload = _history_payload(
        kind, started=T0 + timedelta(seconds=1), finished=T0 + timedelta(seconds=2),
    )
    blob, raw = _archive_blob(payload)
    with pytest.raises(archive.ArchiveError, match="archive_object_invalid"):
        archive.validate_bytes(raw, blob, "2026-09-28", cfg, ARCHIVE_NOW)


def test_archive_publish_validation_rejects_non_mapping_source_binding():
    cfg = archive.configuration(ARCHIVE_ENV, ARCHIVE_NOW)
    payload = _history_payload(
        history.SOURCE_KIND, started=T0 + timedelta(seconds=1), finished=T0 + timedelta(seconds=2),
    )
    for bad_binding in (["list"], "string", 123, None):
        bad_payload = dict(payload, source_binding=bad_binding)
        blob, raw = _archive_blob(bad_payload)
        with pytest.raises(archive.ArchiveError, match="archive_object_invalid"):
            archive.validate_bytes(raw, blob, "2026-09-28", cfg, ARCHIVE_NOW)


def test_history_readers_still_reject_mismatched_binding_id_across_kinds(monkeypatch):
    """Readers accept both valid kinds ONLY for the explicitly pinned binding ID.

    When transitioning from legacy to stable binding, the expected binding ID
    is updated together with the producer flag; a record carrying a different
    64-hex binding ID stays fail-closed (source_binding_mismatch) even when its
    kind is in VALID_SOURCE_KINDS.
    """
    other_id = "f" * 64
    assert other_id != BINDING
    wrong_id_record = _history_payload(
        history.STABLE_SOURCE_KIND,
        started=T0 + timedelta(seconds=1),
        finished=T0 + timedelta(seconds=2),
    )
    wrong_id_record["source_binding"]["id"] = other_id
    wrong_blob = _Blob(wrong_id_record, generation=9)
    wrong_blob.name = (
        f"account_snapshots/{wrong_id_record['target_id']}/{other_id}/"
        f"2026-09-28/{recorder._filename_for(T0 + timedelta(seconds=2))}"
    )
    inspection = _inspect([wrong_blob], monkeypatch)
    assert inspection["source_binding_matches"] is False
    assert inspection["observations"][0]["reason"] == "source_binding_mismatch"


def test_archive_publish_script_starts_standalone_without_optional_packages():
    import subprocess
    import sys

    # -I (isolated) + -S (no site-packages) ensures zero venv/third-party packages
    # are importable, proving standalone startup relies only on stdlib + repo src/.
    proc = subprocess.run(
        [sys.executable, "-ISB", "scripts/publish_archived_account_history.py"],
        cwd=ROOT,
        env={},
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 1
    assert json.loads(proc.stdout.strip()) == {
        "status": "stopped",
        "reason": "archive_config_invalid",
    }
