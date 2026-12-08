"""Opt-in, structurally read-only LongBridge OAuth 2.0 client and GCS token store."""

from __future__ import annotations

import argparse
import base64
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
import secrets
import sys
import time
from typing import Any
from urllib.parse import urlencode, urlsplit

AUTH_MODE_ENV = "LONGBRIDGE_AUTH_MODE"
CLIENT_ID_ENV = "LONGBRIDGE_OAUTH_CLIENT_ID"
CLIENT_SECRET_ENV = "LONGBRIDGE_OAUTH_CLIENT_SECRET"
TOKEN_GCS_URI_ENV = "LONGBRIDGE_OAUTH_TOKEN_GCS_URI"
BASE_URL_ENV = "LONGBRIDGE_OAUTH_BASE_URL"
REFRESH_MARGIN_ENV = "LONGBRIDGE_OAUTH_REFRESH_MARGIN_SECONDS"

DEFAULT_BASE_URL = "https://openapi.longbridge.com"
ALLOWED_BASE_URLS = frozenset({DEFAULT_BASE_URL, "https://openapi.longbridge.cn"})
DEFAULT_REFRESH_MARGIN_SECONDS = 300
MAX_TOKEN_BYTES = 16 * 1024
HTTP_TIMEOUT_SECONDS = 15

CONFIG_INVALID = "longbridge_oauth_config_invalid"
READONLY_ONLY = "longbridge_oauth_readonly_only"
STORE_UNAVAILABLE = "longbridge_oauth_store_unavailable"
REAUTH_REQUIRED = "longbridge_oauth_reauth_required"
CONCURRENCY_CONFLICT = "longbridge_oauth_concurrency_conflict"
UPSTREAM_ERROR = "longbridge_oauth_upstream_error"
SCOPE_NOT_AUTHORIZED = "longbridge_oauth_scope_not_authorized"
CASHFLOW_TRUNCATED = "longbridge_cashflow_truncated"
REASON_CODES = frozenset(
    {
        CONFIG_INVALID,
        READONLY_ONLY,
        STORE_UNAVAILABLE,
        REAUTH_REQUIRED,
        CONCURRENCY_CONFLICT,
        UPSTREAM_ERROR,
        SCOPE_NOT_AUTHORIZED,
        CASHFLOW_TRUNCATED,
    }
)
_REAUTH_OAUTH_ERRORS = frozenset({"invalid_grant", "invalid_token", "unauthorized_client"})
_REAUTH_API_CODES = frozenset({401001, 401003})
_SCOPE_NOT_AUTHORIZED_API_CODES = frozenset({403308})
_GCS_PREFIX = "gs:" + "//"


class LongBridgeOAuthError(RuntimeError):
    """Sanitized OAuth error carrying only a closed reason code (never secrets)."""

    def __init__(self, reason_code: str) -> None:
        if reason_code not in REASON_CODES:
            raise ValueError(f"Unsupported OAuth reason code: {reason_code!r}")
        self.reason_code = reason_code
        super().__init__(reason_code)


class _GcsPreconditionConflict(Exception):
    """Internal signal for GCS HTTP 412 optimistic-lock conflict."""


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _strict_non_empty(value: object) -> str:
    if not isinstance(value, str) or not value or any(ch.isspace() for ch in value):
        raise LongBridgeOAuthError(CONFIG_INVALID)
    return value


def _validate_base_url(raw: str | None) -> str:
    url = (DEFAULT_BASE_URL if raw is None or raw == "" else raw).rstrip("/")
    if url not in ALLOWED_BASE_URLS:
        raise LongBridgeOAuthError(CONFIG_INVALID)
    return url


def parse_gcs_uri(uri: str | None) -> tuple[str, str]:
    if not isinstance(uri, str) or not uri.startswith(_GCS_PREFIX):
        raise LongBridgeOAuthError(CONFIG_INVALID)
    parsed = urlsplit(uri)
    obj = parsed.path.lstrip("/")
    if (
        parsed.scheme != "gs"
        or not parsed.netloc
        or not obj
        or parsed.query
        or parsed.fragment
        or ".." in obj.split("/")
        or any(ch.isspace() for ch in uri)
    ):
        raise LongBridgeOAuthError(CONFIG_INVALID)
    return parsed.netloc, obj


