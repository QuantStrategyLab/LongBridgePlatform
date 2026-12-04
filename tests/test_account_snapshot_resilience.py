"""Source-kind coexistence coverage for account snapshot history readers."""

from __future__ import annotations

import hashlib
import json
import logging
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from longbridge_platform.application import daily_account_history as history  # noqa: E402
from longbridge_platform.application import broker_reconciliation as reconciliation  # noqa: E402
from longbridge_platform.application.broker_reconciliation import (  # noqa: E402
    ACCOUNT_SNAPSHOT_STABLE_BINDING_ENV_NAME,
    ACCOUNT_SNAPSHOT_STABLE_SOURCE_BINDING_KIND,
    LongBridgeReconciliationReadError,
)
from longbridge_platform.application.runtime_composer import (  # noqa: E402
    LongBridgeRuntimeComposer,
)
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


# --- Stable producer binding and redacted 503 classification -----------------

SECRET_CANARY = "SENSITIVE-TOKEN-XYZ999"
ACCOUNT_CANARY = "SYNTHETIC-ACCOUNT-CANARY"
FAILURE_CATEGORIES = frozenset(
    {
        "snapshot_data_invalid",
        "broker_token_expired",
        "broker_auth_rejected",
        "broker_upstream_timeout",
        "collection_error",
    }
)


def _env_reader(env):
    return lambda name, default="": env.get(name, default)


def _binding_payload(**overrides):
    payload = {
        "version_name": "projects/example-project/secrets/synthetic-token/versions/3",
        "project_id": "example-project",
        "service": "example-lb-service",
        "revision": "example-lb-service-00001",
        "account_scope": "HK",
        "region": "asia-east1",
    }
    payload.update(overrides)
    return payload


def _stable_binding(**overrides):
    return reconciliation.build_account_snapshot_source_binding(
        **_binding_payload(**overrides),
        stable_binding=True,
    )


def test_stable_binding_env_name_is_the_documented_flag():
    assert ACCOUNT_SNAPSHOT_STABLE_BINDING_ENV_NAME == (
        "LONGBRIDGE_ACCOUNT_SNAPSHOT_STABLE_BINDING"
    )
    assert ACCOUNT_SNAPSHOT_STABLE_SOURCE_BINDING_KIND == "deployment_scope_stable"
    assert reconciliation.ACCOUNT_SNAPSHOT_VALID_SOURCE_BINDING_KINDS == frozenset(
        {"deployment_scope_token_version", "deployment_scope_stable"}
    )
    assert history.STABLE_SOURCE_KIND == ACCOUNT_SNAPSHOT_STABLE_SOURCE_BINDING_KIND


def test_stable_binding_symbols_are_exported():
    for name in (
        "ACCOUNT_SNAPSHOT_STABLE_BINDING_ENV_NAME",
        "ACCOUNT_SNAPSHOT_STABLE_SOURCE_BINDING_KIND",
        "ACCOUNT_SNAPSHOT_VALID_SOURCE_BINDING_KINDS",
        "account_snapshot_stable_binding_enabled",
    ):
        assert name in reconciliation.__all__


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("true", True),
        ("TRUE", True),
        (" true ", True),
        ("\tTrUe\n", True),
        ("", False),
        ("1", False),
        ("yes", False),
        ("false", False),
        ("truex", False),
    ],
)
def test_stable_binding_flag_requires_an_explicit_true(value, expected):
    assert (
        reconciliation.account_snapshot_stable_binding_enabled(
            _env_reader({ACCOUNT_SNAPSHOT_STABLE_BINDING_ENV_NAME: value})
        )
        is expected
    )


def test_stable_binding_flag_is_off_when_the_variable_is_missing():
    assert reconciliation.account_snapshot_stable_binding_enabled(_env_reader({})) is False


def test_default_binding_rotates_with_revision_and_token_version():
    default = reconciliation.build_account_snapshot_source_binding(**_binding_payload())
    explicit_legacy = reconciliation.build_account_snapshot_source_binding(
        **_binding_payload(), stable_binding=False
    )
    revision_roll = reconciliation.build_account_snapshot_source_binding(
        **_binding_payload(revision="example-lb-service-00002")
    )
    version_roll = reconciliation.build_account_snapshot_source_binding(
        **_binding_payload(
            version_name="projects/example-project/secrets/synthetic-token/versions/4"
        )
    )

    assert default == explicit_legacy
    assert default["kind"] == "deployment_scope_token_version"
    assert default["status"] == "bound"
    assert len(default["id"]) == 64
    assert len({default["id"], revision_roll["id"], version_roll["id"]}) == 3


