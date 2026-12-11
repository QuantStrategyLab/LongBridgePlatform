#!/usr/bin/env python3
"""Trigger one internal LongBridge probe and sync its bounded GCS observation."""

from __future__ import annotations

import json
import inspect
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, time as datetime_time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_ROOT = _REPO_ROOT / "src"
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from longbridge_platform.application.daily_account_history import (  # noqa: E402
    HISTORY_SCHEMA,
    OBSERVATION_WINDOW,
    SNAPSHOT_SCHEMA,
    SOURCE_KIND,
    VALID_SOURCE_KINDS,
    DailyAccountRecordResult,
    _BALANCE_FIELDS,
    _BINDING_ID,
    _BUCKET,
    _CASH_FIELDS,
    _CURRENCY,
    _DECIMAL_TEXT,
    _FORBIDDEN_PREFIX_PARTS,
    _HISTORY_POSITION_FIELDS,
    _POSITION_SYMBOL,
    _PRODUCER_DECIMAL,
    _PRODUCER_WRITE_TIMEOUT_SECONDS,
    _PROJECT_ID,
    _TARGET_ID,
    _ProducerConfig,
    _Rejected,
    _history_positions_valid,
    _independent_position_rows,
    _producer_config,
    _producer_create_bounded,
    _producer_financing_rows,
    _producer_gcs_prefix,
    _producer_history_object,
    _producer_money_rows,
    record_projected_daily_account,
)

try:
    from scripts import _daily_account_snapshot_helpers as _helpers
except ModuleNotFoundError:  # executed as `python scripts/record_daily_account_snapshot.py`
    import _daily_account_snapshot_helpers as _helpers  # type: ignore[no-redef]


# Extracted helpers stay importable from this module, including private names
# used by tests and monkeypatches.
ACCOUNT_FACTS_SYNC_PATH = _helpers.ACCOUNT_FACTS_SYNC_PATH
HTTP_TIMEOUT_SECONDS = _helpers.HTTP_TIMEOUT_SECONDS
GCS_TIMEOUT_SECONDS = _helpers.GCS_TIMEOUT_SECONDS
MAX_OBJECTS_PER_DAY = _helpers.MAX_OBJECTS_PER_DAY
MAX_OBJECT_BYTES = _helpers.MAX_OBJECT_BYTES
MAX_QRS_BODY_BYTES = _helpers.MAX_QRS_BODY_BYTES
MAX_QRS_RESPONSE_BYTES = _helpers.MAX_QRS_RESPONSE_BYTES
_HTTPS_HOST = _helpers._HTTPS_HOST
_FILENAME = _helpers._FILENAME
_SNAPSHOT_DIAGNOSTIC_PHASES = _helpers._SNAPSHOT_DIAGNOSTIC_PHASES
_SNAPSHOT_DIAGNOSTIC_COUNTERS = _helpers._SNAPSHOT_DIAGNOSTIC_COUNTERS
_SNAPSHOT_REJECTION_COUNTERS = _helpers._SNAPSHOT_REJECTION_COUNTERS
_MAX_AGE_MINUTES_ENV = _helpers._MAX_AGE_MINUTES_ENV
_MIN_SNAPSHOT_MAX_AGE_MINUTES = _helpers._MIN_SNAPSHOT_MAX_AGE_MINUTES
_MAX_SNAPSHOT_MAX_AGE_MINUTES = _helpers._MAX_SNAPSHOT_MAX_AGE_MINUTES

_snapshot_diagnostic = _helpers._snapshot_diagnostic
_Config = _helpers._Config
_default_http_get = _helpers._default_http_get
_storage_client = _helpers._storage_client
_list_candidates = _helpers._list_candidates
_list_archive_inspection_candidates = _helpers._list_archive_inspection_candidates
_read_candidate = _helpers._read_candidate
_validate_history_object = _helpers._validate_history_object
_filename_for = _helpers._filename_for
_observation_window = _helpers._observation_window
_is_fresh = _helpers._is_fresh
_aware = _helpers._aware
_money_rows = _helpers._money_rows
_account_facts_sync_config = _helpers._account_facts_sync_config
_account_facts_sync_url = _helpers._account_facts_sync_url
_publish_account_facts = _helpers._publish_account_facts
_bounded_response_json = _helpers._bounded_response_json
_default_http_post = _helpers._default_http_post
_OwnedResponse = _helpers._OwnedResponse
_open_store = _helpers._open_store
_utc_now = _helpers._utc_now
_close = _helpers._close


_EXPECTED_TARGETS = {"paper": ("PAPER", "paper"), "hk": ("HK", "live"), "sg": ("SG", "live")}
_RUNTIME_BUCKET = os.environ.get("QSL_RUNTIME_BUCKET", "")
_EXPECTED_GCS_PREFIX = f"gs://{_RUNTIME_BUCKET}/longbridge/account_snapshots"
SCHEDULER_SERVICE_ACCOUNT = os.environ.get("GCP_SCHEDULER_SERVICE_ACCOUNT", "")
WAIT_SECONDS = 180.0
POLL_SECONDS = 5.0
ARCHIVE_INSPECTION_MAX_DURATION = timedelta(minutes=5)
_RUN_APP_HOST = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.run\.app$")
# Restricted resume→run→pause is allowed only for these live targets when
# RUNTIME_TARGET_ENABLED is exactly false. Cron matches platform hk_daily / us_daily.
# HK GitHub Environment currently declares LONGBRIDGE_MARKET_TIMEZONE=America/New_York
# (same US session as SG probe). Match the live Scheduler job, not the ideal HK calendar.
# Restricted resume→run→pause is allowed only for these live targets when
# RUNTIME_TARGET_ENABLED is exactly false. Values must match the live Scheduler job.
# HK probe is daily (`* * *`) with America/New_York (Environment LONGBRIDGE_MARKET_TIMEZONE).
_PAUSED_PROBE_CONTRACTS = {
    "sg": {
        "schedule": "35 9,15 * * 1-5",
        "timezone": "America/New_York",
        "weekdays_only": True,
    },
    "hk": {
        "schedule": "35 9,15 * * *",
        "timezone": "America/New_York",
        "weekdays_only": False,
    },
}
_PAUSED_PROBE_HOURS = (9, 15)
_PAUSED_PROBE_MINUTE = 35
_PAUSED_PROBE_SCHEDULE_GUARD = timedelta(minutes=10)
_SG_PROBE_REQUIRED_PERMISSIONS = (
    "cloudscheduler.jobs.get",
    "cloudscheduler.jobs.run",
    "cloudscheduler.jobs.enable",
    "cloudscheduler.jobs.pause",
)
_SCHEDULER_OUTPUT_FIELDS = frozenset({
    "state", "status", "lastAttemptTime", "scheduleTime", "userUpdateTime", "updateTime", "etag",
})


@dataclass(frozen=True)
class _IndependentConfig:
    project_id: str
    region: str
    service: str
    service_url: str
    source_binding_id: str
    target_id: str
    account_scope: str
    project_number: str = ""