def resolve_longbridge_auth_mode(env_reader: Callable[..., str | None] = os.getenv) -> str:
    raw = env_reader(AUTH_MODE_ENV, None)
    if raw is None or raw == "" or raw == "legacy":
        return "legacy"
    if raw == "oauth2":
        return "oauth2"
    raise LongBridgeOAuthError(CONFIG_INVALID)


@dataclass(frozen=True)
class LongBridgeOAuthConfig:
    client_id: str
    token_gcs_uri: str
    client_secret: str | None = None
    base_url: str = DEFAULT_BASE_URL
    refresh_margin_seconds: int = DEFAULT_REFRESH_MARGIN_SECONDS

    def __post_init__(self) -> None:
        _strict_non_empty(self.client_id)
        parse_gcs_uri(self.token_gcs_uri)
        if self.client_secret is not None:
            _strict_non_empty(self.client_secret)
        object.__setattr__(self, "base_url", _validate_base_url(self.base_url))
        if not _is_int(self.refresh_margin_seconds) or not (30 <= self.refresh_margin_seconds <= 86400):
            raise LongBridgeOAuthError(CONFIG_INVALID)

    @classmethod
    def from_env(cls, env_reader: Callable[..., str | None] = os.getenv) -> LongBridgeOAuthConfig:
        raw_secret = env_reader(CLIENT_SECRET_ENV, None)
        secret = None if raw_secret in (None, "") else raw_secret
        raw_margin = env_reader(REFRESH_MARGIN_ENV, None)
        if raw_margin in (None, ""):
            margin = DEFAULT_REFRESH_MARGIN_SECONDS
        else:
            try:
                margin = int(str(raw_margin))
            except ValueError as exc:
                raise LongBridgeOAuthError(CONFIG_INVALID) from exc
        return cls(
            client_id=str(env_reader(CLIENT_ID_ENV, "") or ""),
            token_gcs_uri=str(env_reader(TOKEN_GCS_URI_ENV, "") or ""),
            client_secret=secret,
            base_url=str(env_reader(BASE_URL_ENV, "") or ""),
            refresh_margin_seconds=margin,
        )


