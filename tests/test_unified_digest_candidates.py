import copy
import json
from copy import deepcopy
from datetime import datetime, timezone
import pytest
from longbridge_platform.notifications import unified
from longbridge_platform.notifications.digest_snapshot.digest_candidates import cycle_evidence, project_reports

TARGET = dict(platform_id="synthetic", strategy_profile="core", service_name="test-service",
    account_scope="test-scope", account_selector=["test-selector"], deployment_selector="test-slot", dry_run_only=False)
NOW = datetime(2026, 10, 16, 2, tzinfo=timezone.utc)


def report(run_id="cycle-1", orders=()):
    return dict(schema_version="runtime_report.v1", platform="synthetic", strategy_profile="core",
        service_name="test-service", runtime_target=deepcopy(TARGET), dry_run=False, status="ok", run_id=run_id,
        started_at="2026-10-16T01:00:00Z", summary={"notification_digest": cycle_evidence(
            {"execution_status": "completed", "broker_submission_done": bool(orders)}, orders)})


def project(reports):
    return project_reports(reports, expected_target=TARGET, opaque_account_uid="synthetic-uid",
        target_id="synthetic-target", now=NOW)["runs"]


def test_all_cycles_aggregate_without_inventing_fills():
    source = [report(), report("cycle-2", [{"status": "filled"}])]
    original = deepcopy(source)
    row = project(source)[0]
    assert (row["order_count"], row["fill_count"], row["cycle_count"], row["status"]) == (1, None, 2, "ok")
    assert source == original
    assert "account_scope" not in row


def test_missing_evidence_is_unknown_not_zero():
    source = report()
    source["summary"] = {}
    row = project([source])[0]
    assert row["fill_count"] is None and row["order_count"] is None and row["status"] == "alert"


@pytest.mark.parametrize("mutation", ["identity", "future", "duplicate", "error"])
def test_bad_source_stays_visible_or_rejects(mutation):
    source = report()
    if mutation == "error":
        source["status"] = "error"
        assert project([source])[0]["status"] == "alert"
        return
    if mutation == "identity": source["runtime_target"]["account_scope"] = "other"
    if mutation == "future": source["started_at"] = "2026-10-17T00:00:00Z"
    with pytest.raises(ValueError):
        project([source, deepcopy(source)] if mutation == "duplicate" else [source])


def test_archive_default_off_and_disabled_target_never_read_or_upload():
    from longbridge_platform.notifications.digest_snapshot.digest_archive import emit
    def forbidden(*args): raise AssertionError("unexpected I/O")
    assert emit({}, read=forbidden, upload=forbidden)["status"] == "disabled"
    assert emit({"QSL_ROUTINE_NOTIFICATION_MODE": "daily_digest", "RUNTIME_TARGET_ENABLED": "false"},
        read=forbidden, upload=forbidden)["status"] == "target_disabled"


def test_archive_aggregates_window_and_uploads_once_without_private_output():
    import json
    from longbridge_platform.notifications.digest_snapshot.digest_archive import emit
    env = dict(QSL_ROUTINE_NOTIFICATION_MODE="daily_digest", RUNTIME_TARGET_ENABLED="true",
        RUNTIME_TARGET_JSON=json.dumps(TARGET), DIGEST_STORE_TARGET="synthetic-slot",
        DIGEST_OPAQUE_ACCOUNT_UID="synthetic-uid", DIGEST_TARGET_ID="synthetic-target",
        EXECUTION_REPORT_GCS_URI="gs://synthetic-reports/archive",
        DIGEST_CANDIDATES_GCS_URI="gs://synthetic-reports/candidates")
    reports = [report("first", [{"status": "filled"}]), report("second")]
    for source in reports: source["started_at"] = "2026-10-15T20:00:00Z"
    def read(args):
        if args[0] == "ls":
            return [{"url": f"gs://synthetic-reports/archive/synthetic/core/2026-10/{i}.json",
                     "metadata": {"updated": "2026-10-15T20:01:00Z"}} for i in range(2)]
        return reports[int(args[1].rsplit("/", 1)[-1].split(".")[0])]
    uploads = []
    result = emit(env, now=NOW, read=read, upload=lambda *args: uploads.append(args))
    assert result["runs"] == 2 and len(uploads) == 1
    assert "/2026-10-15/" in uploads[0][0]
    row = json.loads(uploads[0][1])["runs"][0]
    assert (row["order_count"], row["fill_count"], row["cycle_count"]) == (1, None, 2)
    calls = []
    def failed_upload(*args):
        calls.append(args)
        raise RuntimeError("unknown write outcome")
    with pytest.raises(RuntimeError): emit(env, now=NOW, read=read, upload=failed_upload)
    assert len(calls) == 1