def test_stable_binding_ignores_revision_and_token_version_rotations():
    bound = _stable_binding()

    assert bound["kind"] == ACCOUNT_SNAPSHOT_STABLE_SOURCE_BINDING_KIND
    assert bound["status"] == "bound"
    assert isinstance(bound["id"], str)
    assert len(bound["id"]) == 64

    for changed in (
        _binding_payload(revision="example-lb-service-00002"),
        _binding_payload(revision=None),
        _binding_payload(revision=" "),
        _binding_payload(
            version_name="projects/example-project/secrets/synthetic-token/versions/4"
        ),
        _binding_payload(version_name=None),
        _binding_payload(version_name=""),
    ):
        assert (
            reconciliation.build_account_snapshot_source_binding(
                **changed, stable_binding=True
            )
            == bound
        )


def test_stable_binding_changes_with_immutable_identity_or_region():
    bound = _stable_binding()
    changed = (
        _binding_payload(project_id="example-project-2"),
        _binding_payload(service="example-lb-service-b"),
        _binding_payload(account_scope="SG"),
        _binding_payload(region="asia-southeast1"),
        _binding_payload(region=""),
        _binding_payload(region=None),
    )
    changed_ids = [
        reconciliation.build_account_snapshot_source_binding(
            **payload, stable_binding=True
        )["id"]
        for payload in changed
    ]

    assert bound["id"] not in changed_ids
    assert changed_ids[4] == changed_ids[5]
    assert len(set(changed_ids[:4])) == 4


def test_stable_binding_trims_the_same_fields_as_the_default_mode():
    bound = _stable_binding()
    assert (
        _stable_binding(
            project_id=" example-project ",
            service=" example-lb-service ",
            account_scope=" hk ",
            region=" asia-east1 ",
        )
        == bound
    )


@pytest.mark.parametrize("field", ["project_id", "service", "account_scope"])
@pytest.mark.parametrize("missing", [None, "", "   "])
def test_stable_binding_fails_closed_without_each_immutable_field(field, missing):
    payload = _binding_payload(**{field: missing})
    assert reconciliation.build_account_snapshot_source_binding(
        **payload, stable_binding=True
    ) == {
        "kind": ACCOUNT_SNAPSHOT_STABLE_SOURCE_BINDING_KIND,
        "status": "unavailable",
        "id": None,
    }
    assert reconciliation._public_account_snapshot_source_binding(
        reconciliation.build_account_snapshot_source_binding(
            **payload, stable_binding=True
        )
    ) == {
        "kind": ACCOUNT_SNAPSHOT_STABLE_SOURCE_BINDING_KIND,
        "status": "unavailable",
        "id": None,
    }


@pytest.mark.parametrize("value", ["", "1", "yes", "false", " truex "])
def test_non_true_values_keep_stable_binding_off(value):
    env = {ACCOUNT_SNAPSHOT_STABLE_BINDING_ENV_NAME: value}
    enabled = reconciliation.account_snapshot_stable_binding_enabled(_env_reader(env))
    assert enabled is False

    first = reconciliation.build_account_snapshot_source_binding(
        **_binding_payload(), stable_binding=enabled
    )
    rolled = reconciliation.build_account_snapshot_source_binding(
        **_binding_payload(revision="example-lb-service-00002"), stable_binding=enabled
    )
    assert first["kind"] == "deployment_scope_token_version"
    assert first["id"] != rolled["id"]


def test_public_source_binding_preserves_both_valid_kinds():
    for kind in reconciliation.ACCOUNT_SNAPSHOT_VALID_SOURCE_BINDING_KINDS:
        value = {"kind": kind, "status": "bound", "id": "b" * 64}
        assert reconciliation._public_account_snapshot_source_binding(value) == value


def test_public_source_binding_fails_closed_without_losing_a_valid_kind():
    for kind in reconciliation.ACCOUNT_SNAPSHOT_VALID_SOURCE_BINDING_KINDS:
        malformed = {"kind": kind, "status": "bound", "id": "not-a-sha256"}
        assert reconciliation._public_account_snapshot_source_binding(malformed) == {
            "kind": kind,
            "status": "unavailable",
            "id": None,
        }
    legacy_unavailable = {
        "kind": "deployment_scope_token_version",
        "status": "unavailable",
        "id": None,
    }
    for invalid in (None, "string", [], {"kind": "unknown", "status": "bound", "id": "b" * 64}):
        assert reconciliation._public_account_snapshot_source_binding(invalid) == (
            legacy_unavailable
        )


