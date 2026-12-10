#!/usr/bin/env python3
"""Publish one PAPER daily runtime projection to the existing private bucket.

This step does not call the heartbeat command, send a notification, or query a
broker. It reads reports the heartbeat already knows how to list and writes the
unchanged projection JSON once.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts import execution_report_heartbeat as heartbeat
from scripts.daily_runtime_projection import project_listed_reports
from scripts.runtime_heartbeat_policy import (
    canonical_serving_route,
    load_runtime_targets,  # noqa: F401
    resolve_bound_scheduler,
)

try:
    from scripts import _daily_runtime_projection_helpers as _helpers
except ModuleNotFoundError:  # executed as `python scripts/publish_daily_runtime_projection.py`
    import _daily_runtime_projection_helpers as _helpers  # type: ignore[no-redef]


# Extracted helpers stay importable from this module, including private names
# used by tests and monkeypatches.
_BUCKET = _helpers._BUCKET
_MAX_REPORTS = _helpers._MAX_REPORTS
_LOOKBACK_HOURS = _helpers._LOOKBACK_HOURS
_LIST_TIMEOUT_SECONDS = _helpers._LIST_TIMEOUT_SECONDS
_READ_TIMEOUT_SECONDS = _helpers._READ_TIMEOUT_SECONDS
_MAX_REPORT_BYTES = _helpers._MAX_REPORT_BYTES
_MAX_LIST_BYTES = _helpers._MAX_LIST_BYTES
_MAX_LIST_SCAN = _helpers._MAX_LIST_SCAN
_RUNTIME_DAILY_SYNC_PATH = _helpers._RUNTIME_DAILY_SYNC_PATH
_RUNTIME_DAILY_SYNC_TIMEOUT_SECONDS = _helpers._RUNTIME_DAILY_SYNC_TIMEOUT_SECONDS
_RUNTIME_DAILY_SYNC_MAX_BODY_BYTES = _helpers._RUNTIME_DAILY_SYNC_MAX_BODY_BYTES
_RUNTIME_DAILY_SYNC_MAX_RESPONSE_BYTES = _helpers._RUNTIME_DAILY_SYNC_MAX_RESPONSE_BYTES
_HTTPS_HOST = _helpers._HTTPS_HOST
_RUNTIME_DAILY_SYNC_TARGET_KEY = _helpers._RUNTIME_DAILY_SYNC_TARGET_KEY

_Rejected = _helpers._Rejected
_KnownFailure = _helpers._KnownFailure

_prefix = _helpers._prefix
_enabled = _helpers._enabled
_require_config = _helpers._require_config
_positive_int = _helpers._positive_int
_field = _helpers._field
_container_env_value = _helpers._container_env_value
_explicitly_enabled = _helpers._explicitly_enabled
_deployment_enabled = _helpers._deployment_enabled
_one_shot_report_root = _helpers._one_shot_report_root
_one_shot_output_prefix = _helpers._one_shot_output_prefix
_one_shot_serving_deployment = _helpers._one_shot_serving_deployment
_one_shot_disabled_reason = _helpers._one_shot_disabled_reason
_deployment_matches_paper = _helpers._deployment_matches_paper
_select_target = _helpers._select_target
_quiet_read = _helpers._quiet_read
_bounded_objects = _helpers._bounded_objects
_gs_object = _helpers._gs_object
_list_bounded = _helpers._list_bounded
_read_bounded = _helpers._read_bounded
_object_uri = _helpers._object_uri
_upload = _helpers._upload
_publish_handoff = _helpers._publish_handoff
_validate_private_result_path = _helpers._validate_private_result_path
_write_private_result = _helpers._write_private_result
_runtime_daily_sync_url = _helpers._runtime_daily_sync_url
_bounded_sync_json = _helpers._bounded_sync_json


def _one_shot_environment(
    env: Mapping[str, str], *, report_root_uri: str | None = None, defer_report_root: bool = False, live: bool = False,
) -> dict[str, str]:
    """Enable only this projection process without changing runtime control."""
    if (
        env.get("RUNTIME_TARGET_ENABLED") not in {"true", "false"}
        or env.get("RUNTIME_HEARTBEAT_ACCOUNT_SCOPE") not in ({"SG", "HK"} if live else {"PAPER"})
        or not env.get("CLOUD_RUN_REGION")
        or not env.get("GOOGLE_APPLICATION_CREDENTIALS")
        or not env.get("CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE")
        or env["GOOGLE_APPLICATION_CREDENTIALS"] != env["CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"]
    ):
        raise _Rejected("one_shot_config_invalid")
    base = report_root_uri
    if base is None and not defer_report_root:
        # Retain direct helper compatibility; the production one-shot path defers
        # this choice until it has verified the active serving revision.
        configured = env.get("RUNTIME_HEARTBEAT_GCS_URIS") or env.get("EXECUTION_REPORT_GCS_URI") or ""
        base = _one_shot_report_root(configured)
    if base is not None:
        base = _one_shot_report_root(base)
        for name in ("RUNTIME_HEARTBEAT_GCS_URIS", "EXECUTION_REPORT_GCS_URI"):
            configured = str(env.get(name) or "").strip()
            if configured and _one_shot_report_root(configured) != base:
                raise _Rejected("one_shot_report_prefix_conflict")
    prefix = "" if live else _one_shot_output_prefix(
        env.get("RUNTIME_DAILY_PROJECTION_GCS_PREFIX") or "",
        report_root_uri=base,
    )
    scoped = {
        **env, "RUNTIME_DAILY_PROJECTION_ENABLED": "true", "RUNTIME_DAILY_PROJECTION_TARGET_ID": env.get("RUNTIME_HEARTBEAT_ACCOUNT_SCOPE", "").lower() if live else "paper",
        "RUNTIME_DAILY_PROJECTION_GCS_PREFIX": prefix, "RUNTIME_DAILY_SYNC_ENABLED": "true",
        # The console origin comes from protected configuration, never from source.
        "RUNTIME_DAILY_SYNC_URL": _runtime_daily_sync_url(str(env.get("RUNTIME_DAILY_SYNC_URL") or "")),
    }
    target = _select_target(scoped, live=live)
    if not env.get("CLOUD_RUN_SERVICE") or target.get("service") != env["CLOUD_RUN_SERVICE"]:
        raise _Rejected("one_shot_config_invalid")
    return scoped


def _profiles_from_same_readback(
    target: Mapping[str, Any],
    payload: Mapping[str, Any],
    *,
    project: str | None,
) -> list[dict[str, Any]]:
    service = str(target.get("service") or "").strip()
    original = heartbeat._describe_cloud_run_service

    def _same_readback(requested: str, *, project: str | None) -> dict[str, Any]:
        if requested == service:
            return dict(payload)
        return original(requested, project=project)

    heartbeat._describe_cloud_run_service = _same_readback
    try:
        return heartbeat._hydrate_runtime_target_profiles([dict(target)], project=project)
    finally:
        heartbeat._describe_cloud_run_service = original


# Compatibility-only matching for the unadopted natural daily publisher.
# It conveys no verified-route or cycle-health authority.
def _legacy_scheduler_identity(job: Mapping[str, Any], service: str) -> bool:
    """Reuse the heartbeat helper's service and URI rule, including paused jobs."""

    probe = dict(job)
    probe["state"] = "ENABLED"
    return heartbeat._scheduler_job_targets_strategy_run(probe, service)