def test_configured_closed_session_proves_idle_without_inventing_runs(monkeypatch):
    import json
    import quant_platform_kit.common.runtime_heartbeat_policy as policy
    from longbridge_platform.notifications.digest_snapshot.digest_archive import emit
    env = dict(QSL_ROUTINE_NOTIFICATION_MODE="daily_digest", RUNTIME_TARGET_ENABLED="true",
        RUNTIME_TARGET_JSON=json.dumps(TARGET), DIGEST_STORE_TARGET="synthetic-slot",
        DIGEST_OPAQUE_ACCOUNT_UID="synthetic-uid", DIGEST_TARGET_ID="synthetic-target",
        EXECUTION_REPORT_GCS_URI="gs://synthetic-reports/archive",
        DIGEST_CANDIDATES_GCS_URI="gs://synthetic-reports/candidates",
        DIGEST_NOTIFICATION_SCHEDULE_JSON=json.dumps({"scheduler": {"main_time": "0 20 * * 1-5", "timezone": "UTC"}}))
    monkeypatch.setattr(policy, "filter_due_targets", lambda *args, **kwargs: ([], True))
    uploads = []
    emit(env, now=NOW, read=lambda args: [], upload=lambda *args: uploads.append(args))
    row = json.loads(uploads[0][1])["runs"][0]
    assert row["actually_ran"] is False and "order_count" not in row and "fill_count" not in row
    monkeypatch.setattr(policy, "filter_due_targets", lambda *args, **kwargs: ([{}], True))
    with pytest.raises(ValueError, match="candidate_due_source_absent"):
        emit(env, now=NOW, read=lambda args: [], upload=lambda *args: uploads.append(args))
    assert len(uploads) == 1


def test_multi_target_bindings_use_each_explicit_enablement_without_a_global_target():
    import json
    from longbridge_platform.notifications.digest_snapshot.digest_archive import emit
    result = emit({"QSL_ROUTINE_NOTIFICATION_MODE": "daily_digest",
        "DIGEST_TARGET_BINDINGS_JSON": json.dumps([{"RUNTIME_TARGET_ENABLED": "false"}])},
        read=lambda args: pytest.fail("disabled target must not be read"),
        upload=lambda *args: pytest.fail("disabled target must not be uploaded"))
    assert result == {"status": "projected", "uploaded": False, "targets": 1}


def test_completed_order_count_is_not_used_as_execution_fill_count():
    source = report(orders=[{"status": "filled"}])
    row = project([source])[0]
    assert row["order_count"] == 1 and row["fill_count"] is None and row["status"] == "ok"
    fills = [{"execution_id": f"synthetic-fill-{i}"} for i in range(3)]
    row = project([report(orders=[{"status": "filled", "fills": fills}])])[0]
    assert row["order_count"] == 1 and row["fill_count"] == 3


class MemoryStore:
    def __init__(self):
        self.backing = {}

    def read(self, key):
        return copy.deepcopy(self.backing.get(key, (None, None)))

    def compare_and_set(self, key, version, value):
        if self.read(key)[0] != version:
            return False
        self.backing[key] = (str(int(version or 0) + 1), copy.deepcopy(value))
        return True


def candidate_env():
    return {
        "RUNTIME_TARGET_ENABLED": "true",
        "RUNTIME_TARGET_JSON": json.dumps(TARGET),
        "DIGEST_TARGET_ID": "synthetic-target",
        "DIGEST_OPAQUE_ACCOUNT_UID": "synthetic-uid",
        "DIGEST_STORE_TARGET": "synthetic-slot",
    }


def candidate_event(env):
    return unified.make_event(
        "routine_cycle", env=env, run_id="synthetic-run",
        occurred_at="2026-10-16T01:00:00Z", order_count=0, fill_count=0,
    ).to_candidate()


def candidate_payload(store):
    return next(value for key, (_, value) in store.backing.items()
                if not key.startswith("candidate_state/"))