class _SnapshotBootstrap:
    def __init__(self, version_name):
        self.version_name = version_name

    def build_account_snapshot_contexts(self, *, fetch_token_with_metadata_fn):
        return "quote", "trade", self.version_name


class _SnapshotComposerStub:
    project_id = "example-project"
    account_region = "HK"
    fetch_token_with_metadata_fn = staticmethod(lambda *_args, **_kwargs: None)

    def __init__(self, env, version_name):
        self.env_reader = _env_reader(env)
        self._bootstrap = _SnapshotBootstrap(version_name)

    def _build_order_free_bootstrap(self):
        return self._bootstrap


def _composer_binding(env, *, revision, version_name):
    composer = _SnapshotComposerStub(
        {
            "K_SERVICE": "example-lb-service",
            "K_REVISION": revision,
            "CLOUD_RUN_REGION": "asia-east1",
            **env,
        },
        version_name,
    )
    return LongBridgeRuntimeComposer.build_account_snapshot_broker_contexts(composer)[2]


def test_composer_forwards_the_stable_binding_flag():
    version_three = "projects/example-project/secrets/synthetic-token/versions/3"
    version_four = "projects/example-project/secrets/synthetic-token/versions/4"
    stable_env = {ACCOUNT_SNAPSHOT_STABLE_BINDING_ENV_NAME: " TrUe "}

    stable_a = _composer_binding(
        stable_env, revision="example-lb-service-00001", version_name=version_three
    )
    stable_b = _composer_binding(
        stable_env, revision="example-lb-service-00002", version_name=version_four
    )
    assert stable_a == stable_b
    assert stable_a["kind"] == ACCOUNT_SNAPSHOT_STABLE_SOURCE_BINDING_KIND
    assert stable_a["status"] == "bound"

    unset_a = _composer_binding(
        {}, revision="example-lb-service-00001", version_name=version_three
    )
    unset_b = _composer_binding(
        {}, revision="example-lb-service-00002", version_name=version_four
    )
    assert unset_a["kind"] == "deployment_scope_token_version"
    assert unset_a["id"] != unset_b["id"]

    false_a = _composer_binding(
        {ACCOUNT_SNAPSHOT_STABLE_BINDING_ENV_NAME: "false"},
        revision="example-lb-service-00001",
        version_name=version_three,
    )
    false_b = _composer_binding(
        {ACCOUNT_SNAPSHOT_STABLE_BINDING_ENV_NAME: "false"},
        revision="example-lb-service-00002",
        version_name=version_four,
    )
    assert false_a["kind"] == "deployment_scope_token_version"
    assert false_a["id"] != false_b["id"]
    assert stable_a["id"] != unset_a["id"]


def _raise(exc):
    def _builder():
        raise exc

    return _builder


def _snapshot_failure_records(caplog):
    return [
        record
        for record in caplog.records
        if record.getMessage().startswith("account_snapshot_blocked")
    ]


@pytest.mark.parametrize(
    ("exc", "category", "exception_type"),
    [
        (
            LongBridgeReconciliationReadError(
                f"{SECRET_CANARY} invalid snapshot data account={ACCOUNT_CANARY}"
            ),
            "snapshot_data_invalid",
            "LongBridgeReconciliationReadError",
        ),
        (
            RuntimeError(
                f"access token expired for account {ACCOUNT_CANARY} {SECRET_CANARY}"
            ),
            "broker_token_expired",
            "RuntimeError",
        ),
        (
            RuntimeError(
                f"401 unauthorized app key {SECRET_CANARY} account={ACCOUNT_CANARY}"
            ),
            "broker_auth_rejected",
            "RuntimeError",
        ),
        (
            TimeoutError(
                f"upstream timed out {SECRET_CANARY} account={ACCOUNT_CANARY}"
            ),
            "broker_upstream_timeout",
            "TimeoutError",
        ),
        (
            RuntimeError(
                f"unexpected collection failure {SECRET_CANARY} account={ACCOUNT_CANARY}"
            ),
            "collection_error",
            "RuntimeError",
        ),
    ],
)
def test_snapshot_503_failure_categories_are_closed_and_redacted(
    exc, category, exception_type, caplog
):
    caplog.set_level(logging.WARNING, logger=reconciliation.__name__)
    payload, status = reconciliation.run_read_only_account_snapshot(
        enabled=True,
        account_scope="HK",
        build_read_only_contexts=_raise(exc),
        collect_evidence=lambda *_args, **_kwargs: None,
    )

    assert status == 503
    assert payload == {
        "status": "blocked",
        "reason": "account_snapshot_collection_failed",
    }
    records = _snapshot_failure_records(caplog)
    assert len(records) == 1
    record = records[0]
    assert record.getMessage() == (
        f"account_snapshot_blocked scope=HK category={category} "
        f"exception_type={exception_type}"
    )
    assert record.args == ("HK", category, exception_type)
    assert category in FAILURE_CATEGORIES
    assert record.exc_info is None
    for rendered in (
        json.dumps(payload),
        record.getMessage(),
        repr(record.args),
        caplog.text,
    ):
        assert SECRET_CANARY not in rendered
        assert ACCOUNT_CANARY not in rendered