@dataclass(frozen=True)
class OAuthTokenRecord:
    access_token: str
    refresh_token: str
    expires_at: int
    token_type: str = "Bearer"
    scope: str | None = None
    updated_at: str | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.access_token, str)
            or not self.access_token.strip()
            or not isinstance(self.refresh_token, str)
            or not self.refresh_token.strip()
            or not _is_int(self.expires_at)
            or self.expires_at <= 0
            or not isinstance(self.token_type, str)
            or not self.token_type.strip()
        ):
            raise LongBridgeOAuthError(STORE_UNAVAILABLE)

    def to_json_bytes(self) -> bytes:
        payload: dict[str, Any] = {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at,
            "token_type": self.token_type,
        }
        if self.scope is not None:
            payload["scope"] = self.scope
        if self.updated_at is not None:
            payload["updated_at"] = self.updated_at
        data = json.dumps(payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("utf-8")
        if len(data) > MAX_TOKEN_BYTES:
            raise LongBridgeOAuthError(STORE_UNAVAILABLE)
        return data

    @classmethod
    def from_json_bytes(cls, raw: bytes) -> OAuthTokenRecord:
        if not isinstance(raw, (bytes, bytearray)) or not raw or len(raw) > MAX_TOKEN_BYTES:
            raise LongBridgeOAuthError(STORE_UNAVAILABLE)
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LongBridgeOAuthError(STORE_UNAVAILABLE) from exc
        if not isinstance(obj, Mapping):
            raise LongBridgeOAuthError(STORE_UNAVAILABLE)
        return cls(
            access_token=obj.get("access_token"),  # type: ignore[arg-type]
            refresh_token=obj.get("refresh_token"),  # type: ignore[arg-type]
            expires_at=obj.get("expires_at"),  # type: ignore[arg-type]
            token_type=obj.get("token_type", "Bearer"),  # type: ignore[arg-type]
            scope=obj.get("scope") if isinstance(obj.get("scope"), str) else None,
            updated_at=obj.get("updated_at") if isinstance(obj.get("updated_at"), str) else None,
        )


_STATUS_EXCEPTION_NAMES = {404: "NotFound", 412: "PreconditionFailed"}


def _is_http_status(exc: Exception, status: int) -> bool:
    expected_name = _STATUS_EXCEPTION_NAMES.get(status)
    return getattr(exc, "code", None) == status or (expected_name is not None and type(exc).__name__ == expected_name)


class GcsOAuthTokenStore:
    """Private GCS JSON token store using ``if_generation_match`` optimistic locking."""

    def __init__(self, gcs_uri: str, *, client_factory: Callable[[], Any] | None = None) -> None:
        self._bucket_name, self._object_name = parse_gcs_uri(gcs_uri)
        self._client_factory = client_factory

    def _blob(self) -> Any:
        if self._client_factory is not None:
            client = self._client_factory()
        else:
            from google.cloud import storage

            client = storage.Client()
        return client.bucket(self._bucket_name).blob(self._object_name)

    def load(self) -> tuple[OAuthTokenRecord, int]:
        try:
            blob = self._blob()
            blob.reload()
            gen = blob.generation
            if not _is_int(gen) or gen <= 0:
                raise LongBridgeOAuthError(STORE_UNAVAILABLE)
            raw = blob.download_as_bytes(if_generation_match=gen)
        except LongBridgeOAuthError:
            raise
        except Exception as exc:
            if _is_http_status(exc, 404):
                raise LongBridgeOAuthError(REAUTH_REQUIRED) from None
            raise LongBridgeOAuthError(STORE_UNAVAILABLE) from None
        return OAuthTokenRecord.from_json_bytes(raw), int(gen)

    def save_optimistic(self, record: OAuthTokenRecord, *, if_generation_match: int | None) -> int:
        payload = record.to_json_bytes()
        try:
            blob = self._blob()
            blob.upload_from_string(
                payload, content_type="application/json", if_generation_match=if_generation_match
            )
            gen = getattr(blob, "generation", None)
            if not _is_int(gen) or gen <= 0:
                blob.reload()
                gen = blob.generation
            if not _is_int(gen) or gen <= 0:
                raise LongBridgeOAuthError(STORE_UNAVAILABLE)
            return int(gen)
        except LongBridgeOAuthError:
            raise
        except Exception as exc:
            if _is_http_status(exc, 412):
                raise _GcsPreconditionConflict() from None
            raise LongBridgeOAuthError(STORE_UNAVAILABLE) from None


def _default_http_session() -> Any:
    import requests

    return requests


def _parse_token_response(resp: Any, *, now_ts: int, fallback_refresh_token: str | None) -> OAuthTokenRecord:
    status = getattr(resp, "status_code", 0)
    try:
        body = resp.json()
    except Exception:
        body = {}
    if not isinstance(body, Mapping):
        body = {}
    err_code = str(body.get("error") or "").strip().lower()
    if err_code in ("invalid_client", "invalid_request", "invalid_scope"):
        raise LongBridgeOAuthError(CONFIG_INVALID)
    if status == 401 or err_code in _REAUTH_OAUTH_ERRORS:
        raise LongBridgeOAuthError(REAUTH_REQUIRED)
    if status == 400:
        raise LongBridgeOAuthError(REAUTH_REQUIRED)
    if status != 200:
        raise LongBridgeOAuthError(UPSTREAM_ERROR)
    access_token = body.get("access_token")
    refresh_token = body.get("refresh_token") or fallback_refresh_token
    expires_in = body.get("expires_in")
    raw_exp = body.get("expires_at")
    if _is_int(expires_in) and expires_in > 0:
        expires_at = now_ts + int(expires_in)
    elif _is_int(raw_exp) and raw_exp > 0:
        expires_at = int(raw_exp)
    else:
        raise LongBridgeOAuthError(UPSTREAM_ERROR)
    if not isinstance(access_token, str) or not access_token.strip() or not isinstance(refresh_token, str) or not refresh_token.strip():
        raise LongBridgeOAuthError(UPSTREAM_ERROR)
    return OAuthTokenRecord(
        access_token=access_token.strip(),
        refresh_token=refresh_token.strip(),
        expires_at=expires_at,
        token_type=str(body.get("token_type") or "Bearer"),
        scope=body.get("scope") if isinstance(body.get("scope"), str) else None,
        updated_at=datetime.fromtimestamp(now_ts, timezone.utc).isoformat(),
    )


class OAuthTokenManager:
    """Hydrates, refreshes, and atomically persists LongBridge OAuth 2.0 tokens."""

    def __init__(
        self,
        config: LongBridgeOAuthConfig,
        store: Any,
        *,
        http_client: Any | None = None,
        clock: Callable[[], float] = time.time,
        max_conflict_retries: int = 2,
    ) -> None:
        self._config = config
        self._store = store
        self._http = http_client or _default_http_session()
        self._clock = clock
        self._max_conflict_retries = max_conflict_retries
        self._current_generation: int | None = None

    @property
    def current_generation(self) -> int | None:
        return self._current_generation

    def _is_fresh(self, record: OAuthTokenRecord, now_ts: int) -> bool:
        return record.expires_at - now_ts > self._config.refresh_margin_seconds

    def _refresh_remote(self, refresh_token: str, now_ts: int) -> OAuthTokenRecord:
        form = {"grant_type": "refresh_token", "client_id": self._config.client_id, "refresh_token": refresh_token}
        if self._config.client_secret:
            form["client_secret"] = self._config.client_secret
        try:
            resp = self._http.post(
                f"{self._config.base_url}/oauth2/token",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data=form,
                timeout=HTTP_TIMEOUT_SECONDS,
                allow_redirects=False,
            )
        except Exception:
            raise LongBridgeOAuthError(UPSTREAM_ERROR) from None
        return _parse_token_response(resp, now_ts=now_ts, fallback_refresh_token=refresh_token)

    def get_valid_access_token(
        self, *, force_refresh: bool = False, rejected_access_token: str | None = None
    ) -> tuple[str, int]:
        record, generation = self._store.load()
        now_ts = int(self._clock())
        if not force_refresh and self._is_fresh(record, now_ts):
            self._current_generation = generation
            return record.access_token, generation

        for _ in range(self._max_conflict_retries + 1):
            updated = self._refresh_remote(record.refresh_token, now_ts)
            try:
                new_gen = self._store.save_optimistic(updated, if_generation_match=generation)
                self._current_generation = new_gen
                return updated.access_token, new_gen
            except _GcsPreconditionConflict:
                record, generation = self._store.load()
                now_ts = int(self._clock())
                if self._is_fresh(record, now_ts) and (
                    rejected_access_token is None or record.access_token != rejected_access_token
                ):
                    self._current_generation = generation
                    return record.access_token, generation
        raise LongBridgeOAuthError(CONCURRENCY_CONFLICT)


@dataclass(frozen=True)
class OAuthCashInfo:
    currency: str
    available_cash: str | None
    frozen_cash: str | None
    settling_cash: str | None


@dataclass(frozen=True)
class OAuthAccountBalance:
    currency: str
    total_cash: str | None
    net_assets: str | None
    cash_infos: tuple[OAuthCashInfo, ...]
    max_finance_amount: str | None = None
    remaining_finance_amount: str | None = None
    init_margin: str | None = None
    maintenance_margin: str | None = None
    margin_call: str | None = None
    buy_power: str | None = None
    risk_level: str | None = None


@dataclass(frozen=True)
class OAuthStockPosition:
    symbol: str
    currency: str
    quantity: str | None


@dataclass(frozen=True)
class OAuthStockPositionChannel:
    account_channel: str
    positions: tuple[OAuthStockPosition, ...]


@dataclass(frozen=True)
class OAuthStockPositionsResponse:
    channels: tuple[OAuthStockPositionChannel, ...]


@dataclass(frozen=True)
class OAuthOrder:
    order_id: str
    status: str
    symbol: str
    currency: str
    side: str
    order_type: str
    quantity: str | None
    executed_quantity: str | None
    submitted_at: str
    updated_at: str


@dataclass(frozen=True)
class OAuthExecution:
    order_id: str
    trade_id: str
    symbol: str
    trade_done_at: datetime
    quantity: str | None
    price: str | None
    side: str = ""
    currency: str = ""


def _opt_str(mapping: Mapping[str, Any], key: str) -> str | None:
    val = mapping.get(key)
    if val is None or isinstance(val, bool):
        return None
    text = str(val).strip()
    return text or None


def _normalize_rest_status(raw: object) -> str:
    text = str(raw or "").strip()
    return text[:-6] if len(text) > 6 and text.lower().endswith("status") else text


def _parse_utc_datetime(raw: object) -> datetime:
    if isinstance(raw, datetime) and raw.utcoffset() is not None:
        return raw.astimezone(timezone.utc)
    text = str(raw or "").strip()
    if not text:
        raise LongBridgeOAuthError(UPSTREAM_ERROR)
    try:
        return datetime.fromtimestamp(int(text), timezone.utc)
    except ValueError:
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise LongBridgeOAuthError(UPSTREAM_ERROR) from exc
        if dt.utcoffset() is None:
            raise LongBridgeOAuthError(UPSTREAM_ERROR) from None
        return dt.astimezone(timezone.utc)


def _format_optional_ts(raw: object) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        return datetime.fromtimestamp(int(text), timezone.utc).isoformat()
    except ValueError:
        return text


class OAuth2ReadOnlyTradeContext:
    """Structurally read-only LongBridge OpenAPI client (zero write methods)."""

    def __init__(
        self,
        token_manager: OAuthTokenManager,
        *,
        base_url: str = DEFAULT_BASE_URL,
        http_client: Any | None = None,
        pinned_access_token: str | None = None,
    ) -> None:
        self._tokens = token_manager
        self._base_url = _validate_base_url(base_url)
        self._http = http_client or _default_http_session()
        self._pinned_access_token = pinned_access_token

    def _get_json(self, path: str, params: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
        token = self._pinned_access_token or self._tokens.get_valid_access_token()[0]
        allow_retry = self._pinned_access_token is None
        for attempt in range(2):
            try:
                resp = self._http.get(
                    f"{self._base_url}{path}",
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"},
                    params=params or None,
                    timeout=HTTP_TIMEOUT_SECONDS,
                    allow_redirects=False,
                )
            except Exception:
                raise LongBridgeOAuthError(UPSTREAM_ERROR) from None
            status = getattr(resp, "status_code", 0)
            try:
                payload = resp.json()
            except Exception:
                payload = {}
            api_code = payload.get("code") if isinstance(payload, Mapping) else None
            auth_expired = status == 401 or api_code in _REAUTH_API_CODES
            if auth_expired:
                if allow_retry and attempt == 0:
                    token, _ = self._tokens.get_valid_access_token(force_refresh=True, rejected_access_token=token)
                    continue
                raise LongBridgeOAuthError(REAUTH_REQUIRED)
            if status == 403 and api_code in _SCOPE_NOT_AUTHORIZED_API_CODES:
                raise LongBridgeOAuthError(SCOPE_NOT_AUTHORIZED)
            if status != 200 or not isinstance(payload, Mapping) or api_code != 0:
                raise LongBridgeOAuthError(UPSTREAM_ERROR)
            data = payload.get("data")
            if not isinstance(data, Mapping):
                raise LongBridgeOAuthError(UPSTREAM_ERROR)
            return data
        raise LongBridgeOAuthError(REAUTH_REQUIRED)

    def account_balance(self) -> tuple[OAuthAccountBalance, ...]:
        data = self._get_json("/v1/asset/account")
        rows = data.get("list")
        if not isinstance(rows, list):
            raise LongBridgeOAuthError(UPSTREAM_ERROR)
        result: list[OAuthAccountBalance] = []
        for item in rows:
            if not isinstance(item, Mapping):
                raise LongBridgeOAuthError(UPSTREAM_ERROR)
            raw_cash = item.get("cash_infos")
            if not isinstance(raw_cash, list):
                raise LongBridgeOAuthError(UPSTREAM_ERROR)
            cash_infos = tuple(
                OAuthCashInfo(
                    currency=str(c.get("currency") or ""),
                    available_cash=_opt_str(c, "available_cash"),
                    frozen_cash=_opt_str(c, "frozen_cash"),
                    settling_cash=_opt_str(c, "settling_cash"),
                )
                for c in raw_cash
                if isinstance(c, Mapping)
            )
            result.append(
                OAuthAccountBalance(
                    currency=str(item.get("currency") or ""),
                    total_cash=_opt_str(item, "total_cash"),
                    net_assets=_opt_str(item, "net_assets"),
                    cash_infos=cash_infos,
                    max_finance_amount=_opt_str(item, "max_finance_amount"),
                    remaining_finance_amount=_opt_str(item, "remaining_finance_amount"),
                    init_margin=_opt_str(item, "init_margin"),
                    maintenance_margin=_opt_str(item, "maintenance_margin"),
                    margin_call=_opt_str(item, "margin_call"),
                    buy_power=_opt_str(item, "buy_power"),
                    risk_level=_opt_str(item, "risk_level"),
                )
            )
        return tuple(result)

    def stock_positions(self) -> OAuthStockPositionsResponse:
        data = self._get_json("/v1/asset/stock")
        rows = data.get("list")
        if not isinstance(rows, list):
            raise LongBridgeOAuthError(UPSTREAM_ERROR)
        channels: list[OAuthStockPositionChannel] = []
        for item in rows:
            if not isinstance(item, Mapping) or not isinstance(item.get("stock_info"), list):
                raise LongBridgeOAuthError(UPSTREAM_ERROR)
            positions = tuple(
                OAuthStockPosition(
                    symbol=str(p.get("symbol") or ""),
                    currency=str(p.get("currency") or ""),
                    quantity=_opt_str(p, "quantity"),
                )
                for p in item["stock_info"]
                if isinstance(p, Mapping)
            )
            channels.append(
                OAuthStockPositionChannel(account_channel=str(item.get("account_channel") or ""), positions=positions)
            )
        return OAuthStockPositionsResponse(channels=tuple(channels))

    def cash_flow(
        self,
        *,
        start_time: int,
        end_time: int,
        size: int = 100,
        max_pages: int = 50,
    ) -> tuple[dict[str, Any], ...]:
        """Read-only GET /v1/asset/cashflow over [start_time, end_time] epoch seconds.

        Paginates until an empty or absent ``list`` page confirms exhaustion (avoiding
        assumptions about server-side page-size caps), and raises
        LongBridgeOAuthError("longbridge_cashflow_truncated") if max_pages non-empty
        pages are exhausted without reaching an empty page.
        """
        if end_time < start_time:
            raise ValueError("end_time must be >= start_time")
        clamped_size = max(1, min(int(size), 1000))
        clamped_pages = max(1, min(int(max_pages), 50))
        collected: list[dict[str, Any]] = []
        prev_page_rows: list[dict[str, Any]] | None = None
        for page in range(1, clamped_pages + 1):
            data = self._get_json(
                "/v1/asset/cashflow",
                {
                    "start_time": int(start_time),
                    "end_time": int(end_time),
                    "page": page,
                    "size": clamped_size,
                },
            )
            rows = data.get("list")
            if rows is None:
                return tuple(collected)
            if not isinstance(rows, list):
                raise LongBridgeOAuthError(UPSTREAM_ERROR)
            if not rows:
                return tuple(collected)
            page_rows: list[dict[str, Any]] = []
            for item in rows:
                if not isinstance(item, Mapping):
                    raise LongBridgeOAuthError(UPSTREAM_ERROR)
                page_rows.append(dict(item))
            if prev_page_rows is not None and page_rows == prev_page_rows:
                # Live LongBridge /v1/asset/cashflow ignores page/size when all rows fit in one
                # response and repeats page 1 verbatim on page 2. Stop without duplicating rows,
                # while still failing closed if the response hits LongPort's 10,000-row ceiling.
                if len(page_rows) >= 10000:
                    raise LongBridgeOAuthError(CASHFLOW_TRUNCATED)
                return tuple(collected)
            collected.extend(page_rows)
            prev_page_rows = page_rows
        raise LongBridgeOAuthError(CASHFLOW_TRUNCATED)

    def history_orders(self, *, start_at: datetime, end_at: datetime) -> tuple[OAuthOrder, ...]:
        data = self._get_json(
            "/v1/trade/order/history", {"start_at": int(start_at.timestamp()), "end_at": int(end_at.timestamp())}
        )
        rows = data.get("orders")
        if not isinstance(rows, list):
            raise LongBridgeOAuthError(UPSTREAM_ERROR)
        return tuple(
            OAuthOrder(
                order_id=str(o.get("order_id") or ""),
                status=_normalize_rest_status(o.get("status")),
                symbol=str(o.get("symbol") or ""),
                currency=str(o.get("currency") or ""),
                side=str(o.get("side") or ""),
                order_type=str(o.get("order_type") or ""),
                quantity=_opt_str(o, "quantity"),
                executed_quantity=_opt_str(o, "executed_quantity"),
                submitted_at=_format_optional_ts(o.get("submitted_at")),
                updated_at=_format_optional_ts(o.get("updated_at")),
            )
            for o in rows
            if isinstance(o, Mapping)
        )

    def _parse_executions(self, data: Mapping[str, Any]) -> tuple[OAuthExecution, ...]:
        rows = data.get("trades")
        if not isinstance(rows, list):
            raise LongBridgeOAuthError(UPSTREAM_ERROR)
        return tuple(
            OAuthExecution(
                order_id=str(t.get("order_id") or ""),
                trade_id=str(t.get("trade_id") or ""),
                symbol=str(t.get("symbol") or ""),
                trade_done_at=_parse_utc_datetime(t.get("trade_done_at")),
                quantity=_opt_str(t, "quantity"),
                price=_opt_str(t, "price"),
                side=str(t.get("side") or ""),
                currency=str(t.get("currency") or ""),
            )
            for t in rows
            if isinstance(t, Mapping)
        )

    def history_executions(self, *, start_at: datetime, end_at: datetime) -> tuple[OAuthExecution, ...]:
        return self._parse_executions(
            self._get_json(
                "/v1/trade/execution/history", {"start_at": int(start_at.timestamp()), "end_at": int(end_at.timestamp())}
            )
        )

    def today_executions(self) -> tuple[OAuthExecution, ...]:
        return self._parse_executions(self._get_json("/v1/trade/execution/today"))


def build_pkce_auth_url(
    *, client_id: str, redirect_uri: str, scope: str = "account.read", base_url: str = DEFAULT_BASE_URL
) -> dict[str, str]:
    cid = _strict_non_empty(client_id)
    ruri = _strict_non_empty(redirect_uri)
    url = _validate_base_url(base_url)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    state = secrets.token_urlsafe(24)
    query = urlencode(
        {
            "response_type": "code",
            "client_id": cid,
            "redirect_uri": ruri,
            "scope": scope,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    return {"authorize_url": f"{url}/oauth2/authorize?{query}", "state": state, "code_verifier": verifier}


def bootstrap_oauth_token_to_gcs(
    *,
    client_id: str,
    redirect_uri: str,
    code: str,
    code_verifier: str,
    token_gcs_uri: str,
    client_secret: str | None = None,
    base_url: str = DEFAULT_BASE_URL,
    if_generation_match: int | None = None,
    http_client: Any | None = None,
    store: Any | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Validate all inputs before exchanging a one-time auth code and saving to GCS."""
    cid = _strict_non_empty(client_id)
    ruri = _strict_non_empty(redirect_uri)
    auth_code = _strict_non_empty(code)
    verifier = _strict_non_empty(code_verifier)
    url = _validate_base_url(base_url)
    parse_gcs_uri(token_gcs_uri)
    if client_secret is not None:
        _strict_non_empty(client_secret)
    if if_generation_match is not None and (not _is_int(if_generation_match) or if_generation_match < 0):
        raise LongBridgeOAuthError(CONFIG_INVALID)

    target_store = store or GcsOAuthTokenStore(token_gcs_uri)
    form = {
        "grant_type": "authorization_code",
        "client_id": cid,
        "redirect_uri": ruri,
        "code": auth_code,
        "code_verifier": verifier,
    }
    if client_secret:
        form["client_secret"] = client_secret
    http = http_client or _default_http_session()
    try:
        resp = http.post(
            f"{url}/oauth2/token",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data=form,
            timeout=HTTP_TIMEOUT_SECONDS,
            allow_redirects=False,
        )
    except Exception:
        raise LongBridgeOAuthError(UPSTREAM_ERROR) from None
    record = _parse_token_response(resp, now_ts=int(clock()), fallback_refresh_token=None)
    try:
        gen = target_store.save_optimistic(record, if_generation_match=if_generation_match)
    except _GcsPreconditionConflict:
        raise LongBridgeOAuthError(CONCURRENCY_CONFLICT) from None
    return {
        "ok": True,
        "token_gcs_uri": token_gcs_uri,
        "generation": gen,
        "expires_at": record.expires_at,
        "has_refresh_token": True,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LongBridge OAuth 2.0 read-only bootstrap CLI")
    sub = parser.add_subparsers(dest="command", required=True)
    p_url = sub.add_parser("auth-url")
    p_url.add_argument("--client-id", required=True)
    p_url.add_argument("--redirect-uri", required=True)
    p_url.add_argument("--scope", default="account.read")
    p_url.add_argument("--base-url", default=DEFAULT_BASE_URL)
    p_boot = sub.add_parser("bootstrap")
    p_boot.add_argument("--client-id", required=True)
    p_boot.add_argument("--redirect-uri", required=True)
    p_boot.add_argument("--code", required=True)
    p_boot.add_argument("--code-verifier", required=True)
    p_boot.add_argument("--token-gcs-uri", required=True)
    p_boot.add_argument("--client-secret-env", default=None)
    p_boot.add_argument("--base-url", default=DEFAULT_BASE_URL)
    p_boot.add_argument("--if-generation-match", type=int, default=None)
    args = parser.parse_args(argv)
    try:
        if args.command == "auth-url":
            out = build_pkce_auth_url(
                client_id=args.client_id, redirect_uri=args.redirect_uri, scope=args.scope, base_url=args.base_url
            )
        else:
            secret: str | None = None
            if args.client_secret_env:
                raw_secret = os.getenv(args.client_secret_env)
                if not raw_secret:
                    raise LongBridgeOAuthError(CONFIG_INVALID)
                secret = raw_secret
            out = bootstrap_oauth_token_to_gcs(
                client_id=args.client_id,
                redirect_uri=args.redirect_uri,
                code=args.code,
                code_verifier=args.code_verifier,
                token_gcs_uri=args.token_gcs_uri,
                client_secret=secret,
                base_url=args.base_url,
                if_generation_match=args.if_generation_match,
            )
    except LongBridgeOAuthError as exc:
        print(json.dumps({"ok": False, "reason_code": exc.reason_code}, ensure_ascii=True), file=sys.stderr)
        return 1
    print(json.dumps(out, ensure_ascii=True, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
