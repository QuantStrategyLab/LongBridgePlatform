#!/usr/bin/env python3
"""Parsing, validation and transport helpers for the daily runtime projection CLI.

Everything here is moved verbatim from ``publish_daily_runtime_projection.py``:
configuration and prefix validation, one-shot serving inspection, bounded GCS
listing/reading/writing, private-result IO, and the QRS sync URL/codec. The CLI
module keeps orchestration, scheduler resolution, OAuth2/live preflight and
``main``, and re-exports every symbol below so existing imports and
monkeypatches keep working. This module never imports the CLI module.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import re
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

from google.api_core.exceptions import Forbidden, GoogleAPICallError, PreconditionFailed

from scripts import execution_report_heartbeat as heartbeat
from scripts.runtime_heartbeat_policy import load_runtime_targets


_BUCKET = re.compile(r"^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$")
_MAX_REPORTS = 20
_LOOKBACK_HOURS = 36.0
_LIST_TIMEOUT_SECONDS = 20.0
_READ_TIMEOUT_SECONDS = 20.0
_MAX_REPORT_BYTES = 1_048_576
_MAX_LIST_BYTES = 262_144
_MAX_LIST_SCAN = 256
_RUNTIME_DAILY_SYNC_PATH = "/api/runtime-daily/sync"
_RUNTIME_DAILY_SYNC_TIMEOUT_SECONDS = 20
_RUNTIME_DAILY_SYNC_MAX_BODY_BYTES = 64 * 1024
_RUNTIME_DAILY_SYNC_MAX_RESPONSE_BYTES = 64 * 1024
_HTTPS_HOST = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_RUNTIME_DAILY_SYNC_TARGET_KEY = "longbridge-quant-paper-service|russell_top50_leader_rotation|paper"


class _Rejected(Exception):
    """The projection was not published. Nothing was written."""


class _KnownFailure(RuntimeError):
    """A safe, fixed diagnostic category for a known failure phase."""

    _CODES = frozenset(
        {"schedule_unavailable", "schedule_unevaluable",
         "storage_write_permission_denied", "write_unknown", "private_result_write_failed",
         "handoff_write_permission_denied", "handoff_write_unknown"}
    )

    def __init__(self, code: str) -> None:
        if code not in self._CODES:
            raise ValueError("invalid diagnostic code")
        self.code = code
        super().__init__(code)


def _prefix(value: str) -> str:
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
    except ValueError as exc:
        raise _Rejected("config_invalid") from exc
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
        or segments[-1] != "runtime_daily"
        or any(segment in {".", ".."} for segment in segments)
    ):
        raise _Rejected("config_invalid")
    return f"gs://{parsed.netloc}/{'/'.join(segments)}"


def _enabled(env: Mapping[str, str]) -> bool:
    return env.get("RUNTIME_DAILY_PROJECTION_ENABLED") == "true"


def _require_config(env: Mapping[str, str]) -> str:
    if env.get("RUNTIME_DAILY_PROJECTION_TARGET_ID") != "paper":
        raise _Rejected("config_invalid")
    if env.get("RUNTIME_HEARTBEAT_ACCOUNT_SCOPE") != "PAPER":
        raise _Rejected("config_invalid")
    return _prefix(str(env.get("RUNTIME_DAILY_PROJECTION_GCS_PREFIX") or ""))


def _positive_int(value: str | None, default: int) -> int:
    if value is None or value == "":
        return default
    try:
        parsed = int(value)
    except ValueError as exc:
        raise _Rejected("config_invalid") from exc
    if parsed < 1:
        raise _Rejected("config_invalid")
    return parsed


def _field(payload: Mapping[str, Any], keys: Sequence[str]) -> str:
    for key in keys:
        value = str(payload.get(key) or "").strip()
        if value:
            return value
    return ""


def _container_env_value(payload: Mapping[str, Any], name: str) -> str | None:
    spec = payload.get("spec")
    template = spec.get("template") if isinstance(spec, dict) else {}
    containers = template.get("spec", {}).get("containers") if isinstance(template, dict) else None
    if not isinstance(containers, list) and isinstance(template, dict):
        containers = template.get("containers")
    for container in containers if isinstance(containers, list) else []:
        if not isinstance(container, dict):
            continue
        for entry in container.get("env") or []:
            if isinstance(entry, dict) and entry.get("name") == name and entry.get("value") is not None:
                return str(entry.get("value"))
    return None


def _explicitly_enabled(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    text = str(value).strip().lower()
    if not text:
        return False
    return text not in {"0", "false", "no", "n", "off"}


def _deployment_enabled(payload: Mapping[str, Any], deployed: Mapping[str, Any]) -> bool:
    seen = False
    enabled = True
    if "runtime_target_enabled" in deployed:
        seen = True
        enabled = enabled and _explicitly_enabled(deployed.get("runtime_target_enabled"))
    env_enabled = _container_env_value(payload, "RUNTIME_TARGET_ENABLED")
    if env_enabled is not None:
        seen = True
        enabled = enabled and _explicitly_enabled(env_enabled)
    return seen and enabled


def _one_shot_report_root(value: str) -> str:
    bases = heartbeat._split_values(value)
    if len(bases) != 1:
        raise _Rejected("one_shot_report_prefix_unavailable")
    base = bases[0].rstrip("/")
    parsed = urlsplit(base)
    segments = parsed.path[1:].split("/") if parsed.path else []
    if (
        parsed.scheme != "gs" or _BUCKET.fullmatch(parsed.netloc or "") is None
        or parsed.username or parsed.password or parsed.query or parsed.fragment
        or parsed.port is not None or any(c in parsed.path for c in "*?[]%")
        or parsed.path.startswith("//")
        or any(segment in {".", "..", ""} for segment in segments)
    ):
        raise _Rejected("one_shot_report_prefix_unavailable")
    return base


def _one_shot_output_prefix(value: str, *, report_root_uri: str | None = None) -> str:
    raw = str(value or "").strip()
    try:
        parsed = urlsplit(raw)
    except ValueError:
        raise _Rejected("one_shot_output_prefix_unavailable") from None
    if any(char in parsed.path for char in "*?[]%"):
        raise _Rejected("one_shot_output_prefix_unavailable")
    try:
        normalized = _prefix(raw)
        report_root = _one_shot_report_root(report_root_uri) if report_root_uri is not None else None
    except _Rejected:
        raise _Rejected("one_shot_output_prefix_unavailable") from None
    if (
        normalized != raw
        or (report_root is not None and urlsplit(normalized).netloc != urlsplit(report_root).netloc)
    ):
        raise _Rejected("one_shot_output_prefix_unavailable")
    return normalized


def _one_shot_serving_deployment(
    service_payload: Mapping[str, Any], *, service: str, project: str | None, region: str,
) -> dict[str, Any]:
    """A staged template is not the effective configuration of the served target."""
    try:
        rows = [row for row in service_payload["status"]["traffic"] if row.get("percent", 0) > 0]
        if len(rows) != 1 or rows[0].get("percent") != 100:
            raise _Rejected("one_shot_serving_unavailable")
        revision_name = rows[0]["revisionName"]
        if not isinstance(revision_name, str) or not re.fullmatch(r"[a-z][a-z0-9-]{1,62}", revision_name):
            raise _Rejected("one_shot_serving_unavailable")
        command = ["gcloud", "run", "revisions", "describe", revision_name,
                   "--region", region, "--format=json"]
        if not project or not region:
            raise _Rejected("one_shot_serving_unavailable")
        command.extend(["--project", project])
        result = heartbeat._run_gcloud(command)
        if result.returncode != 0 or len(result.stdout.encode()) > _MAX_REPORT_BYTES:
            raise _Rejected("one_shot_serving_unavailable")
        revision = json.loads(result.stdout)
        metadata = revision["metadata"]
        ready = [row for row in revision["status"]["conditions"] if row.get("type") == "Ready"]
        containers = revision["spec"]["containers"]
        if (
            metadata.get("name") != revision_name
            or (metadata.get("labels") or {}).get("serving.knative.dev/service") != service
            or len(ready) != 1 or ready[0].get("status") != "True"
            or len(containers) != 1
        ):
            raise _Rejected("one_shot_serving_unavailable")
        report_rows = [
            row for row in containers[0].get("env", [])
            if isinstance(row, dict) and row.get("name") == "EXECUTION_REPORT_GCS_URI"
        ]
        if (
            len(report_rows) != 1 or "valueSource" in report_rows[0]
            or not isinstance(report_rows[0].get("value"), str)
            or not report_rows[0]["value"].strip()
        ):
            raise _Rejected("one_shot_report_prefix_unavailable")
        report_root = _one_shot_report_root(report_rows[0]["value"])
        return {
            "spec": {"template": {"metadata": metadata, "spec": revision["spec"]}},
            "one_shot_report_root_uri": report_root,
        }
    except _Rejected:
        raise
    except Exception:
        raise _Rejected("one_shot_serving_unavailable") from None


def _one_shot_disabled_reason(
    payload: Mapping[str, Any],
    deployed: Mapping[str, Any],
    *,
    declared_runtime_enabled: str,
) -> str:
    values = []
    if "runtime_target_enabled" in deployed:
        values.append(deployed["runtime_target_enabled"])
    env_value = _container_env_value(payload, "RUNTIME_TARGET_ENABLED")
    if env_value is not None:
        values.append(env_value)
    resolved: list[bool] = []
    for value in values:
        if value is True or value == "true":
            resolved.append(True)
        elif value is False or value == "false":
            resolved.append(False)
        else:
            return "runtime_target_enablement_unknown"
    if not resolved:
        return "runtime_target_enablement_unknown"
    if len(set(resolved)) != 1:
        return "runtime_target_enablement_conflict"
    if declared_runtime_enabled not in {"true", "false"}:
        return "runtime_target_enablement_unknown"
    effective = resolved[0]
    if effective != (declared_runtime_enabled == "true"):
        return "runtime_target_enablement_conflict"
    return "runtime_target_enabled_schedule_unverified" if effective else "runtime_target_disabled"


def _deployment_matches_paper(candidate: Mapping[str, Any], deployed: Mapping[str, Any]) -> bool:
    service = str(candidate.get("service") or "").strip()
    return (
        str(candidate.get("account_scope") or "").strip() == "PAPER"
        and _field(deployed, ("account_scope", "account_group", "account_region")) == "PAPER"
        and bool(service)
        and _field(deployed, ("service_name", "service", "cloud_run_service")) == service
    )


def _select_target(env: Mapping[str, str], *, live: bool = False) -> dict[str, Any]:
    try:
        targets = load_runtime_targets(env, include_disabled=True)
    except ValueError as exc:
        raise _Rejected("config_invalid") from exc
    matched = [
        target
        for target in targets
        if str(target.get("account_scope") or "").strip() == (env.get("RUNTIME_HEARTBEAT_ACCOUNT_SCOPE") if live else "PAPER")
    ]
    if len(matched) != 1:
        raise _Rejected("target_not_unique")
    return matched[0]


def _quiet_read(uri: str, *, project: str | None) -> dict[str, Any] | None:
    with contextlib.redirect_stderr(io.StringIO()):
        payload = heartbeat._cat_gcs_json(uri, project=project)
    return payload if isinstance(payload, dict) else None


def _bounded_objects(
    globs: Sequence[str],
    *,
    project: str | None,
    since: dt.datetime,
    limit: int,
    list_objects: Callable[..., list[dict[str, Any]]],
) -> tuple[list[tuple[str, dt.datetime]], list[str]]:
    found: dict[str, tuple[str, dt.datetime]] = {}
    errors: list[str] = []
    unusable = False
    for pattern in globs:
        try:
            entries = list_objects(pattern, project=project)
        except Exception:
            errors.append(f"{pattern}: list_failed")
            continue
        if not isinstance(entries, list):
            errors.append(f"{pattern}: list_failed")
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                unusable = True
                continue
            uri = heartbeat._object_uri(entry)
            updated = heartbeat._object_updated_at(entry)
            if not uri or updated is None:
                unusable = True
                continue
            if updated < since:
                continue
            found[uri] = (uri, updated)
    if unusable:
        errors.append("listing incomplete")
    ordered = sorted(found.values(), key=lambda item: item[1], reverse=True)
    if len(ordered) > limit:
        errors.append("listing truncated")
        ordered = ordered[:limit]
    return ordered, errors


def _gs_object(pattern: str) -> tuple[str, str] | None:
    parsed = urlsplit(pattern)
    if parsed.scheme != "gs" or not parsed.netloc or parsed.path in {"", "/"}:
        return None
    return parsed.netloc, parsed.path.lstrip("/")


def _list_bounded(
    client: Any,
    globs: Sequence[str],
    *,
    since: dt.datetime,
    limit: int,
) -> tuple[list[tuple[str, dt.datetime]], list[str]]:
    found: dict[str, tuple[str, dt.datetime]] = {}
    errors: list[str] = []
    deadline = time.monotonic() + _LIST_TIMEOUT_SECONDS
    scanned = 0
    scanned_bytes = 0
    truncated = False
    for pattern in globs:
        if truncated or scanned >= _MAX_LIST_SCAN or scanned_bytes > _MAX_LIST_BYTES or time.monotonic() > deadline:
            truncated = True
            break
        located = _gs_object(pattern)
        if located is None:
            errors.append("list_failed")
            continue
        bucket_name, match = located
        try:
            iterator = client.list_blobs(
                bucket_name,
                match_glob=match,
                max_results=_MAX_LIST_SCAN + 1,
                page_size=_MAX_LIST_SCAN + 1,
                timeout=_LIST_TIMEOUT_SECONDS,
                retry=None,
                fields="items(name,updated,size),nextPageToken",
            )
        except Exception:
            errors.append("list_failed")
            continue
        incomplete = False
        try:
            for blob in iterator:
                if (
                    time.monotonic() > deadline
                    or scanned >= _MAX_LIST_SCAN
                    or scanned_bytes > _MAX_LIST_BYTES
                ):
                    truncated = True
                    break
                name = str(getattr(blob, "name", "") or "")
                scanned += 1
                scanned_bytes += len(name.encode("utf-8")) + 64
                updated = getattr(blob, "updated", None)
                if not name or not isinstance(updated, dt.datetime):
                    incomplete = True
                    continue
                if updated.tzinfo is None or updated.utcoffset() is None:
                    incomplete = True
                    continue
                updated = updated.astimezone(dt.timezone.utc)
                if updated < since:
                    continue
                found[f"gs://{bucket_name}/{name}"] = (f"gs://{bucket_name}/{name}", updated)
        except Exception:
            errors.append("list_failed")
            continue
        if incomplete:
            errors.append("listing incomplete")
        if truncated:
            break
    ordered = sorted(found.values(), key=lambda item: item[1], reverse=True)
    if truncated or len(ordered) > limit:
        errors.append("listing truncated")
    return ordered[:limit], errors


def _read_bounded(client: Any, uri: str) -> tuple[dict[str, Any] | None, str | None]:
    located = _gs_object(uri)
    if located is None:
        return None, "read_failed"
    bucket_name, name = located
    blob = client.bucket(bucket_name).blob(name)
    try:
        size = getattr(blob, "size", None)
        if isinstance(size, int) and size > _MAX_REPORT_BYTES:
            return None, "read_truncated"
        payload = blob.download_as_bytes(
            start=0,
            end=_MAX_REPORT_BYTES - 1,
            timeout=_READ_TIMEOUT_SECONDS,
            retry=None,
        )
    except Exception:
        return None, "read_failed"
    if not isinstance(payload, (bytes, bytearray)):
        return None, "read_failed"
    if len(payload) > _MAX_REPORT_BYTES:
        return None, "read_truncated"
    if len(payload) == _MAX_REPORT_BYTES and (not isinstance(size, int) or size > len(payload)):
        return None, "read_truncated"
    if isinstance(size, int) and size > len(payload):
        return None, "read_truncated"
    try:
        parsed = json.loads(payload)
    except (UnicodeError, json.JSONDecodeError):
        return None, "read_failed"
    if not isinstance(parsed, dict):
        return None, "read_failed"
    return parsed, None


def _object_uri(
    prefix: str,
    business_date: str,
    observed_at: dt.datetime,
) -> tuple[str, str, str]:
    root = prefix[len("gs://") :]
    bucket, _, base = root.partition("/")
    observation_version = observed_at.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    name = f"{base}/longbridge/paper/{business_date}/{observation_version}.json"
    return bucket, name, f"gs://{bucket}/{name}"


def _upload(
    client: Any,
    prefix: str,
    business_date: str,
    observed_at: dt.datetime,
    body: str,
) -> str:
    bucket_name, object_name, uri = _object_uri(prefix, business_date, observed_at)
    blob = client.bucket(bucket_name).blob(object_name)
    try:
        blob.upload_from_string(
            body,
            content_type="application/json",
            if_generation_match=0,
            timeout=20,
            retry=None,
        )
    except PreconditionFailed:
        return "already_recorded"
    except Forbidden:
        raise _KnownFailure("storage_write_permission_denied") from None
    except GoogleAPICallError:
        raise _KnownFailure("write_unknown") from None
    except Exception:
        raise _KnownFailure("write_unknown") from None
    return uri


def _publish_handoff(
    env: Mapping[str, str],
    client: Any,
    prefix: str,
    business_date: str,
    observed_at: dt.datetime,
    object_uri: str,
) -> str:
    """Create the first immutable-object handoff for the existing daily consumer."""
    if env.get("RUNTIME_DAILY_HANDOFF_ENABLED") != "true":
        return "disabled"
    if dt.date.fromisoformat(business_date).isoformat() != business_date:
        raise _Rejected("handoff_invalid")
    bucket_name, object_name, expected_uri = _object_uri(
        _prefix(prefix), business_date, observed_at
    )
    if object_uri != expected_uri:
        raise _Rejected("handoff_invalid")
    handoff_name = object_name.rsplit("/", 1)[0] + "/handoff.json"
    body = json.dumps({
        "schema_version": "runtime_daily_handoff.v1",
        "business_date": business_date,
        "object_uri": object_uri,
    }, sort_keys=True, separators=(",", ":"))
    try:
        client.bucket(bucket_name).blob(handoff_name).upload_from_string(
            body,
            content_type="application/json",
            if_generation_match=0,
            timeout=20,
            retry=None,
        )
    except PreconditionFailed:
        return "already_recorded"
    except Forbidden:
        raise _KnownFailure("handoff_write_permission_denied") from None
    except Exception:
        # The outcome can be unknown; do not overwrite or retry this day.
        raise _KnownFailure("handoff_write_unknown") from None
    return "recorded"


def _validate_private_result_path(path: str | os.PathLike[str]) -> str:
    """Require a caller-provisioned private directory and an unused filename."""
    destination = os.path.abspath(os.fspath(path))
    parent = os.path.dirname(destination)
    name = os.path.basename(destination)
    if not name or name in {".", ".."}:
        raise _Rejected("private_result_path_invalid")
    try:
        info = os.stat(parent, follow_symlinks=False)
    except OSError:
        raise _Rejected("private_result_path_invalid") from None
    if (
        not os.path.isdir(parent)
        or os.path.islink(parent)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise _Rejected("private_result_path_invalid")
    if os.path.lexists(destination):
        raise _Rejected("private_result_path_exists")
    return destination


def _write_private_result(path: str, result: Mapping[str, Any]) -> None:
    """Create a small private handoff file atomically without overwriting."""
    parent = os.path.dirname(path)
    temporary_path = ""
    try:
        descriptor, temporary_path = tempfile.mkstemp(prefix=".runtime-daily-result-", dir=parent)
        os.fchmod(descriptor, 0o600)
        payload = json.dumps(result, sort_keys=True, separators=(",", ":")).encode("utf-8")
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        # link() is create-only: an existing result is never replaced.
        os.link(temporary_path, path)
        os.unlink(temporary_path)
        temporary_path = ""
        directory_fd = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        if temporary_path:
            with contextlib.suppress(OSError):
                os.unlink(temporary_path)
        raise _KnownFailure("private_result_write_failed") from None


def _runtime_daily_sync_url(value: str) -> str:
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
    except ValueError:
        raise _Rejected("qrs_sync_config_invalid") from None
    host = parsed.hostname or ""
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or port is not None
        or parsed.query
        or parsed.fragment
        or parsed.path != _RUNTIME_DAILY_SYNC_PATH
        or _HTTPS_HOST.fullmatch(host) is None
    ):
        raise _Rejected("qrs_sync_config_invalid")
    return f"https://{host}{_RUNTIME_DAILY_SYNC_PATH}"


def _bounded_sync_json(response: Any) -> Any:
    chunks: list[bytes] = []
    total = 0
    iterator = getattr(response, "iter_content", None)
    if callable(iterator):
        for chunk in iterator(chunk_size=8192):
            if not chunk:
                continue
            if not isinstance(chunk, bytes):
                raise _Rejected("qrs_sync_response_invalid")
            total += len(chunk)
            if total > _RUNTIME_DAILY_SYNC_MAX_RESPONSE_BYTES:
                raise _Rejected("qrs_sync_response_too_large")
            chunks.append(chunk)
        raw = b"".join(chunks)
    else:
        raw = getattr(response, "content", None)
        if not isinstance(raw, bytes) or len(raw) > _RUNTIME_DAILY_SYNC_MAX_RESPONSE_BYTES:
            raise _Rejected("qrs_sync_response_invalid")
    try:
        return json.loads(raw)
    except (UnicodeError, json.JSONDecodeError):
        raise _Rejected("qrs_sync_response_invalid") from None