@pytest.mark.parametrize("old_counts,new_counts,expected", [
    ({}, None, {}),
    (None, {}, {}),
    (None, None, "missing"),
    ({}, {}, {}),
])
def test_empty_observation_counts_reconcile_symmetrically(old_counts, new_counts, expected):
    env = candidate_env()
    store = MemoryStore()
    fact = candidate_event(env)
    unified.persist_candidate(fact, env=env, store=store, observation_counts=old_counts)
    unified.persist_candidate(fact, env=env, store=store, observation_counts=new_counts)
    row = candidate_payload(store)["runs"][0]
    if expected == "missing":
        assert "routine_observation_counts" not in row
    else:
        assert row["routine_observation_counts"] == expected


@pytest.mark.parametrize("old_counts,new_counts", [
    ({"watch": 1}, {"watch": 2}),
    ({}, {"watch": 1}),
    ({"watch": 1}, {}),
])
def test_nonempty_observation_counts_still_conflict(old_counts, new_counts):
    env = candidate_env()
    store = MemoryStore()
    fact = candidate_event(env)
    unified.persist_candidate(fact, env=env, store=store, observation_counts=old_counts)
    before = deepcopy(store.backing)
    with pytest.raises(ValueError, match="candidate_plugin_observations_conflict"):
        unified.persist_candidate(fact, env=env, store=store, observation_counts=new_counts)
    assert store.backing == before


@pytest.mark.parametrize("bad", [
    {"unknown": 1}, {"watch": True}, {"watch": -1}, {"watch": "1"}, [], True, -1, 1.5, "1",
])
def test_invalid_observation_counts_fail_closed(bad):
    env = candidate_env()
    store = MemoryStore()
    with pytest.raises(ValueError, match="candidate_plugin_observations_invalid"):
        unified.persist_candidate(candidate_event(env), env=env, store=store, observation_counts=bad)
    assert store.backing == {}


def paused_env(**overrides):
    env = {
        "RUNTIME_TARGET_ENABLED": "false",
        "LONGBRIDGE_EMIT_PAUSED_RECEIPT": "true",
        "RUNTIME_TARGET_JSON": json.dumps(TARGET),
        "DIGEST_TARGET_ID": "synthetic-target",
        "DIGEST_OPAQUE_ACCOUNT_UID": "synthetic-uid",
        "DIGEST_STORE_TARGET": "synthetic-slot",
        "DIGEST_CANDIDATES_GCS_URI": "gs://example-candidates/notification",
        "QSL_NOTIFICATION_MARKER_GCS_URI": "gs://example-markers/notification",
    }
    env.update(overrides)
    return env


def forbidden(*args, **kwargs):
    raise AssertionError("paused receipt must not read reports or brokers")


@pytest.mark.parametrize("flag", [None, "", "false", "1", "yes", "paused"])
def test_paused_receipt_is_opt_in_and_default_is_unchanged(flag):
    env = paused_env()
    env.pop("LONGBRIDGE_EMIT_PAUSED_RECEIPT", None)
    if flag is not None:
        env["LONGBRIDGE_EMIT_PAUSED_RECEIPT"] = flag
    assert unified.emit_archived(env, now=NOW, read=forbidden, store=forbidden) == {
        "status": "target_disabled", "uploaded": False,
    }


def test_disabled_target_emits_clean_paused_candidate_without_io(monkeypatch):
    monkeypatch.setattr(unified, "GCSNotificationStore", lambda *args, **kwargs: pytest.fail(
        "paused receipt must not construct a cloud store when one is injected"))
    env = paused_env()
    store = MemoryStore()
    result = unified.emit_archived(env, now=NOW, read=forbidden, store=store)
    assert result == {"status": "paused", "uploaded": True, "runs": 0}
    payload = candidate_payload(store)
    assert payload["schema_version"] == "qsl.digest_candidates.v1"
    assert "notification_events" not in payload and "notification_source_runs" not in payload
    assert len(payload["runs"]) == 1
    row = payload["runs"][0]
    assert (row["platform_id"], row["strategy_profile"], row["opaque_account_uid"], row["target_id"]) == (
        "synthetic", "core", "synthetic-uid", "synthetic-target")
    assert row["business_day"] == "2026-10-15"
    assert row["source_run_id"] == "paused-2026-10-15"
    assert row["actually_ran"] is False
    assert row["status"] == "ok"
    assert row["reason_code"] == "paused"
    assert row["execution_status"] == "not_run"
    assert row["as_of"] == NOW.isoformat()
    assert row["order_count"] is None and row["fill_count"] is None
    assert row["cycle_count"] == 0
    assert row["field_status"] == {"order_count": "unknown", "fill_count": "unknown", "cycle_count": "known"}