def _legacy_confirmed_scheduler(
    target: Mapping[str, Any],
    *,
    project: str | None,
) -> tuple[dict[str, Any], str | None]:
    """Use the service's Cloud Scheduler job instead of the template cron."""

    service = str(target.get("service") or "").strip()
    jobs = heartbeat._list_scheduler_jobs(project=project)
    if not isinstance(jobs, list):
        raise RuntimeError("schedule_unavailable")
    enabled: list[Mapping[str, Any]] = []
    paused: list[Mapping[str, Any]] = []
    other: list[Mapping[str, Any]] = []
    for job in jobs:
        if not isinstance(job, Mapping):
            continue
        state = str(job.get("state") or "").strip().upper()
        same_service = _legacy_scheduler_identity(job, service)
        if state == "ENABLED" and same_service:
            enabled.append(job)
        elif state == "PAUSED" and same_service:
            paused.append(job)
        elif same_service:
            other.append(job)
    if len(enabled) == 1 and not other:
        job = enabled[0]
        schedule = str(job.get("schedule") or "").strip()
        timezone_name = str(job.get("timeZone") or "").strip()
        if len(schedule.split()) != 5 or not timezone_name:
            return dict(target), "scheduler_conflict"
        scheduler = dict(target.get("scheduler") or {})
        scheduler["main_time"] = schedule
        scheduler["timezone"] = timezone_name
        return {**target, "scheduler": scheduler}, None
    if enabled or other:
        return dict(target), "scheduler_conflict"
    if paused:
        return dict(target), "scheduler_paused"
    return dict(target), "scheduler_missing"