def test_snapshot_connection_error_is_classified_as_upstream_timeout(caplog):
    caplog.set_level(logging.WARNING, logger=reconciliation.__name__)
    payload, status = reconciliation.run_read_only_account_snapshot(
        enabled=True,
        account_scope="PAPER",
        build_read_only_contexts=_raise(
            ConnectionError(f"connection reset {SECRET_CANARY}")
        ),
        collect_evidence=lambda *_args, **_kwargs: None,
    )

    assert status == 503
    assert payload == {
        "status": "blocked",
        "reason": "account_snapshot_collection_failed",
    }
    records = _snapshot_failure_records(caplog)
    assert len(records) == 1
    assert records[0].getMessage() == (
        "account_snapshot_blocked scope=PAPER category=broker_upstream_timeout "
        "exception_type=ConnectionError"
    )
    assert SECRET_CANARY not in caplog.text
    assert SECRET_CANARY not in repr(records[0].args)


@pytest.mark.parametrize(
    ("exc", "category"),
    [
        (LongBridgeReconciliationReadError("bad data"), "snapshot_data_invalid"),
        (ValueError("bad data"), "snapshot_data_invalid"),
        (RuntimeError("token is expired"), "broker_token_expired"),
        (RuntimeError("401003 access token expired"), "broker_token_expired"),
        (RuntimeError("401004 token invalid"), "broker_auth_rejected"),
        (RuntimeError("403205 ip is not allowed"), "broker_auth_rejected"),
        (RuntimeError("403 forbidden"), "broker_auth_rejected"),
        (PermissionError("denied"), "broker_auth_rejected"),
        (ConnectionError("connection refused"), "broker_upstream_timeout"),
        (RuntimeError("403 secretmanager.versions.access denied"), "collection_error"),
        (RuntimeError("unexpected"), "collection_error"),
    ],
)
def test_failure_classifier_only_returns_closed_categories(exc, category):
    assert reconciliation._classify_account_snapshot_failure(exc) == category
    assert category in FAILURE_CATEGORIES


def test_wrapped_broker_read_timeout_and_google_secret_permission_denied_classify_accurately(caplog):
    class FakeGooglePermissionDenied(Exception):
        __module__ = "google.api_core.exceptions"

    assert (
        reconciliation._classify_account_snapshot_failure(
            FakeGooglePermissionDenied(f"403 Permission denied {SECRET_CANARY}")
        )
        == "collection_error"
    )

    class _FailingTradeContext:
        def account_balance(self):
            raise TimeoutError(f"upstream timed out {SECRET_CANARY}")

    caplog.set_level(logging.WARNING, logger=reconciliation.__name__)
    payload, status = reconciliation.run_read_only_account_snapshot(
        enabled=True,
        account_scope="SG",
        build_read_only_contexts=lambda: (
            object(),
            _FailingTradeContext(),
            {"kind": "deployment_scope_stable", "status": "bound", "id": "a" * 64},
        ),
        collect_evidence=reconciliation.collect_read_only_reconciliation_observations,
    )
    assert status == 503
    assert payload == {"status": "blocked", "reason": "account_snapshot_collection_failed"}
    records = _snapshot_failure_records(caplog)
    assert len(records) == 1
    assert "category=broker_upstream_timeout" in records[0].getMessage()
    assert SECRET_CANARY not in caplog.text