def test_paused_receipt_accepts_trimmed_case_insensitive_true():
    store = MemoryStore()
    unified.emit_archived(paused_env(LONGBRIDGE_EMIT_PAUSED_RECEIPT=" TRUE "),
        now=NOW, read=forbidden, store=store)
    assert candidate_payload(store)["runs"][0]["reason_code"] == "paused"


def test_paused_receipt_is_deterministic_and_idempotent():
    env = paused_env()
    store = MemoryStore()
    first = unified.emit_archived(env, now=NOW, read=forbidden, store=store)
    before = deepcopy(store.backing)
    second = unified.emit_archived(env, now=NOW, read=forbidden, store=store)
    assert first == second == {"status": "paused", "uploaded": True, "runs": 0}
    assert store.backing == before
    assert candidate_payload(store)["runs"][0]["source_run_id"] == "paused-2026-10-15"


def test_paused_receipt_preserves_existing_events_and_rejects_binding_conflict():
    env = paused_env()
    store = MemoryStore()
    identity, _ = unified.target_binding(env, allow_disabled=True)
    key = f"{identity['platform_id']}/2026-10-15/synthetic-slot"
    existing_event = {"event_id": "evt-1", "kind": "notice"}
    assert store.compare_and_set(
        f"candidate_state/{key}",
        None,
        {
            "schema_version": "qsl.digest_candidates.v1",
            "notification_scope_key": unified._hash(identity),
            "notification_events": {"evt-1": existing_event},
            "notification_source_runs": {},
            "notification_conflicts": [],
            "runs": [],
        },
    )
    unified.emit_archived(env, now=NOW, read=forbidden, store=store)
    _, state = store.read(f"candidate_state/{key}")
    assert state["notification_events"] == {"evt-1": existing_event}

    conflicting = paused_env(
        DIGEST_MATRIX_TARGET_ID="synthetic-target",
        DIGEST_TARGET_BINDINGS_JSON=json.dumps([{
            "DIGEST_TARGET_ID": "synthetic-target",
            "RUNTIME_TARGET_ENABLED": "true",
            "DIGEST_STORE_TARGET": "synthetic-slot",
            "DIGEST_OPAQUE_ACCOUNT_UID": "synthetic-uid",
        }]),
    )
    with pytest.raises(ValueError, match="notification_target_binding_conflict"):
        unified.emit_archived(conflicting, now=NOW, read=forbidden, store=MemoryStore())


def test_paused_receipt_resolves_digest_target_bindings():
    env = paused_env(
        DIGEST_MATRIX_TARGET_ID="synthetic-target",
        DIGEST_TARGET_BINDINGS_JSON=json.dumps([{
            "DIGEST_TARGET_ID": "synthetic-target",
            "RUNTIME_TARGET_ENABLED": "false",
            "DIGEST_STORE_TARGET": "binding-slot",
            "DIGEST_OPAQUE_ACCOUNT_UID": "binding-uid",
            "DIGEST_CANDIDATES_GCS_URI": "gs://example-candidates/binding",
        }]),
    )
    store = MemoryStore()
    unified.emit_archived(env, now=NOW, read=forbidden, store=store)
    row = candidate_payload(store)["runs"][0]
    assert row["target_id"] == "synthetic-target"
    assert row["opaque_account_uid"] == "binding-uid"
    assert "binding-slot" in next(key for key in store.backing if not key.startswith("candidate_state/"))


def test_paused_receipt_fails_closed_without_candidate_store():
    env = paused_env()
    env.pop("DIGEST_CANDIDATES_GCS_URI")
    store = MemoryStore()
    with pytest.raises(ValueError, match="notification_store_configuration_missing"):
        unified.emit_archived(env, now=NOW, read=forbidden, store=store)
    assert store.backing == {}