def _confirmed_scheduler(
    target: Mapping[str, Any],
    *,
    project: str | None,
    serving_context: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], str | None]:
    """Resolve only the independently established serving origin and route."""

    try:
        binding = canonical_serving_route(serving_context)
        if binding["service"] != target.get("service"):
            raise ValueError()
    except ValueError:
        return {**target, "scheduler": {}}, "scheduler_context_unevaluable"
    jobs = heartbeat._list_scheduler_jobs(project=project)
    if not isinstance(jobs, list):
        raise RuntimeError("schedule_unavailable")
    return resolve_bound_scheduler(target, jobs, serving_context=serving_context)


def _live_binding_digest(env: Mapping[str, str], nonce: str) -> str:
    if re.fullmatch(r"[0-9a-f]{64}", nonce or "") is None:
        raise _Rejected("preflight_invalid")
    scope = env.get("RUNTIME_HEARTBEAT_ACCOUNT_SCOPE")
    if scope not in {"SG", "HK"} or env.get("DAILY_TARGET") != scope.lower():
        raise _Rejected("preflight_invalid")
    target = _select_target(env, live=True)
    raw = json.loads(env.get("RUNTIME_TARGET_JSON") or "")
    if not isinstance(raw, dict):
        raise _Rejected("preflight_invalid")
    selector = raw.get("account_selector")
    if isinstance(selector, list):
        if len(selector) != 1:
            raise _Rejected("preflight_invalid")
        selector = selector[0]
    binding = {
        "platform": "longbridge", "service_name": target.get("service"),
        "strategy_profile": target.get("strategy_profile"),
        "account_scope": "sg" if scope == "SG" else "HK",
        "account_selector": selector, "deployment_selector": raw.get("deployment_selector"),
        "source_binding_id": env.get("ACCOUNT_HISTORY_EXPECTED_SOURCE_BINDING_ID"),
        "target_id": env.get("DAILY_TARGET"),
    }
    if (target.get("service") != env.get("CLOUD_RUN_SERVICE")
            or raw.get("strategy_profile") != target.get("strategy_profile")
            or any(not isinstance(v, str) or not v or v != v.strip() for v in binding.values())
            or re.fullmatch(r"[0-9a-f]{64}", binding["source_binding_id"]) is None):
        raise _Rejected("preflight_invalid")
    body = {"binding": binding, "domain": "qsl.longbridge-daily-binding.v1", "nonce": nonce}
    canonical = json.dumps(body, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def _verify_receiver_token(env: Mapping[str, str], http_post: Callable[..., Any] | None = None) -> bool:
    token = env.get("EXECUTION_EVIDENCE_SYNC_TOKEN") or ""
    if not token or token != token.strip():
        return False
    try:
        if http_post is None:
            import requests
            http_post = requests.post
        url = _runtime_daily_sync_url(str(env.get("RUNTIME_DAILY_SYNC_URL") or ""))
        response = http_post(url, headers={"Authorization": f"Bearer {token}",
                             "Content-Type": "application/json"}, data=b"{",
                             timeout=_RUNTIME_DAILY_SYNC_TIMEOUT_SECONDS,
                             allow_redirects=False, stream=True)
        return (response.status_code == 400 and _bounded_sync_json(response)
                == {"ok": False, "error": "request body must be valid JSON"})
    except Exception:
        return False


def _sync_runtime_daily(
    env: Mapping[str, str],
    body: str,
    *,
    business_date: str,
    target_key: str,
    http_post: Callable[..., Any] | None = None,
    live_target_key: str | None = None,
    observed_at: str | None = None,
) -> str:
    if env.get("RUNTIME_DAILY_SYNC_ENABLED") != "true":
        return "disabled"
    if target_key != (live_target_key or _RUNTIME_DAILY_SYNC_TARGET_KEY):
        return "rejected"
    binding_id = str(env.get("ACCOUNT_HISTORY_EXPECTED_SOURCE_BINDING_ID") or "") if live_target_key else ""
    if live_target_key and re.fullmatch(r"[0-9a-f]{64}", binding_id) is None:
        return "rejected"
    try:
        url = _runtime_daily_sync_url(str(env.get("RUNTIME_DAILY_SYNC_URL") or ""))
        token = str(env.get("EXECUTION_EVIDENCE_SYNC_TOKEN") or "")
        if not token or token != token.strip():
            raise _Rejected("qrs_sync_config_invalid")
    except _Rejected:
        return "rejected"
    encoded = body.encode("utf-8")
    if len(encoded) > _RUNTIME_DAILY_SYNC_MAX_BODY_BYTES:
        return "rejected"
    try:
        if http_post is None:
            import requests

            http_post = requests.post
        response = http_post(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
                **({"X-QSL-Source-Binding-ID": binding_id} if live_target_key else {}),
            },
            data=encoded,
            timeout=_RUNTIME_DAILY_SYNC_TIMEOUT_SECONDS,
            allow_redirects=False,
            stream=True,
        )
    except Exception:
        return "unknown"
    status_code = getattr(response, "status_code", None)
    if not isinstance(status_code, int):
        return "unknown"
    if getattr(response, "is_redirect", False) or 300 <= status_code < 400:
        return "rejected"
    if 400 <= status_code < 500:
        return "rejected"
    if status_code >= 500 or not 200 <= status_code < 300:
        return "unknown"
    try:
        payload = _bounded_sync_json(response)
    except Exception:
        return "unknown"
    if isinstance(payload, dict) and payload.get("ok") is False:
        return "rejected"
    if (
        not isinstance(payload, dict)
        or payload.get("ok") is not True
        or payload.get("stored") is not True
        or payload.get("business_date") != business_date
        or payload.get("target_key") != target_key
        or (live_target_key is not None and payload.get("observed_at") != observed_at)
        or not isinstance(payload.get("account_key"), str)
        or not payload["account_key"]
    ):
        return "unknown"
    return "recorded"