def _independent_config(env: Mapping[str, str], *, require_id_token: bool = True) -> _IndependentConfig:
    """Read one configured target without depending on its trading activation."""
    target_id = str(env.get("ACCOUNT_HISTORY_TARGET_ID") or "")
    scope = str(env.get("ACCOUNT_HISTORY_EXPECTED_SCOPE") or "")
    project = str(env.get("GOOGLE_CLOUD_PROJECT") or "")
    project_number = str(env.get("GOOGLE_CLOUD_PROJECT_NUMBER") or "")
    service = str(env.get("SNAPSHOT_SERVICE") or "")
    region = str(env.get("SNAPSHOT_REGION") or "")
    repository = str(env.get("GITHUB_REPOSITORY") or "")
    allowed_ref = str(env.get("ACCOUNT_HISTORY_ALLOWED_REF") or "refs/heads/main")
    if (
        env.get("ACCOUNT_HISTORY_OBSERVATION_MODE") != "independent_get"
        or env.get("ACCOUNT_HISTORY_RECORDING_ENABLED") != "true"
        or not _TARGET_ID.fullmatch(target_id)
        or scope not in {"PAPER", "HK", "SG"}
        or not _PROJECT_ID.fullmatch(project)
        or (project_number and not re.fullmatch(r"[1-9]\d{5,19}", project_number))
        or not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", service)
        or not re.fullmatch(r"[a-z]+-[a-z]+\d+", region)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
        or not allowed_ref.startswith("refs/heads/") or any(c.isspace() for c in allowed_ref)
        or env.get("GITHUB_EVENT_NAME") not in {"workflow_dispatch", "schedule"}
        or env.get("ACCOUNT_HISTORY_REQUESTED_TARGET") not in {target_id, "all"}
        or env.get("GITHUB_REF") != allowed_ref
        or env.get("GITHUB_WORKFLOW_REF") != (
            f"{repository}/.github/workflows/execution-report-heartbeat.yml@{allowed_ref}"
        )
    ):
        raise _Rejected("independent_config_invalid")
    binding = str(env.get("ACCOUNT_HISTORY_EXPECTED_SOURCE_BINDING_ID") or "")
    token = str(env.get("ACCOUNT_HISTORY_INDEPENDENT_ID_TOKEN") or "")
    if not _BINDING_ID.fullmatch(binding) or (
        require_id_token and (not token or len(token) > 16384 or any(c.isspace() for c in token))
    ):
        raise _Rejected("independent_config_invalid")
    raw_url = env.get("ACCOUNT_HISTORY_SERVICE_URL")
    service_url = _service_url(str(raw_url or ""), service=service, region=region)
    # Unlike the legacy Scheduler route, this exact string is also the token audience.
    if raw_url != service_url:
        raise _Rejected("independent_config_invalid")
    return _IndependentConfig(
        project, region, service, service_url, binding, target_id, scope, project_number,
    )


def _validate_independent_service(value: object, config: _IndependentConfig) -> None:
    """Validate in-memory gcloud service readback before sending its audience token."""
    try:
        if not isinstance(value, Mapping):
            raise TypeError
        metadata, status = value["metadata"], value["status"]
        annotations = metadata["annotations"]
        revision = value["serving_revision"]
        containers = revision["spec"]["containers"]
        ready = [row for row in revision["status"]["conditions"] if row.get("type") == "Ready"]
        traffic = [row for row in status["traffic"] if (row.get("percent") or 0) > 0]
        revision_name = revision["metadata"]["name"]
        if (
            metadata["name"] != config.service
            or str(metadata["namespace"]) not in {v for v in (config.project_id, config.project_number) if v}
            or metadata["labels"]["cloud.googleapis.com/location"] != config.region
            or status["url"] != config.service_url
            or len(ready) != 1 or ready[0].get("status") != "True"
            or not isinstance(revision_name, str) or not revision_name.startswith(config.service + "-")
            or str(revision["metadata"]["namespace"]) != str(metadata["namespace"])
            or not isinstance(traffic, list) or len(traffic) != 1
            or type(traffic[0].get("percent")) is not int or traffic[0]["percent"] != 100
            or traffic[0].get("revisionName") != revision_name or traffic[0].get("tag")
            or not isinstance(containers, list) or len(containers) != 1
        ):
            raise ValueError
        snapshot_flags = [
            row for row in containers[0].get("env", [])
            if row.get("name") == "LONGBRIDGE_ACCOUNT_SNAPSHOT_ENABLED"
        ]
        if len(snapshot_flags) != 1 or snapshot_flags[0].get("value") != "true" or "valueFrom" in snapshot_flags[0]:
            raise ValueError
        ingress = annotations.get("run.googleapis.com/ingress")
        ingress_status = annotations.get("run.googleapis.com/ingress-status", ingress)
        if ingress in {"internal", "internal-and-cloud-load-balancing"} or ingress_status in {
            "internal", "internal-and-cloud-load-balancing",
        }:
            raise _Rejected("internal_observer_required")
        if ingress != "all" or ingress_status != "all":
            raise ValueError
    except (KeyError, TypeError, AttributeError, ValueError):
        raise _Rejected("independent_service_unqualified") from None


def _independent_money_rows(value: object, fields: tuple[str, ...]) -> list[dict[str, str]]:
    if not isinstance(value, list) or not 1 <= len(value) <= 32:
        raise _Rejected("snapshot_invalid")
    if any(not isinstance(row, Mapping) or set(row) != set(fields) for row in value):
        raise _Rejected("snapshot_invalid")
    rows = _money_rows(value, fields)
    # Match the existing QRS primary-money contract without rounding native facts.
    for row in rows:
        for field in fields:
            if field == "currency":
                continue
            whole, _, fraction = row[field].lstrip("-").partition(".")
            if len(whole) > 15 or len(fraction) > 8:
                raise _Rejected("snapshot_invalid")
    return rows


def _project_independent_history(
    payload: object, config: _IndependentConfig, started_at: datetime, now: datetime,
) -> dict[str, Any]:
    """Project public stock inventory only; discard prices, private fields and orders."""
    if not isinstance(payload, Mapping):
        raise _Rejected("snapshot_invalid")
    binding = payload.get("source_binding")
    if (
        payload.get("schema_version") != SNAPSHOT_SCHEMA
        or payload.get("status") != "partial"
        or payload.get("account_scope") != config.account_scope
        or payload.get("no_order") is not True
        or payload.get("live_authority_granted") is not False
        or payload.get("snapshot_atomic") is not False
        or payload.get("cash_complete") is not True
        or payload.get("positions_complete") is not True
        or not isinstance(binding, Mapping)
        or set(binding) != {"kind", "status", "id"}
        or not isinstance(binding.get("kind"), str)
        or binding.get("kind") not in VALID_SOURCE_KINDS
        or binding.get("status") != "bound"
        or binding.get("id") != config.source_binding_id
    ):
        raise _Rejected("snapshot_invalid")
    try:
        started = _aware(payload.get("observed_started_at"))
        finished = _aware(payload.get("observed_finished_at"))
        # Preserve the recorder's existing strict no-future and 15-minute policy.
        if not started_at <= started <= finished <= now or not _is_fresh(payload, now):
            raise _Rejected("snapshot_invalid")
        balances = _independent_money_rows(payload.get("broker_reported_balances"), _BALANCE_FIELDS)
        cash = _independent_money_rows(payload.get("cash"), _CASH_FIELDS)
        positions = _independent_position_rows(payload.get("positions"))
        record = {
            "schema_version": HISTORY_SCHEMA, "snapshot_schema_version": SNAPSHOT_SCHEMA,
            "account_scope": config.account_scope, "target_id": config.target_id,
            "source_binding": {
                "kind": binding["kind"], "status": "bound", "id": config.source_binding_id,
            },
            "observed_started_at": payload["observed_started_at"],
            "observed_finished_at": payload["observed_finished_at"],
            "snapshot_atomic": False, "observation_date": started.date().isoformat(),
            "broker_reported_balances": balances, "cash": cash,
            "broker_reported_positions": positions,
            "broker_reported_positions_scope": "stocks_only",
            "broker_reported_positions_complete": True,
        }
        if "financing" in payload:
            record["financing"] = _producer_financing_rows(
                payload["financing"], {row["currency"] for row in balances},
            )
        return record
    except _Rejected:
        raise _Rejected("snapshot_invalid") from None