def test_active_target_binding_still_rejects_disabled_targets():
    env = paused_env()
    with pytest.raises(ValueError, match="notification_target_not_enabled"):
        unified.target_binding(env)
    identity, target = unified.target_binding(env, allow_disabled=True)
    assert identity == {
        "platform_id": "synthetic", "strategy_profile": "core",
        "target_id": "synthetic-target", "opaque_account_uid": "synthetic-uid",
    }
    assert target["account_scope"] == "test-scope"

    disabled_json = {**TARGET, "runtime_target_enabled": False}
    env = paused_env(RUNTIME_TARGET_ENABLED="true", RUNTIME_TARGET_JSON=json.dumps(disabled_json))
    with pytest.raises(ValueError, match="notification_target_not_enabled"):
        unified.target_binding(env)
    assert unified.target_binding(env, allow_disabled=True)[1]["runtime_target_enabled"] is False


def test_paused_receipt_requires_disabled_target():
    env = paused_env(RUNTIME_TARGET_ENABLED="true",
                     EXECUTION_REPORT_GCS_URI="gs://example-reports/archive")
    store = MemoryStore()
    with pytest.raises(ValueError, match="candidate_source_absent"):
        unified.emit_archived(env, now=NOW, read=lambda args: [], store=store)
    assert store.backing == {}
    with pytest.raises(ValueError, match="notification_target_binding_conflict"):
        unified._emit_paused_receipt(env, current=NOW, store=store)


@pytest.mark.parametrize("occurred_at", [
    "2026-10-15T14:00:00Z",  # 22:00 SGT (pre-midnight US open inside 2026-10-15 SGT window)
    "2026-10-15T20:00:00Z",  # 04:00 SGT Oct 16 (post-midnight US close still inside 2026-10-15 SGT window)
])
def test_paused_receipt_fails_closed_when_real_runs_exist_in_state(occurred_at):
    store = MemoryStore()
    run_env = {
        **candidate_env(),
        "DIGEST_CANDIDATES_GCS_URI": "gs://example-candidates/notification",
        "QSL_NOTIFICATION_MARKER_GCS_URI": "gs://example-markers/notification",
    }
    # Persist a genuine run inside the 2026-10-15 SGT window ([2026-10-15 06:00+08, 2026-10-16 06:00+08)).
    event = unified.make_event(
        "routine_cycle", env=run_env, run_id="synthetic-run",
        occurred_at=occurred_at, order_count=0, fill_count=0,
    ).to_candidate()
    assert event["business_day"] == "2026-10-15"
    unified.persist_candidate(event, env=run_env, store=store)
    state_key = next(k for k in store.backing if k.startswith("candidate_state/"))
    assert "/2026-10-15/" in state_key
    assert store.backing[state_key][1]["notification_source_runs"], "persist_candidate must populate notification_source_runs"
    before = deepcopy(store.backing)
    with pytest.raises(ValueError, match="notification_paused_contradicts_runs"):
        unified.emit_archived(paused_env(), now=NOW, read=forbidden, store=store)
    assert store.backing == before


@pytest.mark.parametrize("occurred_at", [
    "2026-10-15T14:00:00Z",
    "2026-10-15T20:00:00Z",
])
def test_real_run_fails_closed_when_paused_receipt_already_exists(occurred_at):
    store = MemoryStore()
    unified.emit_archived(paused_env(), now=NOW, read=forbidden, store=store)
    before = deepcopy(store.backing)
    run_env = {
        **candidate_env(),
        "DIGEST_CANDIDATES_GCS_URI": "gs://example-candidates/notification",
        "QSL_NOTIFICATION_MARKER_GCS_URI": "gs://example-markers/notification",
    }
    event = unified.make_event(
        "routine_cycle", env=run_env, run_id="synthetic-run",
        occurred_at=occurred_at, order_count=0, fill_count=0,
    ).to_candidate()
    assert event["business_day"] == "2026-10-15"
    with pytest.raises(ValueError, match="candidate_non_execution_conflict"):
        unified.persist_candidate(event, env=run_env, store=store)
    assert store.backing == before