# Keep the existing daily chain unchanged until an explicit caller adoption.
def publish(
    env: Mapping[str, str],
    *,
    now: dt.datetime,
    session_dates_loader: Any = None,
    client: Any = None,
    list_objects: Callable[..., list[dict[str, Any]]] | None = None,
    read_payload: Callable[[str], Mapping[str, Any] | None] | None = None,
    report_globs: Callable[[dt.datetime, dt.datetime], list[str]] | None = None,
    http_post: Callable[..., Any] | None = None,
    one_shot_only: bool = False,
    live_one_shot: bool = False,
    private_result_path: str | os.PathLike[str] | None = None,
) -> tuple[str, str, str]:
    """Return record status, date, and independently confirmed QRS sync status."""

    if one_shot_only:
        env = _one_shot_environment(env, defer_report_root=True, live=live_one_shot)
    private_result_destination = (
        _validate_private_result_path(private_result_path) if private_result_path is not None else None
    )
    if not _enabled(env):
        return "disabled", "", "disabled"
    prefix = None if one_shot_only else _require_config(env)
    if now.tzinfo is None or now.utcoffset() is None:
        raise _Rejected("config_invalid")
    observed = now.astimezone(dt.timezone.utc)
    limit = _positive_int(env.get("RUNTIME_HEARTBEAT_MAX_REPORTS_TO_READ"), _MAX_REPORTS)
    if one_shot_only and limit > _MAX_REPORTS:
        raise _Rejected("one_shot_config_invalid")
    try:
        lookback = float(env.get("RUNTIME_HEARTBEAT_LOOKBACK_HOURS") or _LOOKBACK_HOURS)
        grace = float(env.get("RUNTIME_HEARTBEAT_PUBLICATION_GRACE_MINUTES") or "30")
    except ValueError as exc:
        raise _Rejected("config_invalid") from exc
    if lookback <= 0 or grace < 0:
        raise _Rejected("config_invalid")
    target = _select_target(env, live=live_one_shot)
    project = (
        env.get("RUNTIME_HEARTBEAT_GCP_PROJECT_ID")
        or env.get("GCP_PROJECT_ID")
        or env.get("GOOGLE_CLOUD_PROJECT")
    )
    service = str(target.get("service") or "").strip()
    try:
        payload = heartbeat._describe_cloud_run_service(service, project=project)
        if not isinstance(payload, dict):
            raise _KnownFailure("schedule_unavailable")
        if one_shot_only:
            payload = _one_shot_serving_deployment(payload, service=service, project=project, region=env["CLOUD_RUN_REGION"])
            env = _one_shot_environment(
                env, report_root_uri=payload.get("one_shot_report_root_uri"), live=live_one_shot
            )
            prefix = None if live_one_shot else _require_config(env)
        deployed = heartbeat._deployed_runtime_target(payload)
        hydrated = _profiles_from_same_readback(target, payload, project=project)
        if not one_shot_only:
            hydrated = heartbeat._hydrate_runtime_target_schedules(hydrated, project=project)
    except RuntimeError as exc:
        raise _KnownFailure("schedule_unavailable") from None
    deployment_matches = (_field(deployed, ("account_scope", "account_group", "account_region")) == target.get("account_scope")
                          and _field(deployed, ("service_name", "service", "cloud_run_service")) == target.get("service")) if live_one_shot else _deployment_matches_paper(target, deployed)
    if not deployment_matches or (not one_shot_only and not _deployment_enabled(payload, deployed)):
        raise _Rejected("deployed_target_rejected")
    if len(hydrated) != 1:
        raise _Rejected("target_not_unique")
    if one_shot_only:
        timezone_name = str(deployed.get("market_timezone") or _container_env_value(payload, "LONGBRIDGE_MARKET_TIMEZONE") or "")
        if (
            not timezone_name or hydrated[0].get("market_timezone") != timezone_name
            or (not live_one_shot and (timezone_name != "America/New_York"
                or f"{service}|{hydrated[0].get('strategy_profile')}|paper" != _RUNTIME_DAILY_SYNC_TARGET_KEY))
        ):
            raise _Rejected("one_shot_target_invalid")
        hydrated[0] = {**hydrated[0], "scheduler": {},
                       **({"market_timezone": "America/New_York"} if live_one_shot else {})}
        scheduler_error = _one_shot_disabled_reason(
            payload, deployed, declared_runtime_enabled=env["RUNTIME_TARGET_ENABLED"]
        )
    else:
        try:
            hydrated[0], scheduler_error = _legacy_confirmed_scheduler(hydrated[0], project=project)
        except RuntimeError as exc:
            raise _KnownFailure("schedule_unavailable") from None
    since = observed - dt.timedelta(hours=lookback)
    globs = (report_globs or heartbeat._report_globs)(since, observed)
    if not globs:
        raise _Rejected("config_invalid")
    store = client if client is not None else (_one_shot_storage_client(env) if one_shot_only else _storage_client())
    if list_objects is None:
        objects, read_errors = _list_bounded(store, globs, since=since, limit=limit)
    else:
        objects, read_errors = _bounded_objects(
            globs,
            project=project,
            since=since,
            limit=limit,
            list_objects=list_objects,
        )
    if scheduler_error:
        read_errors.append(scheduler_error)
    if read_payload is None:
        kept: list[tuple[str, dt.datetime]] = []
        cached: dict[str, dict[str, Any]] = {}
        for uri, updated_at in objects:
            payload_value, error = _read_bounded(store, uri)
            if error or payload_value is None:
                read_errors.append(error or "read_failed")
                continue
            cached[uri] = payload_value
            kept.append((uri, updated_at))
        objects = kept

        def read_payload(
            uri: str,
            cached: dict[str, dict[str, Any]] = cached,
        ) -> dict[str, Any] | None:
            return cached.get(uri)

    kwargs: dict[str, Any] = {
        "observed_at": observed,
        "publication_grace": dt.timedelta(minutes=grace),
        "market_aware": str(env.get("RUNTIME_HEARTBEAT_MARKET_AWARE") or "true").strip().lower()
        not in {"0", "false", "no", "off"},
        "read_errors": read_errors,
    }
    if session_dates_loader is not None:
        kwargs["session_dates_loader"] = session_dates_loader
    if one_shot_only:
        kwargs["business_date"] = observed.astimezone(ZoneInfo("America/New_York" if live_one_shot else timezone_name)).date()
    projected = project_listed_reports(
        targets=hydrated,
        objects=objects,
        read_payload=read_payload,
        **kwargs,
    )
    records = projected.get("records")
    if not isinstance(records, list) or len(records) != 1:
        raise _Rejected("target_not_unique")
    if one_shot_only:
        projected["completeness"] = records[0]["completeness"] = "incomplete"
        records[0]["schedule"]["reason"] = scheduler_error
        if records[0]["status"] not in {"unknown", "reconciliation_required", "failed", "blocked", "conflict"}:
            records[0]["status"] = "read_incomplete"
            records[0]["kind"] = "incomplete"
    business_date = records[0].get("business_date")
    if not isinstance(business_date, str) or not business_date:
        raise _KnownFailure("schedule_unavailable")
    # QRS stores the fixed PAPER target with its canonical lower-case scope.
    # Keep the actual scope check above case-insensitive and serialize this
    # normalized representation once so GCS and the optional POST share bytes.
    if live_one_shot:
        records[0]["target"]["account_scope"] = str(target["account_scope"]).lower()
    elif records[0].get("target_key") == _RUNTIME_DAILY_SYNC_TARGET_KEY:
        records[0]["target"]["account_scope"] = "paper"
    body = json.dumps(projected, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    target_keys = [record.get("target_key") for record in records]
    if private_result_destination is not None and (
        any(not isinstance(key, str) or not key for key in target_keys)
        or len(set(target_keys)) != len(target_keys)
    ):
        raise _Rejected("private_result_target_invalid")
    if live_one_shot:
        if not records[0].get("runs"):
            raise _Rejected("no_attributable_runs")
        expected_key = f"{service}|{hydrated[0].get('strategy_profile')}|{str(target.get('account_scope')).lower()}"
        sync_status = _sync_runtime_daily(
            env, body, business_date=business_date, target_key=str(records[0].get("target_key") or ""),
            http_post=http_post, live_target_key=expected_key, observed_at=projected.get("observed_at"),
        )
        return "recorded" if sync_status == "recorded" else "failed", business_date, sync_status
    if prefix is None:
        raise _Rejected("one_shot_report_prefix_unavailable")
    uploaded = _upload(store, prefix, business_date, observed, body)
    if uploaded == "already_recorded":
        return "already_recorded", business_date, "skipped_existing"
    sync_status = _sync_runtime_daily(
        env,
        body,
        business_date=business_date,
        target_key=str(records[0].get("target_key") or ""),
        http_post=http_post,
    )
    _publish_handoff(env, store, prefix, business_date, observed, uploaded)
    if private_result_destination is not None:
        _write_private_result(private_result_destination, {
            "projection_uri": uploaded,
            "business_date": business_date,
            "target_keys": target_keys,
            "projection_completeness": projected.get("completeness"),
        })
    return "recorded", business_date, sync_status


def publish_verified(
    env: Mapping[str, str],
    *,
    now: dt.datetime,
    session_dates_loader: Any = None,
    client: Any = None,
    list_objects: Callable[..., list[dict[str, Any]]] | None = None,
    read_payload: Callable[[str], Mapping[str, Any] | None] | None = None,
    report_globs: Callable[[dt.datetime, dt.datetime], list[str]] | None = None,
    http_post: Callable[..., Any] | None = None,
    serving_context: Mapping[str, Any] | None = None,
) -> tuple[str, str, str]:
    """Return record status, date, and independently confirmed QRS sync status.

    A caller must supply a separately admitted serving revision/route context.
    Without it, this opt-in path remains explicitly unevaluable and writes nothing.
    The natural daily CLI deliberately continues through legacy publish().
    """

    if not _enabled(env):
        return "disabled", "", "disabled"
    prefix = _require_config(env)
    if now.tzinfo is None or now.utcoffset() is None:
        raise _Rejected("config_invalid")
    observed = now.astimezone(dt.timezone.utc)
    limit = _positive_int(env.get("RUNTIME_HEARTBEAT_MAX_REPORTS_TO_READ"), _MAX_REPORTS)
    try:
        lookback = float(env.get("RUNTIME_HEARTBEAT_LOOKBACK_HOURS") or _LOOKBACK_HOURS)
        grace = float(env.get("RUNTIME_HEARTBEAT_PUBLICATION_GRACE_MINUTES") or "30")
    except ValueError as exc:
        raise _Rejected("config_invalid") from exc
    if lookback <= 0 or grace < 0:
        raise _Rejected("config_invalid")
    target = _select_target(env)
    project = (
        env.get("RUNTIME_HEARTBEAT_GCP_PROJECT_ID")
        or env.get("GCP_PROJECT_ID")
        or env.get("GOOGLE_CLOUD_PROJECT")
    )
    service = str(target.get("service") or "").strip()
    try:
        # Preserve one supplied observation even if a transport mutates its input.
        serving_context = deepcopy(serving_context)
        binding = canonical_serving_route(serving_context)
        if binding["service"] != service:
            raise ValueError()
        revision = serving_context["revision"]
        revision_spec = revision.get("spec") if isinstance(revision, Mapping) else None
        if (not isinstance(revision_spec, Mapping)
                or not isinstance(revision_spec.get("containers"), list)):
            raise ValueError()
    except (KeyError, TypeError, ValueError):
        raise _KnownFailure("schedule_unevaluable") from None
    try:
        payload = heartbeat._describe_cloud_run_service(service, project=project)
        if not isinstance(payload, dict):
            raise RuntimeError("schedule_unavailable")
    except RuntimeError:
        raise _KnownFailure("schedule_unavailable") from None
    try:
        # The service template may be staged while an older revision serves.
        # Compare serving identity, then use only that bound revision's config.
        readback_binding = canonical_serving_route({**serving_context, "service": payload})
        if readback_binding != binding:
            raise ValueError()
    except ValueError:
        raise _KnownFailure("schedule_unevaluable") from None
    serving_payload = {"spec": {"template": {"spec": dict(revision_spec)}}}
    try:
        deployed = heartbeat._deployed_runtime_target(serving_payload)
        hydrated = _profiles_from_same_readback(target, serving_payload, project=project)
    except RuntimeError:
        raise _KnownFailure("schedule_unavailable") from None
    if not _deployment_matches_paper(target, deployed) or not _deployment_enabled(serving_payload, deployed):
        raise _Rejected("deployed_target_rejected")
    if len(hydrated) != 1:
        raise _Rejected("target_not_unique")
    try:
        hydrated[0], scheduler_error = _confirmed_scheduler(
            hydrated[0], project=project, serving_context=serving_context,
        )
    except RuntimeError:
        raise _KnownFailure("schedule_unavailable") from None
    if scheduler_error:
        # An unproven schedule cannot be archived as a plausible template day.
        raise _KnownFailure("schedule_unevaluable")
    since = observed - dt.timedelta(hours=lookback)
    globs = (report_globs or heartbeat._report_globs)(since, observed)
    if not globs:
        raise _Rejected("config_invalid")
    store = client if client is not None else _storage_client()
    if list_objects is None:
        objects, read_errors = _list_bounded(store, globs, since=since, limit=limit)
    else:
        objects, read_errors = _bounded_objects(
            globs,
            project=project,
            since=since,
            limit=limit,
            list_objects=list_objects,
        )
    if read_payload is None:
        kept: list[tuple[str, dt.datetime]] = []
        cached: dict[str, dict[str, Any]] = {}
        for uri, updated_at in objects:
            payload_value, error = _read_bounded(store, uri)
            if error or payload_value is None:
                read_errors.append(error or "read_failed")
                continue
            cached[uri] = payload_value
            kept.append((uri, updated_at))
        objects = kept

        def read_payload(
            uri: str,
            cached: dict[str, dict[str, Any]] = cached,
        ) -> dict[str, Any] | None:
            return cached.get(uri)

    kwargs: dict[str, Any] = {
        "observed_at": observed,
        "publication_grace": dt.timedelta(minutes=grace),
        "market_aware": str(env.get("RUNTIME_HEARTBEAT_MARKET_AWARE") or "true").strip().lower()
        not in {"0", "false", "no", "off"},
        "read_errors": read_errors,
    }
    if session_dates_loader is not None:
        kwargs["session_dates_loader"] = session_dates_loader
    projected = project_listed_reports(
        targets=hydrated,
        objects=objects,
        read_payload=read_payload,
        **kwargs,
    )
    records = projected.get("records")
    if not isinstance(records, list) or len(records) != 1:
        raise _Rejected("target_not_unique")
    business_date = records[0].get("business_date")
    if not isinstance(business_date, str) or not business_date:
        raise _KnownFailure("schedule_unavailable")
    # QRS stores the fixed PAPER target with its canonical lower-case scope.
    # Keep the actual scope check above case-insensitive and serialize this
    # normalized representation once so GCS and the optional POST share bytes.
    if records[0].get("target_key") == _RUNTIME_DAILY_SYNC_TARGET_KEY:
        records[0]["target"]["account_scope"] = "paper"
    body = json.dumps(projected, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    uploaded = _upload(store, prefix, business_date, observed, body)
    if uploaded == "already_recorded":
        return "already_recorded", business_date, "skipped_existing"
    sync_status = _sync_runtime_daily(
        env,
        body,
        business_date=business_date,
        target_key=str(records[0].get("target_key") or ""),
        http_post=http_post,
    )
    _publish_handoff(env, store, prefix, business_date, observed, uploaded)
    return "recorded", business_date, sync_status


def _storage_client() -> Any:
    from google.cloud import storage

    return storage.Client()


def _one_shot_storage_client(env: Mapping[str, str]) -> Any:
    import google.auth
    from google.cloud import storage

    credentials, _ = google.auth.load_credentials_from_file(env["GOOGLE_APPLICATION_CREDENTIALS"])
    project = env.get("GCP_PROJECT_ID") or env.get("GOOGLE_CLOUD_PROJECT")
    if not project:
        raise _Rejected("one_shot_config_invalid")
    return storage.Client(project=project, credentials=credentials)


def _sync_exit_code(env: Mapping[str, str], sync_status: str) -> int:
    """An explicitly requested sync needs an ACK; the GCS fact stays separate."""
    if env.get("RUNTIME_DAILY_SYNC_ENABLED") != "true" or sync_status == "recorded":
        return 0
    if sync_status in {"rejected", "disabled"}:
        return 2
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments == ["--live-preflight"]:
        try:
            digest = _live_binding_digest(os.environ, os.environ.get("DAILY_BINDING_NONCE", ""))
            if not _verify_receiver_token(os.environ):
                print(json.dumps({"status": "preflight_unavailable"}))
                return 2
            print(json.dumps({"status": "preflight_verified", "binding_digest": digest}, sort_keys=True))
            return 0
        except Exception:
            print(json.dumps({"status": "preflight_unavailable"}))
            return 2
    one_shot_only = False
    live_one_shot = False
    private_result_path = None
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument in {"--one-shot-paper", "--one-shot-live"} and not one_shot_only:
            one_shot_only = True
            live_one_shot = argument == "--one-shot-live"
            index += 1
        elif argument == "--private-result-file" and private_result_path is None and index + 1 < len(arguments):
            private_result_path = arguments[index + 1]
            index += 2
        else:
            print("daily runtime projection rejected")
            return 2
    if private_result_path is not None and not private_result_path:
        print("daily runtime projection rejected")
        return 2
    try:
        if one_shot_only:
            kwargs = {"one_shot_only": True}
            if live_one_shot:
                kwargs["live_one_shot"] = True
            if private_result_path is not None:
                kwargs["private_result_path"] = private_result_path
            status, business_date, sync_status = publish(os.environ, now=dt.datetime.now(dt.timezone.utc), **kwargs)
        elif private_result_path is not None:
            status, business_date, sync_status = publish(
                os.environ,
                now=dt.datetime.now(dt.timezone.utc),
                private_result_path=private_result_path,
            )
        else:
            status, business_date, sync_status = publish(os.environ, now=dt.datetime.now(dt.timezone.utc))
    except _KnownFailure as exc:
        print(f"daily runtime projection failed; category={exc.code}")
        return 1
    except _Rejected as exc:
        safe_reasons = {"one_shot_config_invalid", "one_shot_output_prefix_unavailable",
                        "one_shot_report_prefix_unavailable",
                        "one_shot_report_prefix_conflict", "one_shot_serving_unavailable",
                        "one_shot_target_invalid", "target_not_unique", "deployed_target_rejected",
                        "config_invalid", "no_attributable_runs"}
        reason = str(exc) if str(exc) in safe_reasons else "rejected"
        print(json.dumps({"status": "rejected", "reason": reason}))
        return 2
    except Exception:
        print("daily runtime projection failed")
        return 1
    if one_shot_only:
        print(json.dumps({
            "status": status if status in {"recorded", "already_recorded"} else "failed",
            "projection_created": status == "recorded", "qrs_ack_valid": sync_status == "recorded",
        }, sort_keys=True, separators=(",", ":")))
        return _sync_exit_code({"RUNTIME_DAILY_SYNC_ENABLED": "true"}, sync_status)
    if status == "disabled":
        print("daily runtime projection disabled")
        return 0
    if status == "recorded":
        print(f"daily runtime projection recorded {business_date}; qrs_sync={sync_status}")
        return _sync_exit_code(os.environ, sync_status)
    if status == "already_recorded":
        print(f"daily runtime projection already recorded {business_date}; qrs_sync={sync_status}")
        return _sync_exit_code(os.environ, sync_status)
    print("daily runtime projection failed")
    return 1


if __name__ == "__main__":
    sys.exit(main())
