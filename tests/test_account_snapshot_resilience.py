"""Resilience contracts for the read-only account snapshot surface."""

from __future__ import annotations

import hashlib
import json
import logging

from longbridge_platform.application import broker_reconciliation as reconciliation
from longbridge_platform.application import daily_account_history as history
from longbridge_platform.application.runtime_composer import LongBridgeRuntimeComposer
from longbridge_platform.application.broker_reconciliation import (
    ACCOUNT_SNAPSHOT_STABLE_BINDING_ENV_NAME,
    ACCOUNT_SNAPSHOT_STABLE_SOURCE_BINDING_KIND,
    LongBridgeReconciliationReadError,
)

SECRET_MARKER = "SENSITIVE-TOKEN-XYZ999"


def _env_reader(env):
    return lambda name, default="": env.get(name, default)


def _binding_payload(**overrides):
    payload = {
        "version_name": "projects/p/secrets/token/versions/3",
        "project_id": "project-1",
        "service": "lb-service",
        "revision": "lb-service-00001",
        "account_scope": "HK",
        "region": "asia-east1",
    }
    payload.update(overrides)
    return payload


def test_stable_binding_flag_requires_an_explicit_true():
    for value, expected in (
        ("true", True),
        ("TRUE", True),
        (" true ", True),
        ("false", False),
        ("1", False),
        ("", False),
        (None, False),
    ):
        env = {} if value is None else {ACCOUNT_SNAPSHOT_STABLE_BINDING_ENV_NAME: value}
        assert (
            reconciliation.account_snapshot_stable_binding_enabled(_env_reader(env))
            is expected
        )


def test_stable_binding_flag_is_exported():
    assert "ACCOUNT_SNAPSHOT_STABLE_BINDING_ENV_NAME" in reconciliation.__all__
    assert "account_snapshot_stable_binding_enabled" in reconciliation.__all__