def test_paused_receipt_fail_closed_guards_scope_history_cas_and_marker_prefix():
    env = paused_env()
    identity, _ = unified.target_binding(env, allow_disabled=True)
    key = f"{identity['platform_id']}/2026-10-15/synthetic-slot"

    # 1. Existing candidate object without candidate_state -> history unknown.
    history_store = MemoryStore()
    assert history_store.compare_and_set(key, None, {"schema_version": "qsl.digest_candidates.v1", "runs": []})
    with pytest.raises(ValueError, match="notification_candidate_history_unknown"):
        unified.emit_archived(env, now=NOW, read=forbidden, store=history_store)

    # 2. Scope key conflict -> fail closed.
    scope_store = MemoryStore()
    assert scope_store.compare_and_set(
        f"candidate_state/{key}", None,
        {"schema_version": "qsl.digest_candidates.v1", "notification_scope_key": "different-scope",
         "notification_events": {}, "notification_source_runs": {}, "notification_conflicts": [], "runs": []},
    )
    with pytest.raises(ValueError, match="notification_candidate_scope_conflict"):
        unified.emit_archived(env, now=NOW, read=forbidden, store=scope_store)

    # 2b. Non-paused run row in previous['runs'] with empty notification_source_runs -> fails closed.
    legacy_run_store = MemoryStore()
    assert legacy_run_store.compare_and_set(
        f"candidate_state/{key}", None,
        {"schema_version": "qsl.digest_candidates.v1", "notification_scope_key": unified._hash(identity),
         "notification_events": {}, "notification_source_runs": {}, "notification_conflicts": [],
         "runs": [{**identity, "business_day": "2026-10-15", "actually_ran": True, "status": "ok"}]},
    )
    with pytest.raises(ValueError, match="notification_paused_contradicts_runs"):
        unified.emit_archived(env, now=NOW, read=forbidden, store=legacy_run_store)

    # 3. Concurrent CAS failure -> CandidatePersistenceError.
    class FailingCasStore(MemoryStore):
        def compare_and_set(self, _key, _version, _value):
            return False

    with pytest.raises(unified.CandidatePersistenceError, match="notification_candidate_concurrent_update"):
        unified.emit_archived(env, now=NOW, read=forbidden, store=FailingCasStore())

    # 4. Missing marker store prefix fails closed even when store is injected.
    missing_marker = paused_env()
    missing_marker.pop("QSL_NOTIFICATION_MARKER_GCS_URI")
    with pytest.raises(ValueError, match="notification_store_configuration_missing"):
        unified.emit_archived(missing_marker, now=NOW, read=forbidden, store=MemoryStore())


@pytest.mark.parametrize("stamp,expected_day", [
    (datetime(2026, 10, 16, 2, 0, tzinfo=timezone.utc), "2026-10-15"),   # Fri 10:00 SGT -> Thu
    (datetime(2026, 10, 18, 2, 0, tzinfo=timezone.utc), "2026-10-17"),   # Sun 10:00 SGT -> Sat
    (datetime(2026, 10, 19, 2, 0, tzinfo=timezone.utc), "2026-10-18"),   # Mon 10:00 SGT -> Sun
    (datetime(2026, 10, 16, 21, 59, tzinfo=timezone.utc), "2026-10-15"), # Sat 05:59 SGT (still Fri window) -> Thu
    (datetime(2026, 10, 16, 22, 0, tzinfo=timezone.utc), "2026-10-16"),  # Sat 06:00 SGT (new Sat window) -> Fri
])
def test_paused_receipt_completed_business_day_matches_sgt_window(stamp, expected_day):
    store = MemoryStore()
    unified.emit_archived(paused_env(), now=stamp, read=forbidden, store=store)
    row = candidate_payload(store)["runs"][0]
    assert row["business_day"] == expected_day
    assert row["source_run_id"] == f"paused-{expected_day}"


def test_explicit_none_in_existing_observation_counts_reconciles_empty_and_rejects_non_empty():
    env = candidate_env()
    store = MemoryStore()
    fact = candidate_event(env)
    unified.persist_candidate(fact, env=env, store=store, observation_counts=None)
    state_key = next(k for k in store.backing if k.startswith("candidate_state/"))
    version, state = store.read(state_key)
    state["notification_source_runs"][fact["source_run_id"]]["routine_observation_counts"] = None
    assert store.compare_and_set(state_key, version, state)
    with pytest.raises(ValueError, match="candidate_plugin_observations_conflict"):
        unified.persist_candidate(fact, env=env, store=store, observation_counts={"watch": 1})
    unified.persist_candidate(fact, env=env, store=store, observation_counts={})
    assert candidate_payload(store)["runs"][0]["routine_observation_counts"] == {}