def observe_independent_account_snapshot(
    env: Mapping[str, str], *, service_metadata: object, http_get: Callable[..., Any],
    http_post: Callable[..., Any], now_reader: Callable[[], datetime],
) -> DailyAccountRecordResult:
    """One qualified GET and optional QRS POST; never Scheduler, GCS or strategy."""
    if str(env.get("ACCOUNT_HISTORY_RECORDING_ENABLED") or "").strip() != "true":
        return DailyAccountRecordResult("disabled")
    try:
        config = _independent_config(env)
        sync_config = _account_facts_sync_config(env)
        _validate_independent_service(service_metadata, config)
        started_at = _utc_now(now_reader)
    except _Rejected as rejected:
        return DailyAccountRecordResult("error", rejected.category)
    except Exception:  # noqa: BLE001 - fail closed without private provider details
        return DailyAccountRecordResult("error", "independent_config_invalid")
    response = None
    try:
        response = http_get(
            config.service_url + "/account-snapshot",
            headers={"Authorization": f"Bearer {env['ACCOUNT_HISTORY_INDEPENDENT_ID_TOKEN']}", "Accept": "application/json"},
            timeout=HTTP_TIMEOUT_SECONDS, allow_redirects=False, stream=True,
        )
        if getattr(response, "status_code", None) != 200 or getattr(response, "is_redirect", False):
            raise _Rejected("snapshot_http_rejected")
        payload = _bounded_response_json(response)
        record = _project_independent_history(payload, config, started_at, _utc_now(now_reader))
    except _Rejected as rejected:
        return DailyAccountRecordResult("error", rejected.category)
    except Exception:  # noqa: BLE001 - an uncertain read is never retried or disclosed
        return DailyAccountRecordResult("error", "snapshot_request_unknown")
    finally:
        _close(response)
    if sync_config is None:
        return DailyAccountRecordResult("observed")
    if not _is_fresh(record, _utc_now(now_reader)):
        return DailyAccountRecordResult("observed", publish_status="rejected", publish_category="observation_stale")
    body = json.dumps(record, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("utf-8")
    publish_status, publish_category = _publish_account_facts(sync_config, body, record, http_post=http_post)
    return DailyAccountRecordResult("observed", publish_status=publish_status, publish_category=publish_category)


def _read_independent_service_metadata(config: _IndependentConfig) -> object:
    # gcloud stdout is piped directly here; never save or print its private env.
    body = sys.stdin.buffer.read(256 * 1024 + 1)
    if len(body) > 256 * 1024:
        raise _Rejected("independent_service_unqualified")
    try:
        service = json.loads(body)
        # The active revision can be older than a failed or zero-traffic deploy.
        # Read its actual flags instead of treating the newest template as live.
        if service["metadata"]["name"] != config.service:
            raise ValueError
        traffic = [row for row in service["status"]["traffic"] if (row.get("percent") or 0) > 0]
        if len(traffic) != 1 or type(traffic[0].get("percent")) is not int or traffic[0]["percent"] != 100:
            raise ValueError
        revision_name = traffic[0]["revisionName"]
        if not isinstance(revision_name, str) or not re.fullmatch(re.escape(config.service) + r"-[a-z0-9-]+", revision_name):
            raise ValueError
        result = subprocess.run(
            ["gcloud", "run", "revisions", "describe", revision_name, "--project", config.project_id,
             "--region", config.region, "--format=json", "--quiet"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=HTTP_TIMEOUT_SECONDS, check=False,
        )
        if result.returncode or len(result.stdout) > 256 * 1024:
            raise ValueError
        service["serving_revision"] = json.loads(result.stdout)
        return service
    except (KeyError, TypeError, AttributeError, ValueError, subprocess.SubprocessError):
        raise _Rejected("independent_service_unqualified") from None


def record_daily_account_snapshot(
    env: Mapping[str, str],
    *,
    open_store: Callable[[str], Any],
    session_factory: Callable[[], Any],
    http_post: Callable[..., Any],
    now_reader: Callable[[], datetime],
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    diagnostics: dict[str, Any] | None = None,
) -> DailyAccountRecordResult:
    """Validate, observe or trigger once, select a fresh same-source object, and POST at most once."""

    if str(env.get("ACCOUNT_HISTORY_RECORDING_ENABLED") or "").strip() != "true":
        return DailyAccountRecordResult("disabled", publish_status="disabled")
    mode = env.get("ACCOUNT_HISTORY_OBSERVATION_MODE") or "scheduler_archive"
    if mode not in {"scheduler_archive", "archived_only"}:
        return DailyAccountRecordResult(
            "error",
            "independent_entrypoint_required" if mode == "independent_get" else "observation_mode_invalid",
            publish_status="skipped",
        )
    if diagnostics is not None:
        diagnostics.clear()
        diagnostics.update(dict.fromkeys(_SNAPSHOT_DIAGNOSTIC_COUNTERS, 0), phase="config")
    if mode == "archived_only":
        return _record_archived_only(
            env,
            open_store=open_store,
            http_post=http_post,
            now_reader=now_reader,
            monotonic=monotonic,
            diagnostics=diagnostics,
        )
    try:
        config = _config(env)
        sync_config = _account_facts_sync_config(env)
    except _Rejected as rejected:
        return DailyAccountRecordResult("error", rejected.category, "rejected", rejected.category)

    session = None
    _snapshot_diagnostic(diagnostics, phase="scheduler_read")
    try:
        session = session_factory()
        job = _scheduler_get(session, config)
    except _Rejected as rejected:
        _close(session)
        return DailyAccountRecordResult("error", rejected.category, publish_status="skipped")
    except Exception:
        _close(session)
        return DailyAccountRecordResult("error", "scheduler_read_failed", publish_status="skipped")

    paused_resumable = (
        config.target_id in _PAUSED_PROBE_CONTRACTS and job.get("state") == "PAUSED"
    )
    _snapshot_diagnostic(diagnostics, phase="scheduler_validate")
    try:
        if paused_resumable:
            if env.get("RUNTIME_TARGET_ENABLED") != "false":
                raise _Rejected("runtime_target_not_disabled")
            _validate_scheduler_job(job, config, allow_paused=True)
            _validate_paused_probe_schedule(job, config.target_id, now_reader)
            selected = _run_paused_probe(
                session,
                config,
                job,
                now_reader,
                monotonic=monotonic,
                diagnostics=diagnostics,
                observe=lambda started_at, deadline: _observe_archived_snapshot(
                    open_store,
                    config,
                    started_at=started_at,
                    deadline=deadline,
                    now_reader=now_reader,
                    monotonic=monotonic,
                    sleep=sleep,
                    diagnostics=diagnostics,
                ),
            )
        else:
            _validate_scheduler_job(job, config)
            started_at = _utc_now(now_reader)
            _snapshot_diagnostic(diagnostics, phase="scheduler_run")
            _scheduler_run(session, config)
    except _Rejected as rejected:
        return DailyAccountRecordResult("error", rejected.category, publish_status="skipped")
    except Exception:
        category = "scheduler_run_unknown" if not paused_resumable else "scheduler_transition_failed"
        return DailyAccountRecordResult("error", category, publish_status="skipped")
    finally:
        _close(session)

    if not paused_resumable:
        try:
            selected = _observe_archived_snapshot(
                open_store,
                config,
                started_at=started_at,
                deadline=None,
                now_reader=now_reader,
                monotonic=monotonic,
                sleep=sleep,
                diagnostics=diagnostics,
            )
        except _Rejected as rejected:
            return DailyAccountRecordResult("error", rejected.category)
        except Exception:
            return DailyAccountRecordResult("error", "gcs_read_failed")

    if selected is None:
        return DailyAccountRecordResult("error", "observation_timeout")
    body, record = selected
    if sync_config is None:
        return DailyAccountRecordResult("recorded", publish_status="disabled")
    _snapshot_diagnostic(diagnostics, phase="publish_check")
    if not _is_fresh(record, _utc_now(now_reader)):
        return DailyAccountRecordResult("recorded", publish_status="rejected", publish_category="observation_stale")
    _snapshot_diagnostic(diagnostics, phase="publish")
    publish_status, publish_category = _publish_account_facts(
        sync_config, body, record, http_post=http_post
    )
    return DailyAccountRecordResult("recorded", "", publish_status, publish_category)


def _record_archived_only(
    env: Mapping[str, str],
    *,
    open_store: Callable[[str], Any],
    http_post: Callable[..., Any],
    now_reader: Callable[[], datetime],
    monotonic: Callable[[], float],
    diagnostics: dict[str, Any] | None,
) -> DailyAccountRecordResult:
    """Read an existing archive snapshot; never create a Scheduler session or trigger a probe."""
    if env.get("RUNTIME_TARGET_ENABLED") != "false":
        return DailyAccountRecordResult("error", "runtime_target_not_disabled", publish_status="skipped")
    try:
        config = _config(env)
        sync_config = _account_facts_sync_config(env)
    except _Rejected as rejected:
        return DailyAccountRecordResult("error", rejected.category, "rejected", rejected.category)

    try:
        selected = _observe_archived_snapshot_once(
            open_store,
            config,
            now_reader=now_reader,
            monotonic=monotonic,
            diagnostics=diagnostics,
        )
    except _Rejected as rejected:
        return DailyAccountRecordResult(
            "error",
            rejected.category,
            publish_status="skipped",
            publish_category="observation_stale" if rejected.category == "observation_stale" else "",
        )

    body, record = selected
    _snapshot_diagnostic(diagnostics, phase="publish_check")
    try:
        fresh = _is_fresh(record, _utc_now(now_reader))
    except _Rejected as rejected:
        return DailyAccountRecordResult("error", rejected.category, publish_status="skipped")
    except Exception:
        return DailyAccountRecordResult("error", "observation_invalid", publish_status="skipped")
    if not fresh:
        return DailyAccountRecordResult(
            "error",
            "observation_stale",
            publish_status="rejected" if sync_config is not None else "skipped",
            publish_category="observation_stale",
        )
    if sync_config is None:
        return DailyAccountRecordResult("recorded", publish_status="disabled")
    _snapshot_diagnostic(diagnostics, phase="publish")
    try:
        publish_status, publish_category = _publish_account_facts(
            sync_config, body, record, http_post=http_post
        )
    except Exception:
        return DailyAccountRecordResult("recorded", "", "unknown", "qrs_request_unknown")
    return DailyAccountRecordResult("recorded", "", publish_status, publish_category)


ARCHIVED_LOOKBACK_DAYS = 5  # Today plus 4 prior calendar days covers 4-day holiday weekends.


def _observe_archived_snapshot_once(
    open_store: Callable[[str], Any],
    config: _Config,
    *,
    now_reader: Callable[[], datetime],
    monotonic: Callable[[], float],
    diagnostics: dict[str, Any] | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Read one bounded pass over the freshest existing same-source archive objects."""
    _snapshot_diagnostic(diagnostics, phase="before_store_open")
    try:
        now = _utc_now(now_reader)
        store = open_store(config.project_id)
        _snapshot_diagnostic(diagnostics, phase="store_open")
        client = _storage_client(store)
        deadline = monotonic() + WAIT_SECONDS
        window = _observation_window()
        dates = {
            (now - timedelta(days=offset)).date() for offset in range(ARCHIVED_LOOKBACK_DAYS)
        } | {(now - window).date()}
        candidates = _list_candidates(
            client,
            config,
            dates,
            deadline=deadline,
            monotonic=monotonic,
            diagnostics=diagnostics,
        )
        # Iterate newest-first by canonical UTC path ({YYYY-MM-DD}/{HHMMSSffffffZ}.json):
        # a read failure on a newer candidate fails closed (valid is still empty), while
        # once the freshest fresh valid candidate is verified we stop instead of letting
        # a transient error on an older archive discard it.
        ordered_candidates = sorted(
            candidates,
            key=lambda item: str(getattr(item, "name", "") or (item.get("name", "") if isinstance(item, Mapping) else "")),
            reverse=True,
        )
        valid: list[tuple[datetime, bytes, dict[str, Any]]] = []
        stale = False
        rejection = ""
        for candidate in ordered_candidates:
            candidate_phase = "read"
            _snapshot_diagnostic(diagnostics, phase="read", counter="reads")
            try:
                payload, raw = _read_candidate(
                    client, config, candidate, deadline=deadline, monotonic=monotonic
                )
                candidate_phase = "validate"
                _snapshot_diagnostic(diagnostics, phase="validate")
                record = _validate_history_object(
                    payload,
                    config,
                    candidate,
                    datetime.min.replace(tzinfo=timezone.utc),
                    now,
                    require_fresh=False,
                )
            except _Rejected as rejected:
                _snapshot_diagnostic(
                    diagnostics,
                    counter="validation_rejected" if candidate_phase == "validate" else "read_rejected",
                )
                _snapshot_diagnostic(
                    diagnostics,
                    counter=_SNAPSHOT_REJECTION_COUNTERS.get(rejected.category, "other_rejected"),
                )
                if candidate_phase == "read":
                    raise
                rejection = rejected.category
                continue
            _snapshot_diagnostic(diagnostics, counter="validated")
            if _is_fresh(record, now):
                valid.append((datetime.fromisoformat(record["observed_finished_at"]), raw, record))
                break
            else:
                stale = True
        if valid:
            _finished, raw, record = max(valid, key=lambda entry: entry[0])
            _snapshot_diagnostic(diagnostics, phase="selected")
            return raw, record
        _snapshot_diagnostic(diagnostics, phase="after_observation")
        if stale:
            raise _Rejected("observation_stale")
        if rejection:
            raise _Rejected(rejection)
        raise _Rejected("observation_missing")
    except _Rejected:
        raise
    except Exception:
        raise _Rejected("gcs_read_failed") from None


_SCHEDULER_JOB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,126}[a-z0-9]$")


def _validate_scheduler_job_override(override: str, service: str) -> str:
    """Validate optional per-target scheduler job override (must keep service prefix)."""
    if not override.startswith(f"{service}-") or _SCHEDULER_JOB_ID_RE.fullmatch(override) is None:
        raise _Rejected("config_invalid")
    return override


def _config(env: Mapping[str, str]) -> _Config:
    prefix, bucket, prefix_path = _gcs_prefix(str(env.get("ACCOUNT_HISTORY_GCS_PREFIX") or ""))
    project_id = str(env.get("GOOGLE_CLOUD_PROJECT") or "").strip()
    target_id = str(env.get("ACCOUNT_HISTORY_TARGET_ID") or "").strip()
    expected_scope = str(env.get("ACCOUNT_HISTORY_EXPECTED_SCOPE") or "").strip()
    source_binding_id = str(env.get("ACCOUNT_HISTORY_EXPECTED_SOURCE_BINDING_ID") or "").strip()
    target_contract = _EXPECTED_TARGETS.get(target_id)
    if (
        _PROJECT_ID.fullmatch(project_id) is None
        or project_id != os.environ.get("GCP_PROJECT_ID", "")
        or target_contract is None
        or _TARGET_ID.fullmatch(target_id) is None
        or expected_scope != target_contract[0]
        or prefix != _EXPECTED_GCS_PREFIX
        or _BINDING_ID.fullmatch(source_binding_id) is None
    ):
        raise _Rejected("config_invalid")
    try:
        from longbridge_platform.application.runtime_target_manifest import load_runtime_target_manifest

        matches = [target for target in load_runtime_target_manifest().targets if target.id == target_id]
    except Exception:
        raise _Rejected("config_invalid") from None
    if (
        len(matches) != 1
        or matches[0].mode != target_contract[1]
        or matches[0].account_scope != expected_scope
    ):
        raise _Rejected("config_invalid")
    service = matches[0].service
    region = matches[0].region
    service_url = _service_url(
        str(env.get("ACCOUNT_HISTORY_SERVICE_URL") or ""), service=service, region=region
    )
    scheduler_job_override = str(env.get("ACCOUNT_HISTORY_SCHEDULER_JOB") or "").strip()
    scheduler_job = (
        _validate_scheduler_job_override(scheduler_job_override, service)
        if scheduler_job_override
        else f"{service}-probe-scheduler"
    )
    scheduler_resource = f"projects/{project_id}/locations/{region}/jobs/{scheduler_job}"
    return _Config(
        project_id=project_id,
        region=region,
        service=service,
        service_url=service_url,
        prefix=prefix,
        bucket=bucket,
        prefix_path=prefix_path,
        target_id=target_id,
        expected_scope=expected_scope,
        source_binding_id=source_binding_id,
        scheduler_job=scheduler_job,
        scheduler_resource=scheduler_resource,
    )


def _service_url(value: str, *, service: str, region: str) -> str:
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
    except ValueError:
        raise _Rejected("config_invalid") from None
    host = parsed.hostname or ""
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or port is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
        or _RUN_APP_HOST.fullmatch(host) is None
    ):
        raise _Rejected("config_invalid")
    return f"https://{host}"


def _gcs_prefix(value: str) -> tuple[str, str, str]:
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
    except ValueError:
        raise _Rejected("config_invalid") from None
    segments = [segment for segment in parsed.path.split("/") if segment]
    if (
        parsed.scheme != "gs"
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or port is not None
        or _BUCKET.fullmatch(parsed.netloc or "") is None
        or not segments
        or segments[-1] != "account_snapshots"
        or any(segment in {".", ".."} for segment in segments)
        or any(denied in segment.lower() for segment in segments for denied in _FORBIDDEN_PREFIX_PARTS)
    ):
        raise _Rejected("config_invalid")
    path = "/".join(segments)
    return f"gs://{parsed.netloc}/{path}", parsed.netloc, path


def _authorized_session():
    import google.auth
    from google.auth.transport.requests import AuthorizedSession
    from requests.adapters import HTTPAdapter

    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    session = AuthorizedSession(credentials, max_refresh_attempts=0)
    adapter = HTTPAdapter(max_retries=0)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _scheduler_get(session: Any, config: _Config) -> Mapping[str, Any]:
    response = session.get(
        f"https://cloudscheduler.googleapis.com/v1/{config.scheduler_resource}",
        timeout=HTTP_TIMEOUT_SECONDS,
        allow_redirects=False,
    )
    try:
        if getattr(response, "status_code", None) != 200 or getattr(response, "is_redirect", False):
            raise _Rejected("scheduler_read_failed")
        payload = response.json()
        if not isinstance(payload, Mapping):
            raise _Rejected("scheduler_read_invalid")
        return payload
    except _Rejected:
        raise
    except Exception:
        raise _Rejected("scheduler_read_invalid") from None
    finally:
        _close(response)


def inspect_sg_probe_permissions(
    env: Mapping[str, str],
    *,
    session_factory: Callable[[], Any],
) -> dict[str, bool | str]:
    """Read fixed project-level IAM permissions for the SG probe path only."""
    target_id = str(env.get("ACCOUNT_HISTORY_TARGET_ID") or "").strip()
    project_id = str(env.get("GOOGLE_CLOUD_PROJECT") or "").strip()
    if target_id != "sg" or project_id != os.environ.get("GCP_PROJECT_ID", ""):
        raise _Rejected("permission_inspection_target_invalid")
    session = None
    response = None
    try:
        session = session_factory()
        response = session.post(
            f"https://cloudresourcemanager.googleapis.com/v1/projects/{project_id}:testIamPermissions",
            json={"permissions": list(_SG_PROBE_REQUIRED_PERMISSIONS)},
            timeout=HTTP_TIMEOUT_SECONDS,
            allow_redirects=False,
        )
        status = getattr(response, "status_code", None)
        if status != 200 or getattr(response, "is_redirect", False):
            raise _Rejected("permission_inspection_unknown")
        try:
            payload = response.json()
        except Exception:
            raise _Rejected("permission_inspection_response_invalid") from None
        if not isinstance(payload, Mapping):
            raise _Rejected("permission_inspection_response_invalid")
        granted_value = payload.get("permissions", [])
        if (
            not isinstance(granted_value, list)
            or any(not isinstance(item, str) for item in granted_value)
            or len(set(granted_value)) != len(granted_value)
            or not set(granted_value).issubset(_SG_PROBE_REQUIRED_PERMISSIONS)
        ):
            raise _Rejected("permission_inspection_response_invalid")
        granted = set(granted_value)
        return {
            "context": "project",
            **{permission: permission in granted for permission in _SG_PROBE_REQUIRED_PERMISSIONS},
        }
    except _Rejected:
        raise
    except Exception:
        raise _Rejected("permission_inspection_unknown") from None
    finally:
        _close(response)
        _close(session)


def _validate_scheduler_job(
    job: Mapping[str, Any], config: _Config, *, allow_paused: bool = False
) -> None:
    target = job.get("httpTarget")
    target = target if isinstance(target, Mapping) else {}
    auth = target.get("oidcToken")
    auth = auth if isinstance(auth, Mapping) else {}
    retry = job.get("retryConfig")
    retry = retry if isinstance(retry, Mapping) else {}
    body = target.get("body")
    if isinstance(body, str):
        body_empty = not body
    elif isinstance(body, (bytes, bytearray)):
        body_empty = not body
    else:
        body_empty = body is None
    allowed_states = {"ENABLED", "PAUSED"} if allow_paused else {"ENABLED"}
    if (
        job.get("name") != config.scheduler_resource
        or job.get("state") not in allowed_states
        or target.get("httpMethod") != "POST"
        or target.get("uri") != f"{config.service_url}/probe"
        or not body_empty
        or auth.get("serviceAccountEmail") != SCHEDULER_SERVICE_ACCOUNT
        or auth.get("audience") != config.service_url
        or retry.get("retryCount", 0) != 0
        or isinstance(retry.get("retryCount", 0), bool)
        or not _zero_duration(retry.get("maxRetryDuration"))
    ):
        raise _Rejected("scheduler_job_mismatch")


def _validate_paused_probe_schedule(
    job: Mapping[str, Any], target_id: str, now_reader: Callable[[], datetime]
) -> None:
    contract = _PAUSED_PROBE_CONTRACTS.get(target_id)
    if contract is None:
        raise _Rejected("scheduler_schedule_mismatch")
    expected_schedule = contract["schedule"]
    expected_timezone = contract["timezone"]
    weekdays_only = bool(contract["weekdays_only"])
    if job.get("schedule") != expected_schedule or job.get("timeZone") != expected_timezone:
        # Schedule/timezone are non-secret control fields; print once so ops can
        # align the paused-probe contract without a separate describe workflow.
        print(
            "scheduler_schedule_mismatch"
            f" target={target_id}"
            f" observed_schedule={job.get('schedule')!r}"
            f" observed_timezone={job.get('timeZone')!r}"
            f" expected_schedule={expected_schedule!r}"
            f" expected_timezone={expected_timezone!r}",
            flush=True,
        )
        raise _Rejected("scheduler_schedule_mismatch")
    try:
        zone = ZoneInfo(expected_timezone)
    except ZoneInfoNotFoundError:
        raise _Rejected("scheduler_schedule_mismatch") from None
    now = _utc_now(now_reader)
    local_day = now.astimezone(zone).date()
    occurrences = []
    for offset in range(-7, 8):
        day = local_day + timedelta(days=offset)
        if weekdays_only and day.weekday() >= 5:
            continue
        for hour in _PAUSED_PROBE_HOURS:
            occurrence = datetime.combine(
                day, datetime_time(hour, _PAUSED_PROBE_MINUTE), tzinfo=zone
            )
            occurrences.append(occurrence.astimezone(timezone.utc))
    if (
        not occurrences
        or min(abs(now - item) for item in occurrences) < _PAUSED_PROBE_SCHEDULE_GUARD
    ):
        raise _Rejected("scheduler_natural_window")


def _scheduler_action(session: Any, config: _Config, action: str) -> None:
    if action not in {"pause", "resume"}:
        raise ValueError("unsupported scheduler action")
    category_prefix = f"scheduler_{action}"
    try:
        response = session.post(
            f"https://cloudscheduler.googleapis.com/v1/{config.scheduler_resource}:{action}",
            timeout=HTTP_TIMEOUT_SECONDS,
            allow_redirects=False,
        )
    except Exception:
        raise _Rejected(f"{category_prefix}_unknown") from None
    try:
        status = getattr(response, "status_code", None)
        if getattr(response, "is_redirect", False) or not isinstance(status, int):
            raise _Rejected(f"{category_prefix}_unknown")
        if 200 <= status < 300:
            return
        if status >= 500:
            raise _Rejected(f"{category_prefix}_unknown")
        raise _Rejected(f"{category_prefix}_rejected")
    finally:
        _close(response)


def _scheduler_control_view(job: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: deepcopy(value)
        for key, value in job.items()
        if key not in _SCHEDULER_OUTPUT_FIELDS
    }


def _read_scheduler_job(session: Any, config: _Config) -> Mapping[str, Any]:
    job = _scheduler_get(session, config)
    if job.get("name") != config.scheduler_resource:
        raise _Rejected("scheduler_readback_mismatch")
    return job


def _pause_and_verify(
    session: Any,
    config: _Config,
    original: Mapping[str, Any],
) -> None:
    pause_error = ""
    try:
        _scheduler_action(session, config, "pause")
    except _Rejected as rejected:
        pause_error = rejected.category
    except Exception:
        pause_error = "scheduler_pause_unknown"

    try:
        restored = _read_scheduler_job(session, config)
    except _Rejected:
        raise _Rejected(pause_error or "scheduler_restore_readback_unknown") from None
    except Exception:
        raise _Rejected(pause_error or "scheduler_restore_readback_unknown") from None
    if (
        restored.get("state") != "PAUSED"
        or _scheduler_control_view(restored) != _scheduler_control_view(original)
    ):
        raise _Rejected(pause_error or "scheduler_restore_mismatch")
    if pause_error:
        raise _Rejected(pause_error)


def _run_paused_probe(
    session: Any,
    config: _Config,
    original_job: Mapping[str, Any],
    now_reader: Callable[[], datetime],
    *,
    monotonic: Callable[[], float],
    observe: Callable[[datetime, float], tuple[bytes, dict[str, Any]] | None],
    diagnostics: dict[str, Any] | None = None,
) -> tuple[bytes, dict[str, Any]] | None:
    original = deepcopy(dict(original_job))
    original_last_attempt = original.get("lastAttemptTime")
    deadline = monotonic() + WAIT_SECONDS
    _snapshot_diagnostic(diagnostics, phase="resume")
    try:
        _scheduler_action(session, config, "resume")
    except _Rejected as rejected:
        if rejected.category != "scheduler_resume_unknown":
            raise
        try:
            observed = _read_scheduler_job(session, config)
        except Exception:
            raise _Rejected("scheduler_resume_state_unknown") from None
        if observed.get("state") == "ENABLED":
            _pause_and_verify(session, config, original)
        elif observed.get("state") != "PAUSED":
            raise _Rejected("scheduler_resume_state_unknown")
        raise rejected

    _snapshot_diagnostic(diagnostics, phase="resume_readback")
    try:
        resumed = _read_scheduler_job(session, config)
    except Exception:
        _pause_and_verify(session, config, original)
        raise _Rejected("scheduler_resume_readback_unknown") from None
    last_attempt_changed = resumed.get("lastAttemptTime") != original_last_attempt
    resumed_is_valid = (
        resumed.get("state") == "ENABLED"
        and _scheduler_control_view(resumed) == _scheduler_control_view(original)
        and not last_attempt_changed
    )
    if not resumed_is_valid:
        if resumed.get("state") == "ENABLED":
            _pause_and_verify(session, config, original)
        if last_attempt_changed:
            raise _Rejected("scheduler_unexpected_attempt")
        raise _Rejected("scheduler_resume_readback_mismatch")

    try:
        _snapshot_diagnostic(diagnostics, phase="before_run")
        if monotonic() >= deadline:
            raise _Rejected("observation_timeout")
        started_at = _utc_now(now_reader)
        try:
            _snapshot_diagnostic(diagnostics, phase="scheduler_run")
            _scheduler_run(session, config)
        except _Rejected:
            raise
        except Exception:
            raise _Rejected("scheduler_run_unknown") from None
        _snapshot_diagnostic(diagnostics, phase="after_run")
        if monotonic() >= deadline:
            raise _Rejected("observation_timeout")
        return observe(started_at, deadline)
    finally:
        _pause_and_verify(session, config, original)


def _zero_duration(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value in {"0s", "0.0s"}
    if isinstance(value, Mapping):
        return value.get("seconds", 0) == 0 and value.get("nanos", 0) == 0
    return False


def _scheduler_run(session: Any, config: _Config) -> None:
    response = session.post(
        f"https://cloudscheduler.googleapis.com/v1/{config.scheduler_resource}:run",
        timeout=HTTP_TIMEOUT_SECONDS,
        allow_redirects=False,
    )
    try:
        status = getattr(response, "status_code", None)
        if getattr(response, "is_redirect", False) or not isinstance(status, int):
            raise _Rejected("scheduler_run_rejected")
        if 200 <= status < 300:
            return
        if status < 500:
            raise _Rejected("scheduler_run_rejected")
        raise _Rejected("scheduler_run_unknown")
    finally:
        _close(response)


def _observe_archived_snapshot(
    open_store: Callable[[str], Any],
    config: _Config,
    *,
    started_at: datetime,
    deadline: float | None,
    now_reader: Callable[[], datetime],
    monotonic: Callable[[], float],
    sleep: Callable[[float], None],
    diagnostics: dict[str, Any] | None = None,
) -> tuple[bytes, dict[str, Any]] | None:
    _snapshot_diagnostic(diagnostics, phase="before_store_open")
    if deadline is not None and monotonic() >= deadline:
        return None
    try:
        store = open_store(config.project_id)
        _snapshot_diagnostic(diagnostics, phase="store_open")
        if deadline is None:
            deadline = monotonic() + WAIT_SECONDS
        if monotonic() >= deadline:
            return None
        client = _storage_client(store)
        selected = _wait_for_observation(
            client,
            config,
            started_at=started_at,
            deadline=deadline,
            now_reader=now_reader,
            monotonic=monotonic,
            sleep=sleep,
            diagnostics=diagnostics,
        )
        if monotonic() >= deadline:
            _snapshot_diagnostic(diagnostics, phase="after_observation" if selected is not None else None)
            return None
        return selected
    except _Rejected:
        raise
    except Exception:
        raise _Rejected("gcs_read_failed") from None


def _wait_for_observation(
    client: Any,
    config: _Config,
    *,
    started_at: datetime,
    deadline: float,
    now_reader: Callable[[], datetime],
    monotonic: Callable[[], float],
    sleep: Callable[[float], None],
    diagnostics: dict[str, Any] | None = None,
) -> tuple[bytes, dict[str, Any]] | None:
    while True:
        _snapshot_diagnostic(diagnostics, phase="wait")
        if monotonic() >= deadline:
            return None
        now = _utc_now(now_reader)
        _snapshot_diagnostic(diagnostics, counter="polls")
        dates = {started_at.date(), now.date()}
        candidates = _list_candidates(
            client, config, dates, deadline=deadline, monotonic=monotonic, diagnostics=diagnostics
        )
        if monotonic() >= deadline:
            return None
        valid: list[tuple[datetime, bytes, dict[str, Any]]] = []
        for candidate in candidates:
            candidate_phase = "read"
            _snapshot_diagnostic(diagnostics, phase="read", counter="reads")
            try:
                payload, raw = _read_candidate(
                    client, config, candidate, deadline=deadline, monotonic=monotonic
                )
                candidate_phase = "validate"
                _snapshot_diagnostic(diagnostics, phase="validate")
                record = _validate_history_object(payload, config, candidate, started_at, now)
            except _Rejected as rejected:
                _snapshot_diagnostic(
                    diagnostics, counter="validation_rejected" if candidate_phase == "validate" else "read_rejected",
                )
                _snapshot_diagnostic(
                    diagnostics, counter=_SNAPSHOT_REJECTION_COUNTERS.get(rejected.category, "other_rejected"),
                )
                if rejected.category == "generation_changed":
                    raise
                continue
            _snapshot_diagnostic(diagnostics, counter="validated")
            if monotonic() >= deadline:
                return None
            valid.append((datetime.fromisoformat(record["observed_finished_at"]), raw, record))
        if valid:
            _finished, raw, record = max(valid, key=lambda entry: entry[0])
            if monotonic() < deadline and _is_fresh(record, _utc_now(now_reader)):
                _snapshot_diagnostic(diagnostics, phase="selected")
                return raw, record
        remaining = deadline - monotonic()
        if remaining <= 0:
            return None
        _snapshot_diagnostic(diagnostics, phase="wait")
        sleep(min(POLL_SECONDS, remaining))


def inspect_archived_account_snapshot(
    env: Mapping[str, str],
    *,
    target: str,
    triggered_at: str,
    completed_at: str,
    open_store: Callable[[str], Any],
    now_reader: Callable[[], datetime],
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Inspect one existing paper or SG object set; never writes or samples."""
    if env.get("GITHUB_EVENT_NAME") != "workflow_dispatch":
        raise _Rejected("inspection_not_manual")
    config = _config(env)
    if (
        target not in {"paper", "sg"}
        or config.target_id != target
        or config.expected_scope != _EXPECTED_TARGETS[target][0]
    ):
        raise _Rejected("inspection_target_invalid")
    try:
        requested_after = _aware(triggered_at)
        inspection_completed = _aware(completed_at)
    except _Rejected:
        raise _Rejected("inspection_time_invalid") from None
    now = _utc_now(now_reader)
    if (
        requested_after > inspection_completed
        or inspection_completed > now
        or inspection_completed - requested_after > ARCHIVE_INSPECTION_MAX_DURATION
        or now - requested_after > timedelta(hours=24)
    ):
        raise _Rejected("inspection_time_invalid")

    store = open_store(config.project_id)
    client = _storage_client(store)
    deadline = monotonic() + WAIT_SECONDS
    candidates = _list_archive_inspection_candidates(
        client,
        config,
        {requested_after.date(), now.date()},
        deadline=deadline,
        monotonic=monotonic,
    )
    from longbridge_platform.application.account_financing import financing_shape_ok

    observations = []
    required_fields = {
        "schema_version", "snapshot_schema_version", "account_scope", "target_id",
        "source_binding", "observed_started_at", "observed_finished_at", "snapshot_atomic",
        "observation_date", "broker_reported_balances", "cash",
    }
    for candidate in candidates:
        try:
            payload, _raw = _read_candidate(
                client,
                config,
                candidate,
                deadline=deadline,
                monotonic=monotonic,
            )
        except _Rejected as rejected:
            observations.append(
                {
                    "historical_window_match": False,
                    "current_stale": False,
                    "reason": rejected.category,
                    "source_binding_matches": False,
                    "scope_matches": False,
                    "target_matches": False,
                    "schema_matches": False,
                    "trigger_time_matches": False,
                    "object_path_matches": False,
                    "observed_started_at": None,
                    "observed_finished_at": None,
                    "balance_currency_rows": 0,
                    "cash_currency_rows": 0,
                }
            )
            continue

        binding = payload.get("source_binding")
        started = _try_aware(payload.get("observed_started_at"))
        finished = _try_aware(payload.get("observed_finished_at"))
        name_parts = candidate["name"][len(config.prefix_path) + 1 :].split("/")
        source_matches = (
            len(name_parts) == 4
            and name_parts[0] == config.target_id
            and name_parts[1] == config.source_binding_id
            and isinstance(binding, Mapping)
            and isinstance(binding.get("kind"), str)
            and binding.get("kind") in VALID_SOURCE_KINDS
            and binding.get("status") == "bound"
            and binding.get("id") == config.source_binding_id
        )
        target_matches = payload.get("target_id") == config.target_id and len(name_parts) == 4 and name_parts[0] == config.target_id
        scope_matches = payload.get("account_scope") == config.expected_scope
        payload_fields = set(payload)
        schema_matches = (
            required_fields <= payload_fields <= required_fields | {"financing"} | _HISTORY_POSITION_FIELDS
            and payload.get("schema_version") == HISTORY_SCHEMA
            and payload.get("snapshot_schema_version") == SNAPSHOT_SCHEMA
            and payload.get("snapshot_atomic") is False
            and ("financing" not in payload or financing_shape_ok(payload.get("financing")))
            and _history_positions_valid(payload)
        )
        trigger_time_matches = (
            started is not None and finished is not None
            and requested_after <= started <= finished <= inspection_completed
        )
        object_path_matches = False
        if started is not None and finished is not None:
            expected_name = (
                f"{config.prefix_path}/{config.target_id}/{config.source_binding_id}/"
                f"{started.date().isoformat()}/{_filename_for(finished)}"
            )
            object_path_matches = candidate.get("name") == expected_name
        started_at = _inspection_time(payload.get("observed_started_at"))
        finished_at = _inspection_time(payload.get("observed_finished_at"))
        balances = payload.get("broker_reported_balances")
        cash = payload.get("cash")
        historical_window_match = False
        historical_reason = "gcs_object_invalid"
        try:
            _validate_history_object(payload, config, candidate, requested_after, inspection_completed)
        except _Rejected as rejected:
            historical_reason = rejected.category
        else:
            historical_window_match = True
        current_stale = started is not None and started < now - OBSERVATION_WINDOW
        result = {
            "historical_window_match": historical_window_match,
            "current_stale": current_stale,
            "reason": "source_binding_mismatch" if not source_matches else historical_reason,
            "source_binding_matches": source_matches,
            "scope_matches": scope_matches,
            "target_matches": target_matches,
            "schema_matches": schema_matches,
            "trigger_time_matches": trigger_time_matches,
            "object_path_matches": object_path_matches,
            "observed_started_at": started_at,
            "observed_finished_at": finished_at,
            "balance_currency_rows": len(balances) if isinstance(balances, list) else 0,
            "cash_currency_rows": len(cash) if isinstance(cash, list) else 0,
        }
        if historical_window_match and current_stale:
            result["reason"] = "historical_match_currently_stale"
        elif historical_window_match:
            result["reason"] = "historical_match_currently_fresh"
        observations.append(result)

    return {
        "inspection": "complete",
        "target": target,
        "requested_after": requested_after.isoformat().replace("+00:00", "Z"),
        "historical_inspection_completed_at": inspection_completed.isoformat().replace("+00:00", "Z"),
        "inspected_at": now.isoformat().replace("+00:00", "Z"),
        "candidate_count": len(observations),
        "historical_window_match_count": sum(item["historical_window_match"] for item in observations),
        "currently_stale_count": sum(item["current_stale"] for item in observations),
        "source_binding_matches": any(item["source_binding_matches"] for item in observations),
        "observations": observations,
    }


def _inspection_time(value: object) -> str | None:
    try:
        return _aware(value).isoformat().replace("+00:00", "Z")
    except _Rejected:
        return None


def _try_aware(value: object) -> datetime | None:
    try:
        return _aware(value)
    except _Rejected:
        return None


def main(
    argv: list[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    open_store: Callable[[str], Any] | None = None,
    session_factory: Callable[[], Any] | None = None,
    http_post: Callable[..., Any] | None = None,
    now_reader: Callable[[], datetime] | None = None,
    http_get: Callable[..., Any] | None = None,
    service_metadata: object = None,
) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ["--validate-independent-audience"]:
        try:
            config = _independent_config(os.environ if environ is None else environ, require_id_token=False)
        except Exception:  # noqa: BLE001 - never disclose invalid operational input
            print("independent_audience=error:independent_config_invalid")
            return 1
        # The workflow redirects this one verified origin to GITHUB_OUTPUT.
        print(f"service_url={config.service_url}")
        return 0
    if args in (["--validate-independent-account-snapshot"], ["--independent-account-snapshot"]):
        env = os.environ if environ is None else environ
        try:
            config = _independent_config(env)
            _account_facts_sync_config(env)
            if args == ["--validate-independent-account-snapshot"]:
                print("independent_config=ok")
                return 0
            metadata = _read_independent_service_metadata(config) if service_metadata is None else service_metadata
            result = observe_independent_account_snapshot(
                env, service_metadata=metadata, http_get=http_get or _default_http_get,
                http_post=http_post or _default_http_post,
                now_reader=now_reader or (lambda: datetime.now(UTC)),
            )
        except _Rejected as rejected:
            result = DailyAccountRecordResult("error", rejected.category)
        except Exception:  # noqa: BLE001 - do not print private service metadata errors
            result = DailyAccountRecordResult("error", "independent_config_invalid")
        observation = f"error:{result.category}" if result.status == "error" else result.status
        print(f"observation={observation} account_facts_publish={result.publish_status}")
        return int(result.status == "error" or result.publish_status in {"rejected", "unknown"})
    if args == ["--inspect-sg-probe-permissions"]:
        try:
            result = inspect_sg_probe_permissions(
                os.environ if environ is None else environ,
                session_factory=session_factory or _authorized_session,
            )
        except _Rejected as rejected:
            print(f"permission_inspection=error:{rejected.category}")
            return 1
        print(json.dumps(result, separators=(",", ":"), sort_keys=True))
        return 0
    if (len(args) == 7 and args[0] == "--inspect-archived-account-snapshot"
            and args[1] == "--target" and args[3] == "--triggered-at"
            and args[5] == "--completed-at" and args[2] in {"paper", "sg"}):
        try:
            result = inspect_archived_account_snapshot(
                os.environ if environ is None else environ,
                target=args[2],
                triggered_at=args[4],
                completed_at=args[6],
                open_store=open_store or _open_store,
                now_reader=now_reader or (lambda: datetime.now(timezone.utc)),
            )
        except _Rejected as rejected:
            print(f"archive_inspection=error:{rejected.category}")
            return 1
        except Exception:
            print("archive_inspection=error:gcs_read_failed")
            return 1
        print(json.dumps(result, separators=(",", ":"), sort_keys=True))
        return 0
    if args:
        print("error: config_invalid")
        return 1
    diagnostics: dict[str, Any] = {}
    result = record_daily_account_snapshot(
        os.environ if environ is None else environ,
        open_store=open_store or _open_store,
        session_factory=session_factory or _authorized_session,
        http_post=http_post or _default_http_post,
        now_reader=now_reader or (lambda: datetime.now(timezone.utc)),
        diagnostics=diagnostics,
    )
    record_part = f"record=error:{result.category}" if result.status == "error" else f"record={result.status}"
    publish_part = f"account_facts_publish={result.publish_status}"
    print(f"{record_part} {publish_part}")
    if diagnostics:
        print("snapshot_diagnostics=" + json.dumps(diagnostics, separators=(",", ":"), sort_keys=True))
    if result.status == "error" or result.publish_status in {"rejected", "unknown"}:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