def test_stable_binding_default_keeps_the_legacy_digest():
    payload = _binding_payload()
    expected_legacy = hashlib.sha256(
        json.dumps(
            {
                "account_scope": "HK",
                "project_id": "project-1",
                "region": "asia-east1",
                "revision": "lb-service-00001",
                "service": "lb-service",
                "version_name": "projects/p/secrets/token/versions/3",
            },
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    expected_stable = hashlib.sha256(
        json.dumps(
            {
                "account_scope": "HK",
                "project_id": "project-1",
                "region": "asia-east1",
                "service": "lb-service",
            },
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()

    legacy_default = reconciliation.build_account_snapshot_source_binding(**payload)
    legacy_explicit = reconciliation.build_account_snapshot_source_binding(
        **payload, stable_binding=False
    )
    stable = reconciliation.build_account_snapshot_source_binding(**payload, stable_binding=True)

    assert legacy_default == legacy_explicit
    assert legacy_default["id"] == expected_legacy
    assert stable["id"] == expected_stable
    assert legacy_default["id"] != stable["id"]


def test_stable_binding_ignores_revision_and_version_name_changes():
    common = _binding_payload()
    bound = reconciliation.build_account_snapshot_source_binding(**common, stable_binding=True)

    assert bound["kind"] == ACCOUNT_SNAPSHOT_STABLE_SOURCE_BINDING_KIND
    assert bound["status"] == "bound"
    assert isinstance(bound["id"], str)
    assert len(bound["id"]) == 64

    for changed in (
        _binding_payload(revision="lb-service-00002"),
        _binding_payload(version_name="projects/p/secrets/token/versions/4"),
    ):
        assert (
            reconciliation.build_account_snapshot_source_binding(**changed, stable_binding=True)
            == bound
        )
    assert bound["kind"] in history.VALID_SOURCE_KINDS


def test_stable_binding_changes_with_deployment_identity_or_region():
    common = _binding_payload()
    bound = reconciliation.build_account_snapshot_source_binding(**common, stable_binding=True)
    changed = [
        _binding_payload(project_id="project-2"),
        _binding_payload(service="lb-service-b"),
        _binding_payload(account_scope="SG"),
        _binding_payload(region="asia-southeast1"),
        _binding_payload(region=""),
    ]
    changed_ids = [
        reconciliation.build_account_snapshot_source_binding(**item, stable_binding=True)["id"]
        for item in changed
    ]

    assert all(digest != bound["id"] for digest in changed_ids)
    assert len(set(changed_ids)) == len(changed)


def test_stable_binding_fails_closed_without_revision_or_version_name():
    for missing in (
        {"revision": None},
        {"revision": " "},
        {"version_name": None},
        {"version_name": ""},
    ):
        payload = _binding_payload(**missing)
        assert reconciliation.build_account_snapshot_source_binding(
            **payload, stable_binding=True
        ) == {
            "kind": ACCOUNT_SNAPSHOT_STABLE_SOURCE_BINDING_KIND,
            "status": "unavailable",
            "id": None,
        }


class _SnapshotBootstrap:
    def __init__(self, version_name):
        self.version_name = version_name

    def build_account_snapshot_contexts(self, *, fetch_token_with_metadata_fn):
        return "quote", "trade", self.version_name


class _SnapshotComposerStub:
    project_id = "project-1"
    account_region = "HK"
    fetch_token_with_metadata_fn = staticmethod(lambda *_args, **_kwargs: None)

    def __init__(self, env, version_name):
        self.env_reader = _env_reader(env)
        self._bootstrap = _SnapshotBootstrap(version_name)

    def _build_order_free_bootstrap(self):
        return self._bootstrap


def _snapshot_binding(env, *, revision, version_name):
    composer = _SnapshotComposerStub(
        {
            "K_SERVICE": "lb-service",
            "K_REVISION": revision,
            "CLOUD_RUN_REGION": "asia-east1",
            **env,
        },
        version_name,
    )
    return LongBridgeRuntimeComposer.build_account_snapshot_broker_contexts(composer)[2]


def test_composer_forwards_stable_binding_flag():
    version_name = "projects/p/secrets/token/versions/3"
    stable_env = {ACCOUNT_SNAPSHOT_STABLE_BINDING_ENV_NAME: "true"}

    stable_a = _snapshot_binding(stable_env, revision="lb-service-00001", version_name=version_name)
    stable_b = _snapshot_binding(stable_env, revision="lb-service-00002", version_name=version_name)
    assert stable_a == stable_b
    assert stable_a["status"] == "bound"

    unset_a = _snapshot_binding({}, revision="lb-service-00001", version_name=version_name)
    unset_b = _snapshot_binding({}, revision="lb-service-00002", version_name=version_name)
    assert unset_a["id"] != unset_b["id"]

    false_a = _snapshot_binding(
        {ACCOUNT_SNAPSHOT_STABLE_BINDING_ENV_NAME: "false"},
        revision="lb-service-00001",
        version_name=version_name,
    )
    false_b = _snapshot_binding(
        {ACCOUNT_SNAPSHOT_STABLE_BINDING_ENV_NAME: "false"},
        revision="lb-service-00002",
        version_name=version_name,
    )
    assert false_a["id"] != false_b["id"]
    assert stable_a["id"] != unset_a["id"]


def _raise(exc):
    def _builder():
        raise exc

    return _builder


def _log_records(caplog):
    return [
        record
        for record in caplog.records
        if record.getMessage().startswith("account_snapshot_blocked")
    ]


def test_snapshot_failure_categories_are_redacted_and_closed(caplog):
    caplog.set_level(logging.WARNING, logger=reconciliation.__name__)
    cases = (
        (
            LongBridgeReconciliationReadError(f"{SECRET_MARKER} timeout is not data"),
            "snapshot_data_invalid",
            "LongBridgeReconciliationReadError",
        ),
        (
            TimeoutError(f"upstream timed out {SECRET_MARKER}"),
            "broker_upstream_timeout",
            "TimeoutError",
        ),
        (
            RuntimeError(f"access token expired {SECRET_MARKER}"),
            "broker_token_expired",
            "RuntimeError",
        ),
        (
            RuntimeError(f"connection refused: unauthorized app key {SECRET_MARKER}"),
            "broker_auth_rejected",
            "RuntimeError",
        ),
        (
            RuntimeError(f"unexpected failure id=94012 {SECRET_MARKER}"),
            "collection_error",
            "RuntimeError",
        ),
    )

    for exc, category, exception_type in cases:
        caplog.clear()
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
        records = _log_records(caplog)
        assert len(records) == 1
        record = records[0]
        assert record.getMessage() == (
            f"account_snapshot_blocked scope=HK category={category} exception_type={exception_type}"
        )
        assert record.args == ("HK", category, exception_type)
        for rendered in (
            json.dumps(payload),
            record.getMessage(),
            repr(record.args),
            caplog.text,
        ):
            assert SECRET_MARKER not in rendered


def test_snapshot_connection_error_is_classified_as_upstream_timeout(caplog):
    caplog.set_level(logging.WARNING, logger=reconciliation.__name__)
    payload, status = reconciliation.run_read_only_account_snapshot(
        enabled=True,
        account_scope="PAPER",
        build_read_only_contexts=_raise(
            ConnectionError(f"connection reset {SECRET_MARKER}")
        ),
        collect_evidence=lambda *_args, **_kwargs: None,
    )

    assert status == 503
    assert payload == {
        "status": "blocked",
        "reason": "account_snapshot_collection_failed",
    }
    records = _log_records(caplog)
    assert len(records) == 1
    assert records[0].getMessage() == (
        "account_snapshot_blocked scope=PAPER category=broker_upstream_timeout "
        "exception_type=ConnectionError"
    )
    assert SECRET_MARKER not in caplog.text
    assert SECRET_MARKER not in repr(records[0].args)


def test_stable_binding_passes_public_sanitizer_and_history_producer():
    from datetime import datetime, timezone
    import pytest

    assert history.STABLE_SOURCE_KIND == ACCOUNT_SNAPSHOT_STABLE_SOURCE_BINDING_KIND
    assert history.VALID_SOURCE_KINDS == reconciliation.ACCOUNT_SNAPSHOT_VALID_SOURCE_BINDING_KINDS

    stable = reconciliation.build_account_snapshot_source_binding(
        **_binding_payload(), stable_binding=True
    )
    sanitized = reconciliation._public_account_snapshot_source_binding(stable)
    assert sanitized == stable

    malformed_stable = {
        "kind": ACCOUNT_SNAPSHOT_STABLE_SOURCE_BINDING_KIND,
        "status": "bound",
        "id": "not-a-hex-digest",
    }
    assert reconciliation._public_account_snapshot_source_binding(malformed_stable) == {
        "kind": ACCOUNT_SNAPSHOT_STABLE_SOURCE_BINDING_KIND,
        "status": "unavailable",
        "id": None,
    }

    now = datetime.now(timezone.utc)
    cfg = history._ProducerConfig(
        project_id="project-1",
        target_id="hk",
        account_scope="HK",
        prefix="gs://example-bucket/longbridge/account_snapshots",
    )
    raw_body, obj_name = history._producer_history_object(
        cfg,
        stable,
        balances=[{"currency": "HKD", "net_assets": "100.00", "total_cash": "100.00"}],
        cash=[{
            "currency": "HKD",
            "available_cash": "100.00",
            "frozen_cash": "0.00",
            "settling_cash": "0.00",
        }],
        started=now,
        finished=now,
    )
    assert stable["id"] in obj_name
    parsed = json.loads(raw_body)
    assert parsed["source_binding"] == stable

    with pytest.raises(history._Rejected):
        history._producer_history_object(
            cfg,
            {"kind": ["unhashable"], "status": "bound", "id": stable["id"]},
            balances=[],
            cash=[],
            started=now,
            finished=now,
        )