def test_paused_receipt_two_store_production_wiring_and_cross_store_interlock(monkeypatch):
    env = paused_env()
    stores_by_uri = {}

    def fake_store_factory(uri):
        return stores_by_uri.setdefault(uri, MemoryStore())

    monkeypatch.setattr(unified, "GCSNotificationStore", fake_store_factory)
    result = unified.emit_archived(env, now=NOW, read=forbidden, store=None)
    assert result == {"status": "paused", "uploaded": True, "runs": 0}
    candidates_store = stores_by_uri[env["DIGEST_CANDIDATES_GCS_URI"]]
    marker_store = stores_by_uri[env["QSL_NOTIFICATION_MARKER_GCS_URI"]]
    assert candidates_store is not marker_store
    assert any(k.startswith("candidate_state/") for k in marker_store.backing)
    assert not any(k.startswith("candidate_state/") for k in candidates_store.backing)
    assert any(not k.startswith("candidate_state/") for k in candidates_store.backing)

    # End-to-end two-store interlock (both directions) using real persist_candidate(..., store=None)
    # on the same business_day ("2026-10-15") as NOW.
    def same_day_event(target_env):
        return unified.make_event(
            "routine_cycle", env=target_env, run_id="synthetic-run",
            occurred_at="2026-10-15T15:00:00Z", order_count=0, fill_count=0,
        ).to_candidate()

    # Direction 1: paused receipt already persisted via two-store wiring must reject a real run.
    cand_env_1 = candidate_env()
    cand_env_1["DIGEST_CANDIDATES_GCS_URI"] = env["DIGEST_CANDIDATES_GCS_URI"]
    cand_env_1["QSL_NOTIFICATION_MARKER_GCS_URI"] = env["QSL_NOTIFICATION_MARKER_GCS_URI"]
    with pytest.raises(ValueError, match="candidate_non_execution_conflict"):
        unified.persist_candidate(same_day_event(cand_env_1), env=cand_env_1, store=None)

    # Direction 2: real run persisted via two-store wiring must reject a subsequent paused receipt.
    stores_dir2 = {}
    monkeypatch.setattr(unified, "GCSNotificationStore", lambda uri: stores_dir2.setdefault(uri, MemoryStore()))
    cand_env_2 = candidate_env()
    cand_env_2["DIGEST_CANDIDATES_GCS_URI"] = env["DIGEST_CANDIDATES_GCS_URI"]
    cand_env_2["QSL_NOTIFICATION_MARKER_GCS_URI"] = env["QSL_NOTIFICATION_MARKER_GCS_URI"]
    unified.persist_candidate(same_day_event(cand_env_2), env=cand_env_2, store=None)
    assert stores_dir2[cand_env_2["DIGEST_CANDIDATES_GCS_URI"]] is not stores_dir2[cand_env_2["QSL_NOTIFICATION_MARKER_GCS_URI"]]
    with pytest.raises(ValueError, match="notification_paused_contradicts_runs"):
        unified.emit_archived(env, now=NOW, read=forbidden, store=None)


def test_matrix_disabled_without_paused_flag_fails_closed():
    env = candidate_env()
    env.pop("RUNTIME_TARGET_ENABLED", None)
    env["DIGEST_MATRIX_TARGET_ID"] = "sg-slot"
    env["DIGEST_TARGET_BINDINGS_JSON"] = json.dumps([{
        "DIGEST_TARGET_ID": "sg-slot",
        "RUNTIME_TARGET_ENABLED": "false",
    }])
    with pytest.raises(ValueError, match="notification_target_not_enabled"):
        unified.emit_archived(env, now=NOW, read=forbidden, store=MemoryStore())


