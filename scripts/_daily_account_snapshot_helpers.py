#!/usr/bin/env python3
"""Storage, validation, freshness and publish helpers for the daily snapshot CLI.

Everything here is a pure data-processing, formatting or transport helper moved
verbatim from ``record_daily_account_snapshot.py``. The CLI module keeps the
orchestration, Scheduler control, OAuth2/independent-read path and ``main``, and
re-exports every symbol below so existing imports and monkeypatches keep working.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

from longbridge_platform.application.daily_account_history import (
    HISTORY_SCHEMA,
    OBSERVATION_WINDOW,
    SNAPSHOT_SCHEMA,
    VALID_SOURCE_KINDS,
    _BALANCE_FIELDS,
    _BINDING_ID,
    _CASH_FIELDS,
    _CURRENCY,
    _DECIMAL_TEXT,
    _HISTORY_POSITION_FIELDS,
    _Rejected,
    _history_positions_valid,
)


ACCOUNT_FACTS_SYNC_PATH = "/api/account-facts/sync"


HTTP_TIMEOUT_SECONDS = 20.0
GCS_TIMEOUT_SECONDS = 15.0
MAX_OBJECTS_PER_DAY = 64
MAX_OBJECT_BYTES = 64 * 1024


MAX_QRS_BODY_BYTES = 64 * 1024
MAX_QRS_RESPONSE_BYTES = 64 * 1024


_HTTPS_HOST = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_FILENAME = re.compile(r"^\d{12}Z\.json$")


_SNAPSHOT_DIAGNOSTIC_PHASES = frozenset({
    "config", "scheduler_read", "scheduler_validate", "resume", "resume_readback",
    "before_run", "scheduler_run", "after_run", "before_store_open", "store_open",
    "wait", "list", "read", "validate", "selected", "after_observation", "publish_check", "publish",
})
_SNAPSHOT_DIAGNOSTIC_COUNTERS = (
    "polls", "list_calls", "listed", "metadata_rejected", "candidates", "reads",
    "read_rejected", "read_failed", "object_invalid", "object_truncated",
    "candidate_timeout", "generation_changed", "other_rejected", "validation_rejected", "validated",
)
_SNAPSHOT_REJECTION_COUNTERS = {
    "gcs_read_failed": "read_failed", "gcs_object_invalid": "object_invalid",
    "gcs_object_truncated": "object_truncated", "observation_timeout": "candidate_timeout",
    "generation_changed": "generation_changed",
}


def _snapshot_diagnostic(diagnostics, *, phase=None, counter=None, amount=1):
    # Fixed enums and capped aggregate observations only; never retain provider input.
    if diagnostics is None:
        return
    if phase is not None:
        diagnostics["phase"] = phase if phase in _SNAPSHOT_DIAGNOSTIC_PHASES else "other"
    if counter is not None:
        key = counter if counter in _SNAPSHOT_DIAGNOSTIC_COUNTERS else "other_rejected"
        diagnostics[key] = min(9999, diagnostics.get(key, 0) + amount)


@dataclass(frozen=True)
class _Config:
    project_id: str
    region: str
    service: str
    service_url: str
    prefix: str
    bucket: str
    prefix_path: str
    target_id: str
    expected_scope: str
    source_binding_id: str
    scheduler_job: str
    scheduler_resource: str


def _default_http_get(url: str, **kwargs: Any):
    import requests
    from requests.adapters import HTTPAdapter

    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=0))
    try:
        response = session.get(url, **kwargs)
    except Exception:
        session.close()
        raise
    return _OwnedResponse(response, session)


def _storage_client(store: Any) -> Any:
    client = getattr(store, "client", None)
    if client is None:
        raise _Rejected("gcs_config_invalid")
    return client


def _list_candidates(
    client: Any,
    config: _Config,
    dates: set[Any],
    *,
    deadline: float,
    monotonic: Callable[[], float],
    diagnostics: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    _snapshot_diagnostic(diagnostics, phase="list")
    candidates: list[dict[str, Any]] = []
    for day in sorted(dates):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise _Rejected("observation_timeout")
        prefix = f"{config.prefix_path}/{config.target_id}/{config.source_binding_id}/{day.isoformat()}/"
        _snapshot_diagnostic(diagnostics, counter="list_calls")
        try:
            blobs = client.list_blobs(
                config.bucket,
                prefix=prefix,
                max_results=MAX_OBJECTS_PER_DAY + 1,
                page_size=MAX_OBJECTS_PER_DAY + 1,
                timeout=min(GCS_TIMEOUT_SECONDS, remaining),
                retry=None,
                fields="items(name,generation,size),nextPageToken",
            )
            pages = getattr(blobs, "pages", None)
            if pages is None:
                page = list(blobs)
                has_next_page = False
            else:
                first_page = next(iter(pages), ())
                page = list(first_page)
                has_next_page = bool(getattr(blobs, "next_page_token", None))
        except Exception:
            raise _Rejected("gcs_list_failed") from None
        if monotonic() >= deadline:
            raise _Rejected("observation_timeout")
        _snapshot_diagnostic(diagnostics, counter="listed", amount=len(page))
        if has_next_page or len(page) > MAX_OBJECTS_PER_DAY:
            raise _Rejected("gcs_listing_truncated")
        for blob in page:
            name = getattr(blob, "name", None)
            generation = getattr(blob, "generation", None)
            size = getattr(blob, "size", None)
            if (
                not isinstance(name, str)
                or not name.startswith(prefix)
                or not _FILENAME.fullmatch(name[len(prefix):])
                or isinstance(generation, bool)
                or not str(generation or "").isdigit()
                or isinstance(size, bool)
                or not isinstance(size, int)
                or size < 0
            ):
                _snapshot_diagnostic(diagnostics, counter="metadata_rejected")
                continue
            if size > MAX_OBJECT_BYTES:
                raise _Rejected("gcs_object_too_large")
            candidates.append({"name": name, "generation": int(generation), "size": size})
            _snapshot_diagnostic(diagnostics, counter="candidates")
    if len(candidates) > MAX_OBJECTS_PER_DAY * 2:
        raise _Rejected("gcs_listing_truncated")
    return candidates


def _list_archive_inspection_candidates(
    client: Any,
    config: _Config,
    dates: set[Any],
    *,
    deadline: float,
    monotonic: Callable[[], float],
) -> list[dict[str, Any]]:
    """List only bounded SG/date objects, including prior binding folders."""
    target_prefix = f"{config.prefix_path}/{config.target_id}/"
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise _Rejected("inspection_timeout")
    try:
        iterator = client.list_blobs(
            config.bucket,
            prefix=target_prefix,
            delimiter="/",
            max_results=MAX_OBJECTS_PER_DAY + 1,
            page_size=MAX_OBJECTS_PER_DAY + 1,
            timeout=min(GCS_TIMEOUT_SECONDS, remaining),
            retry=None,
            fields="items(name,generation,size),prefixes,nextPageToken",
        )
        page = next(iter(iterator.pages), ())
        binding_prefixes = set(getattr(page, "prefixes", ()) or ())
        binding_prefixes.update(getattr(iterator, "prefixes", ()) or ())
        has_next_page = bool(getattr(iterator, "next_page_token", None))
    except Exception:
        raise _Rejected("gcs_list_failed") from None
    if monotonic() >= deadline:
        raise _Rejected("inspection_timeout")
    if has_next_page or len(binding_prefixes) > MAX_OBJECTS_PER_DAY:
        raise _Rejected("gcs_listing_truncated")

    bindings = []
    for binding_prefix in binding_prefixes:
        if not isinstance(binding_prefix, str) or not binding_prefix.startswith(target_prefix):
            continue
        binding_id = binding_prefix[len(target_prefix) :].rstrip("/")
        if _BINDING_ID.fullmatch(binding_id) and binding_prefix == f"{target_prefix}{binding_id}/":
            bindings.append(binding_id)

    candidates: list[dict[str, Any]] = []
    for day in sorted(dates):
        day_candidates: list[dict[str, Any]] = []
        for binding_id in bindings:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise _Rejected("inspection_timeout")
            prefix = f"{target_prefix}{binding_id}/{day.isoformat()}/"
            try:
                iterator = client.list_blobs(
                    config.bucket,
                    prefix=prefix,
                    max_results=MAX_OBJECTS_PER_DAY + 1,
                    page_size=MAX_OBJECTS_PER_DAY + 1,
                    timeout=min(GCS_TIMEOUT_SECONDS, remaining),
                    retry=None,
                    fields="items(name,generation,size),nextPageToken",
                )
                page = list(next(iter(iterator.pages), ()))
                has_next_page = bool(getattr(iterator, "next_page_token", None))
            except Exception:
                raise _Rejected("gcs_list_failed") from None
            if monotonic() >= deadline:
                raise _Rejected("inspection_timeout")
            if has_next_page or len(page) > MAX_OBJECTS_PER_DAY:
                raise _Rejected("gcs_listing_truncated")
            for blob in page:
                name = getattr(blob, "name", None)
                generation = getattr(blob, "generation", None)
                size = getattr(blob, "size", None)
                if (
                    not isinstance(name, str)
                    or not name.startswith(prefix)
                    or not _FILENAME.fullmatch(name[len(prefix) :])
                    or isinstance(generation, bool)
                    or not str(generation or "").isdigit()
                    or isinstance(size, bool)
                    or not isinstance(size, int)
                    or size < 0
                ):
                    continue
                if size > MAX_OBJECT_BYTES:
                    raise _Rejected("gcs_object_too_large")
                day_candidates.append(
                    {"name": name, "generation": int(generation), "size": size}
                )
                if len(day_candidates) > MAX_OBJECTS_PER_DAY:
                    raise _Rejected("gcs_listing_truncated")
        candidates.extend(day_candidates)
    return candidates


def _read_candidate(
    client: Any,
    config: _Config,
    candidate: Mapping[str, Any],
    *,
    deadline: float,
    monotonic: Callable[[], float],
) -> tuple[dict[str, Any], bytes]:
    blob = client.bucket(config.bucket).blob(candidate["name"], generation=candidate["generation"])
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise _Rejected("observation_timeout")
    try:
        raw = blob.download_as_bytes(
            start=0,
            end=MAX_OBJECT_BYTES - 1,
            if_generation_match=candidate["generation"],
            timeout=min(GCS_TIMEOUT_SECONDS, remaining),
            retry=None,
        )
    except Exception as exc:
        text = str(exc).lower()
        if "generation" in text or "precondition" in text or "conditionnotmet" in text:
            raise _Rejected("generation_changed") from None
        raise _Rejected("gcs_read_failed") from None
    if monotonic() >= deadline:
        raise _Rejected("observation_timeout")
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_OBJECT_BYTES or len(raw) != candidate["size"]:
        raise _Rejected("gcs_object_truncated")
    try:
        payload = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError):
        raise _Rejected("gcs_object_invalid") from None
    if not isinstance(payload, dict):
        raise _Rejected("gcs_object_invalid")
    return payload, bytes(raw)


def _validate_history_object(
    payload: Mapping[str, Any],
    config: _Config,
    candidate: Mapping[str, Any],
    triggered_at: datetime,
    now: datetime,
    *,
    require_fresh: bool = True,
) -> dict[str, Any]:
    expected_fields = {
        "schema_version", "snapshot_schema_version", "account_scope", "target_id",
        "source_binding", "observed_started_at", "observed_finished_at", "snapshot_atomic",
        "observation_date", "broker_reported_balances", "cash",
    }
    binding = payload.get("source_binding")
    payload_fields = set(payload)
    if (
        not expected_fields <= payload_fields <= expected_fields | {"financing"} | _HISTORY_POSITION_FIELDS
        or not _history_positions_valid(payload)
        or payload.get("schema_version") != HISTORY_SCHEMA
        or payload.get("snapshot_schema_version") != SNAPSHOT_SCHEMA
        or payload.get("account_scope") != config.expected_scope
        or payload.get("target_id") != config.target_id
        or payload.get("snapshot_atomic") is not False
        or not isinstance(binding, Mapping)
        or not isinstance(binding.get("kind"), str)
        or binding.get("kind") not in VALID_SOURCE_KINDS
        or binding.get("status") != "bound"
        or binding.get("id") != config.source_binding_id
    ):
        raise _Rejected("gcs_object_invalid")
    started = _aware(payload.get("observed_started_at"))
    finished = _aware(payload.get("observed_finished_at"))
    expected_name = (
        f"{config.prefix_path}/{config.target_id}/{config.source_binding_id}/"
        f"{started.date().isoformat()}/{_filename_for(finished)}"
    )
    if (
        started < triggered_at
        or finished < started
        or finished > now
        or payload.get("observation_date") != started.date().isoformat()
        or candidate["name"] != expected_name
        or (require_fresh and not _is_fresh(payload, now))
    ):
        raise _Rejected("gcs_object_invalid")
    balances = _money_rows(payload.get("broker_reported_balances"), _BALANCE_FIELDS)
    cash = _money_rows(payload.get("cash"), _CASH_FIELDS)
    if "financing" in payload:
        from longbridge_platform.application.account_financing import FinancingPayloadError, validate_financing_payload

        try:
            validate_financing_payload(
                payload.get("financing"),
                balance_currencies={row["currency"] for row in balances},
            )
        except FinancingPayloadError as exc:
            raise _Rejected("gcs_object_invalid") from exc
    return dict(payload)


def _filename_for(finished: datetime) -> str:
    return finished.astimezone(timezone.utc).strftime("%H%M%S%fZ.json")


_MAX_AGE_MINUTES_ENV = "LONGBRIDGE_SNAPSHOT_MAX_AGE_MINUTES"
_MIN_SNAPSHOT_MAX_AGE_MINUTES = 15
_MAX_SNAPSHOT_MAX_AGE_MINUTES = 1440


def _observation_window(env: Mapping[str, str] | None = None) -> timedelta:
    source = os.environ if env is None else env
    raw = str(source.get(_MAX_AGE_MINUTES_ENV, "") or "").strip()
    if not raw:
        return OBSERVATION_WINDOW
    try:
        minutes = int(raw)
    except ValueError:
        return OBSERVATION_WINDOW
    if _MIN_SNAPSHOT_MAX_AGE_MINUTES <= minutes <= _MAX_SNAPSHOT_MAX_AGE_MINUTES:
        return timedelta(minutes=minutes)
    return OBSERVATION_WINDOW


def _is_fresh(record: Mapping[str, Any], now: datetime) -> bool:
    try:
        started = _aware(record.get("observed_started_at"))
    except _Rejected:
        return False
    current = now.astimezone(timezone.utc)
    return started <= current and started >= current - _observation_window()


def _aware(value: object) -> datetime:
    if not isinstance(value, str):
        raise _Rejected("gcs_object_invalid")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise _Rejected("gcs_object_invalid") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise _Rejected("gcs_object_invalid")
    return parsed.astimezone(timezone.utc)


def _money_rows(value: object, fields: tuple[str, ...]) -> list[dict[str, str]]:
    if not isinstance(value, list) or not value:
        raise _Rejected("gcs_object_invalid")
    seen: set[str] = set()
    result: list[dict[str, str]] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise _Rejected("gcs_object_invalid")
        row: dict[str, str] = {}
        for field in fields:
            cell = item.get(field)
            if field == "currency":
                if not isinstance(cell, str) or _CURRENCY.fullmatch(cell) is None or cell in seen:
                    raise _Rejected("gcs_object_invalid")
                seen.add(cell)
            elif (
                isinstance(cell, bool)
                or not isinstance(cell, str)
                or _DECIMAL_TEXT.fullmatch(cell) is None
                or not Decimal(cell).is_finite()
            ):
                raise _Rejected("gcs_object_invalid")
            row[field] = cell
        result.append(row)
    return result


def _account_facts_sync_config(env: Mapping[str, str]) -> tuple[str, str] | None:
    if str(env.get("ACCOUNT_FACTS_SYNC_ENABLED") or "").strip() != "true":
        return None
    url = _account_facts_sync_url(str(env.get("ACCOUNT_FACTS_SYNC_URL") or ""))
    token = str(env.get("ACCOUNT_FACTS_SYNC_TOKEN") or "")
    if not token or token != token.strip():
        raise _Rejected("qrs_config_invalid")
    return url, token


def _account_facts_sync_url(value: str) -> str:
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
    except ValueError:
        raise _Rejected("qrs_config_invalid") from None
    host = parsed.hostname or ""
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or port is not None
        or parsed.query
        or parsed.fragment
        or parsed.path != ACCOUNT_FACTS_SYNC_PATH
        or _HTTPS_HOST.fullmatch(host) is None
    ):
        raise _Rejected("qrs_config_invalid")
    return f"https://{host}{ACCOUNT_FACTS_SYNC_PATH}"


def _publish_account_facts(
    sync_config: tuple[str, str],
    body: bytes,
    record: Mapping[str, Any],
    *,
    http_post: Callable[..., Any],
) -> tuple[str, str]:
    if len(body) > MAX_QRS_BODY_BYTES:
        return "rejected", "qrs_payload_too_large"
    url, token = sync_config
    try:
        response = http_post(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            data=body,
            timeout=HTTP_TIMEOUT_SECONDS,
            allow_redirects=False,
            stream=True,
        )
    except Exception:
        return "unknown", "qrs_request_unknown"
    try:
        status = getattr(response, "status_code", None)
        if not isinstance(status, int):
            return "unknown", "qrs_response_invalid"
        if getattr(response, "is_redirect", False) or 300 <= status < 400:
            return "rejected", "qrs_redirect_rejected"
        if 400 <= status < 500:
            return "rejected", "qrs_http_rejected"
        if status >= 500 or not 200 <= status < 300:
            return "unknown", "qrs_response_unknown"
        try:
            payload = _bounded_response_json(response)
        except _Rejected as rejected:
            return "unknown", rejected.category
        if isinstance(payload, dict) and payload.get("ok") is False:
            return "rejected", "qrs_application_rejected"
        if (
            isinstance(payload, dict)
            and payload.get("ok") is True
            and payload.get("stored") is True
            and payload.get("target_id") == record.get("target_id")
            and payload.get("observation_date") == record.get("observation_date")
            and payload.get("observed_finished_at") == record.get("observed_finished_at")
        ):
            return "published", ""
        return "unknown", "qrs_response_unconfirmed"
    finally:
        _close(response)


def _bounded_response_json(response: Any) -> Any:
    chunks: list[bytes] = []
    total = 0
    iterator = getattr(response, "iter_content", None)
    if callable(iterator):
        try:
            for chunk in iterator(chunk_size=8192):
                if not chunk:
                    continue
                if not isinstance(chunk, bytes):
                    raise _Rejected("qrs_response_invalid")
                total += len(chunk)
                if total > MAX_QRS_RESPONSE_BYTES:
                    raise _Rejected("qrs_response_too_large")
                chunks.append(chunk)
        except _Rejected:
            raise
        except Exception:
            raise _Rejected("qrs_response_invalid") from None
        content = b"".join(chunks)
    else:
        content = getattr(response, "content", b"")
        if not isinstance(content, bytes) or len(content) > MAX_QRS_RESPONSE_BYTES:
            raise _Rejected("qrs_response_too_large")
    try:
        return json.loads(content)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise _Rejected("qrs_response_invalid") from None


def _default_http_post(url: str, **kwargs: Any):
    import requests
    from requests.adapters import HTTPAdapter

    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=0))
    try:
        response = session.post(url, **kwargs)
    except Exception:
        session.close()
        raise
    return _OwnedResponse(response, session)


class _OwnedResponse:
    def __init__(self, response: Any, session: Any) -> None:
        self._response = response
        self._session = session

    def __getattr__(self, name: str) -> Any:
        return getattr(self._response, name)

    def close(self) -> None:
        try:
            self._response.close()
        finally:
            self._session.close()


def _open_store(project_id: str):
    from quant_platform_kit.cloud import get_object_store

    return get_object_store(project_id=project_id)


def _utc_now(reader: Callable[[], datetime]) -> datetime:
    value = reader()
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise _Rejected("clock_invalid")
    return value.astimezone(timezone.utc)


def _close(value: Any) -> None:
    close = getattr(value, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass
