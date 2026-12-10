#!/usr/bin/env python3
"""Check Cloud Scheduler and Cloud Run logs, without verifying strategy cycles.

The orchestration lives in ``quant_platform_kit.cloud``; this module keeps the
LongBridge profile plus the historical symbols and hooks used by this
repository's workflows and tests.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from types import SimpleNamespace
from typing import Any

from quant_platform_kit.cloud import _runtime_guard_checks as checks
from quant_platform_kit.cloud import cloud_run_runtime_guard as shared
from quant_platform_kit.cloud.cloud_run_runtime_guard import RuntimeGuardProfile
from quant_platform_kit.common.operational_notification_localization import (
    format_operational_alert,  # noqa: F401
    operational_notification_text,  # noqa: F401
    resolve_operational_notification_locale,  # noqa: F401
)

try:
    from scripts import runtime_guard_alert_dedupe as alert_dedupe
except ModuleNotFoundError:  # executed as `python scripts/cloud_run_runtime_guard.py`
    import runtime_guard_alert_dedupe as alert_dedupe  # type: ignore[no-redef]


PROFILE = RuntimeGuardProfile(
    alert_name="Cloud Run",
    alert_name_from_env=True,
    explicit_services_override_targets=True,
    fail_on_enabled_targets_without_services=True,
    timestamp_filter_last=True,
    success_line_style="no-alerts",
    include_project_in_alert_context=True,
    verbose_gcloud_errors=False,
    disable_link_preview=False,
    scheduler_regex_error_fails_run=True,
)

ERROR_SEVERITIES = set(checks.ERROR_SEVERITIES)
FAILURE_WORDS = checks.FAILURE_WORDS
SCHEDULER_CLOUD_RUN_DEDUP_SECONDS = checks.SCHEDULER_CLOUD_RUN_DEDUP_SECONDS
DEFAULT_LOG_QUERY_MAX_ATTEMPTS = checks.DEFAULT_LOG_QUERY_MAX_ATTEMPTS
DEFAULT_LOG_QUERY_RETRY_SECONDS = checks.DEFAULT_LOG_QUERY_RETRY_SECONDS
_RETRYABLE_LOG_QUERY_MARKERS = checks.RETRYABLE_LOG_QUERY_MARKERS

_split_values = checks.split_values
_parse_timestamp = checks.parse_timestamp
_format_timestamp = checks.format_timestamp
_scheduler_job_names = checks.scheduler_job_names
_scheduler_job_pattern_for_services = checks.scheduler_job_pattern_for_services
_job_matches_service = checks.job_matches_service
_entry_job_name = checks.entry_job_name
_scheduler_entry_since = checks.scheduler_entry_since
_is_duplicate_scheduler_failure = checks.is_duplicate_scheduler_failure
_is_retryable_log_query_error = checks.is_retryable_log_query_error
_coerce_bool = checks.coerce_bool
_target_field = checks.target_field
_runtime_target = checks.runtime_target
_target_enabled = checks.target_enabled
_target_service_names = checks.target_service_names
_status = checks.entry_status
_entry_text = checks.entry_text
_request_path = checks.request_path
_is_success = checks.is_success


def _env_bool(name: str, default: bool = False) -> bool:
    return checks.env_bool(os.environ, name, default)


def _notification_locale() -> str:
    return checks.notification_locale(os.environ)


def _notice(key: str, /, **values: object) -> str:
    return checks.notice(os.environ, key, **values)


def _load_services() -> list[str]:
    return checks.load_services(os.environ, PROFILE)


def _enabled_runtime_target_configured() -> bool:
    return checks.enabled_runtime_target_configured(os.environ)


def _record_missing_monitor_services(
    services: list[str],
    issues: list[str],
    details: list[str],
) -> None:
    if services or not _enabled_runtime_target_configured():
        return
    issues.append(_notice("runtime_guard_service_configuration_error"))
    details.append(
        "enabled runtime target(s) configured but no monitorable Cloud Run services remain"
    )


def _cloud_run_log_filter(service: str, since_text: str, region: str = "") -> str:
    return checks.cloud_run_log_filter(
        service,
        since_text,
        region,
        timestamp_last=PROFILE.timestamp_filter_last,
    )


def _service_job_aliases(service: str) -> list[str]:
    service_name = str(service or "").strip()
    if not service_name:
        return []
    aliases = [service_name]
    if service_name.endswith("-service"):
        aliases.append(service_name.removesuffix("-service"))
    return list(dict.fromkeys(aliases))


def _services_without_success(
    services: list[str],
    success_count_by_service: dict[str, int],
    queried_services: set[str],
) -> list[str]:
    return [
        service
        for service in services
        if service in queried_services and success_count_by_service.get(service, 0) == 0
    ]


def _run_gcloud(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, text=True, capture_output=True, check=False)


def _run_gcloud_json(args: list[str], context: str) -> Any:
    result = _run_gcloud(args)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(detail or f"gcloud {context} failed")
    if not result.stdout.strip():
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"gcloud {context} returned invalid JSON: {exc}") from exc


def _log_query_retry_config() -> tuple[int, float]:
    return checks.log_query_retry_config(os.environ)


def _run_gcloud_logging(project: str, log_filter: str, limit: int) -> list[dict[str, Any]]:
    settings = SimpleNamespace(project=project, log_limit=limit)
    return shared._run_logging(  # type: ignore[arg-type]
        settings,
        log_filter,
        os.environ,
        _run_gcloud,
        time.sleep,
    )


def _target_configuration() -> tuple[list[dict[str, Any]], dict[str, Any]]:
    return checks.target_configuration(os.environ)


def _target_payloads() -> list[dict[str, Any]]:
    targets, _defaults = _target_configuration()
    return targets


def _region_for_service(service: str) -> str:
    return checks.region_for_service(service, os.environ, PROFILE)


def _latest_ready_revision_started_at(project: str, service: str) -> dt.datetime | None:
    return shared._revision_started_at(
        project,
        service,
        _region_for_service(service),
        _run_gcloud,
    )


def _cloud_run_log_since(project: str, service: str, fallback: dt.datetime) -> dt.datetime:
    try:
        revision_start = _latest_ready_revision_started_at(project, service)
    except RuntimeError as exc:
        print(
            f"Unable to resolve latest ready revision for {service}; using lookback window: {exc}",
            file=sys.stderr,
        )
        return fallback
    if revision_start and revision_start > fallback:
        return revision_start
    return fallback


def _is_ignorable_monitor_dispatch_capacity_warning(entry: dict[str, Any]) -> bool:
    return checks.is_ignorable_monitor_dispatch_capacity_warning(entry, os.environ)


def _is_failure(entry: dict[str, Any]) -> bool:
    return checks.is_failure(entry, os.environ, PROFILE)


def _labels(entry: dict[str, Any]) -> dict[str, Any]:
    resource = entry.get("resource") or {}
    labels = resource.get("labels") or {}
    return labels if isinstance(labels, dict) else {}


def _summarize(entry: dict[str, Any]) -> str:
    labels = _labels(entry)
    target = labels.get("service_name") or labels.get("job_id") or labels.get("job_name")
    timestamp = str(entry.get("timestamp") or "-")
    severity = str(entry.get("severity") or "-")
    status = _status(entry)
    status_text = f" status={status}" if status is not None else ""
    text = re.sub(r"\s+", " ", _entry_text(entry)).strip()
    if len(text) > 180:
        text = text[:177] + "..."
    suffix = f" {text}" if text else ""
    return f"- {timestamp} {target or '<unknown>'} severity={severity}{status_text}{suffix}"


def _telegram_secret_project() -> str | None:
    return (
        os.environ.get("RUNTIME_HEARTBEAT_GCP_PROJECT_ID")
        or os.environ.get("RUNTIME_GUARD_GCP_PROJECT_ID")
        or os.environ.get("GCP_PROJECT_ID")
        or os.environ.get("GOOGLE_CLOUD_PROJECT")
    )


def _load_telegram_token_from_secret() -> str:
    secret_name = (os.environ.get("TELEGRAM_TOKEN_SECRET_NAME") or "").strip()
    if not secret_name:
        return ""
    command = ["gcloud", "secrets", "versions", "access", "latest", "--secret", secret_name]
    project = _telegram_secret_project()
    if project:
        command.extend(["--project", project])
    result = _run_gcloud(command)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        print(
            f"Unable to read Telegram token from Secret Manager: {detail or 'gcloud failed'}",
            file=sys.stderr,
        )
        return ""
    return result.stdout.strip()


def _telegram_token() -> str:
    direct_token = (os.environ.get("TELEGRAM_TOKEN") or os.environ.get("TG_TOKEN") or "").strip()
    if direct_token:
        return direct_token
    return _load_telegram_token_from_secret()


def _send_telegram(message: str) -> bool:
    targets: list[tuple[str, str]] = []

    token = _telegram_token()
    for chat_id in _split_values(os.environ.get("GLOBAL_TELEGRAM_CHAT_ID")):
        if token:
            targets.append((token, chat_id))

    unique_targets = list(dict.fromkeys(targets))
    if not unique_targets:
        print("No Telegram token/chat configured; unable to send runtime guard alert.", file=sys.stderr)
        return False

    ok = True
    base_url = "https://api.telegram.org"
    for token_value, chat_id in unique_targets:
        body = urllib.parse.urlencode({"chat_id": chat_id, "text": message}).encode()
        request = urllib.request.Request(
            f"{base_url.rstrip('/')}/bot{token_value}/sendMessage",
            data=body,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                if response.status >= 400:
                    ok = False
                    print(f"Telegram returned HTTP {response.status}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            ok = False
            print(f"Telegram send failed: {type(exc).__name__}", file=sys.stderr)
    return ok


def _parse_logging_read_args(command: list[str]) -> tuple[str, str, int]:
    """Parse gcloud logging read arguments safely for legacy test hooks."""
    log_filter = command[3] if len(command) > 3 else ""
    project = ""
    limit = PROFILE.default_log_limit
    for idx, token in enumerate(command):
        if token == "--project" and idx + 1 < len(command):
            project = command[idx + 1]
        elif token.startswith("--project="):
            project = token.split("=", 1)[1]
        elif token.startswith("--limit="):
            limit = int(token.split("=", 1)[1])
        elif token == "--limit" and idx + 1 < len(command):
            limit = int(command[idx + 1])
    return project, log_filter, limit


def _gcloud_runner(args: list[str]) -> subprocess.CompletedProcess[str]:
    command = list(args)
    if _run_gcloud_logging is not _DEFAULT_RUN_GCLOUD_LOGGING and command[1:3] == ["logging", "read"]:
        project, log_filter, limit = _parse_logging_read_args(command)
        entries = _run_gcloud_logging(project, log_filter, limit)
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(entries), stderr="")
    return _run_gcloud(command)


_DEFAULT_LOAD_SERVICES = _load_services
_DEFAULT_RUN_GCLOUD_LOGGING = _run_gcloud_logging


def main() -> int:
    if _load_services is _DEFAULT_LOAD_SERVICES:
        options = shared.GuardOptions()
    else:
        options = shared.GuardOptions(services=tuple(_load_services()))
    try:
        return shared.run_runtime_guard(
            PROFILE,
            options=options,
            gcloud=_gcloud_runner,
            dedupe=alert_dedupe,
            notifier=_send_telegram,
        )
    except shared.GuardConfigurationError as exc:
        raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    raise SystemExit(main())