def test_matrix_binding_initiated_pause_and_json_enablement_conflict():
    # Outer env has RUNTIME_TARGET_ENABLED unset/true; the selected matrix binding
    # disables the target and enables the opt-in paused receipt.
    base = paused_env()
    base.pop("RUNTIME_TARGET_ENABLED", None)
    base.pop("LONGBRIDGE_EMIT_PAUSED_RECEIPT", None)
    base["DIGEST_MATRIX_TARGET_ID"] = "sg-slot"
    base["DIGEST_TARGET_BINDINGS_JSON"] = json.dumps([{
        "DIGEST_TARGET_ID": "sg-slot",
        "RUNTIME_TARGET_ENABLED": "false",
        "LONGBRIDGE_EMIT_PAUSED_RECEIPT": "true",
    }])
    store = MemoryStore()
    result = unified.emit_archived(base, now=NOW, read=forbidden, store=store)
    assert result == {"status": "paused", "uploaded": True, "runs": 0}
    row = candidate_payload(store)["runs"][0]
    assert row["reason_code"] == "paused"
    assert row["actually_ran"] is False
    assert row["business_day"] == "2026-10-15"

    # If the matrix binding disables the target while RUNTIME_TARGET_JSON says enabled, fail closed.
    conflict_env = dict(base)
    target_json = json.loads(conflict_env["RUNTIME_TARGET_JSON"])
    target_json["runtime_target_enabled"] = True
    conflict_env["RUNTIME_TARGET_JSON"] = json.dumps(target_json)
    with pytest.raises(ValueError, match="notification_target_binding_conflict"):
        unified.emit_archived(conflict_env, now=NOW, read=forbidden, store=MemoryStore())


def test_paused_receipt_rejects_corrupt_state_schema_slot_and_json_enablement_conflict():
    env = paused_env()
    identity, _ = unified.target_binding(env, allow_disabled=True)
    key = f"{identity['platform_id']}/2026-10-15/synthetic-slot"

    # 1. Non-Mapping entry in previous['runs'] fails closed instead of being overwritten.
    corrupt_run_store = MemoryStore()
    assert corrupt_run_store.compare_and_set(
        f"candidate_state/{key}", None,
        {"schema_version": "qsl.digest_candidates.v1", "notification_scope_key": unified._hash(identity),
         "notification_events": {}, "notification_source_runs": {}, "notification_conflicts": [],
         "runs": ["legacy-string-row"]},
    )
    with pytest.raises(ValueError, match="notification_paused_contradicts_runs"):
        unified.emit_archived(env, now=NOW, read=forbidden, store=corrupt_run_store)

    # 2. Unknown schema_version or present-but-falsy candidate_state fails closed.
    for bad_state in (
        {"schema_version": "qsl.digest_candidates.v2", "notification_scope_key": unified._hash(identity),
         "notification_events": {}, "notification_source_runs": {}, "notification_conflicts": [], "runs": []},
        {},
    ):
        future_schema_store = MemoryStore()
        assert future_schema_store.compare_and_set(f"candidate_state/{key}", None, bad_state)
        with pytest.raises(ValueError, match="notification_candidate_history_unknown"):
            unified.emit_archived(env, now=NOW, read=forbidden, store=future_schema_store)

    # 3. RUNTIME_TARGET_ENABLED=false with JSON runtime_target_enabled=True fails closed.
    conflict_env = paused_env()
    target_json = json.loads(conflict_env["RUNTIME_TARGET_JSON"])
    target_json["runtime_target_enabled"] = True
    conflict_env["RUNTIME_TARGET_JSON"] = json.dumps(target_json)
    with pytest.raises(ValueError, match="notification_target_binding_conflict"):
        unified.emit_archived(conflict_env, now=NOW, read=forbidden, store=MemoryStore())

    # 4. Invalid DIGEST_STORE_TARGET slot fails closed.
    bad_slot_env = paused_env()
    bad_slot_env["DIGEST_STORE_TARGET"] = "Invalid/Slot"
    with pytest.raises(ValueError, match="candidate_store_identity_missing"):
        unified.emit_archived(bad_slot_env, now=NOW, read=forbidden, store=MemoryStore())

    # 5. Corrupt non-Mapping stored routine_observation_counts fails closed.
    cand_env = candidate_env()
    obs_store = MemoryStore()
    fact = candidate_event(cand_env)
    unified.persist_candidate(fact, env=cand_env, store=obs_store, observation_counts=None)
    state_key = next(k for k in obs_store.backing if k.startswith("candidate_state/"))
    version, state = obs_store.read(state_key)
    state["notification_source_runs"][fact["source_run_id"]]["routine_observation_counts"] = "corrupt"
    assert obs_store.compare_and_set(state_key, version, state)
    with pytest.raises(ValueError, match="candidate_plugin_observations_invalid"):
        unified.persist_candidate(fact, env=cand_env, store=obs_store, observation_counts={})
