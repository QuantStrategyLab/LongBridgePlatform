"""Fail-closed, read-only LongBridge reconciliation evidence."""

from __future__ import annotations

import hashlib
import hmac
import inspect
import json
import logging
import os
from decimal import Decimal, InvalidOperation
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from quant_platform_kit.common.broker_reconciliation import (
    BrokerReconciliationEvidence,
    BrokerReconciliationFinding,
    build_broker_reconciliation_evidence,
    calculate_broker_observation_sha256,
    evaluate_broker_reconciliation_recovery,
)
from quant_platform_kit.common.execution_state import build_execution_marker_store_from_env

from longbridge_platform.application.account_financing import project_native_financing
from longbridge_platform.application.oauth2_readonly import (
    LongBridgeOAuthError,
    SCOPE_NOT_AUTHORIZED,
)


ENABLED_ENV_NAME = "LONGBRIDGE_BROKER_RECONCILIATION_ENABLED"
ACCOUNT_SNAPSHOT_ENABLED_ENV_NAME = "LONGBRIDGE_ACCOUNT_SNAPSHOT_ENABLED"
ACCOUNT_SNAPSHOT_STABLE_BINDING_ENV_NAME = "LONGBRIDGE_ACCOUNT_SNAPSHOT_STABLE_BINDING"
ACCOUNT_SNAPSHOT_SOURCE_BINDING_KIND = "deployment_scope_token_version"
ACCOUNT_SNAPSHOT_STABLE_SOURCE_BINDING_KIND = "deployment_scope_stable"
ACCOUNT_SNAPSHOT_VALID_SOURCE_BINDING_KINDS = frozenset(
    {ACCOUNT_SNAPSHOT_SOURCE_BINDING_KIND, ACCOUNT_SNAPSHOT_STABLE_SOURCE_BINDING_KIND}
)
EXPECTED_DIGESTS_ENV_NAME = "LONGBRIDGE_RECONCILIATION_EXPECTED_DIGESTS_JSON"
SUPPORTED_ACCOUNT_SCOPES = frozenset({"PAPER", "HK", "SG"})
_EXPECTED_DIGEST_KEYS = (
    "account_scope_sha256",
    "positions_sha256",
    "cash_sha256",
    "open_orders_sha256",
    "recent_executions_sha256",
    "local_execution_ledger_sha256",
)
_SAFE_CANDIDATE_KEYS = frozenset(
    {
        "schema_version",
        "permits_active_lkg",
        "expected_digests_configured",
        "execution_ledger_records_count",
        "recovery_blockers",
        "evidence",
    }
)
# Working states exposed by the pinned LongPort SDK. Unknown states are not
# evidence of an open order; the bounded history read remains incomplete.
_WORKING_ORDER_STATUSES = frozenset(
    {
        "NOTREPORTED",
        "REPLACEDNOTREPORTED",
        "PROTECTEDNOTREPORTED",
        "VARIETIESNOTREPORTED",
        "WAITTONEW",
        "NEW",
        "WAITTOREPLACE",
        "PENDINGREPLACE",
        "REPLACED",
        "PARTIALFILLED",
        "WAITTOCANCEL",
        "PENDINGCANCEL",
    }
)
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")

LOGGER = logging.getLogger(__name__)


class LongBridgeReconciliationReadError(RuntimeError):
    """A required read-only LongBridge surface was unavailable or incomplete."""


def reconciliation_enabled(env_reader: Callable[[str, str], str | None]) -> bool:
    """Require an explicit exact boolean; missing or malformed values stay off."""

    return str(env_reader(ENABLED_ENV_NAME, "") or "").strip().lower() == "true"


def account_snapshot_enabled(env_reader: Callable[[str, str], str | None]) -> bool:
    """Require an explicit exact boolean; missing or malformed values stay off."""

    return (
        str(env_reader(ACCOUNT_SNAPSHOT_ENABLED_ENV_NAME, "") or "").strip().lower()
        == "true"
    )


def account_snapshot_stable_binding_enabled(
    env_reader: Callable[[str, str], str | None],
) -> bool:
    """Require an explicit exact boolean; missing or malformed values stay off."""

    return (
        str(env_reader(ACCOUNT_SNAPSHOT_STABLE_BINDING_ENV_NAME, "") or "").strip().lower()
        == "true"
    )


def build_account_snapshot_source_binding(
    *,
    version_name: str | None,
    project_id: str | None,
    service: str | None,
    revision: str | None,
    account_scope: str,
    region: str | None = None,
    stable_binding: bool = False,
) -> dict[str, object]:
    """Hash one deployment scope, optionally excluding rotating token versions.

    The default ``deployment_scope_token_version`` binding also hashes
    ``version_name`` and ``revision`` so each Cloud Run revision and Secret
    version rotates the ID. ``deployment_scope_stable`` hashes only immutable
    deployment identity, so revision rolls and ``:latest`` rotations keep the
    same ID. Both modes fail closed when a field they hash is missing.
    """

    version = _text(version_name)
    project = _text(project_id)
    service_name = _text(service)
    revision_name = _text(revision)
    scope = _text(account_scope).upper()
    kind = (
        ACCOUNT_SNAPSHOT_STABLE_SOURCE_BINDING_KIND
        if stable_binding
        else ACCOUNT_SNAPSHOT_SOURCE_BINDING_KIND
    )
    if stable_binding:
        if not project or not service_name or not scope:
            return _unavailable_account_snapshot_source_binding(kind=kind)
        payload = {
            "account_scope": scope,
            "project_id": project,
            "service": service_name,
        }
    else:
        if not version or not project or not service_name or not revision_name or not scope:
            return _unavailable_account_snapshot_source_binding(kind=kind)
        payload = {
            "account_scope": scope,
            "project_id": project,
            "revision": revision_name,
            "service": service_name,
            "version_name": version,
        }
    region_name = _text(region)
    if region_name:
        payload["region"] = region_name
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).hexdigest()
    return {
        "kind": kind,
        "status": "bound",
        "id": digest,
    }


def _unavailable_account_snapshot_source_binding(
    *, kind: str = ACCOUNT_SNAPSHOT_SOURCE_BINDING_KIND
) -> dict[str, object]:
    return {
        "kind": kind,
        "status": "unavailable",
        "id": None,
    }


def _public_account_snapshot_source_binding(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        return _unavailable_account_snapshot_source_binding()
    kind = value.get("kind")
    valid_kind = (
        kind if isinstance(kind, str) and kind in ACCOUNT_SNAPSHOT_VALID_SOURCE_BINDING_KINDS else None
    )
    binding_id = value.get("id")
    if (
        valid_kind is not None
        and value.get("status") == "bound"
        and isinstance(binding_id, str)
        and _SHA256_PATTERN.fullmatch(binding_id)
    ):
        return {
            "kind": valid_kind,
            "status": "bound",
            "id": binding_id,
        }
    return _unavailable_account_snapshot_source_binding(
        kind=valid_kind or ACCOUNT_SNAPSHOT_SOURCE_BINDING_KIND
    )


def _text(value: object) -> str:
    return str(value or "").strip()


def _decimal_text(value: object, *, field_name: str) -> str:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise LongBridgeReconciliationReadError(
            f"LongBridge reconciliation is missing {field_name}."
        ) from exc
    if not number.is_finite():
        raise LongBridgeReconciliationReadError(
            f"LongBridge reconciliation has non-finite {field_name}."
        )
    normalized = format(number.normalize(), "f")
    if "." in normalized:
        normalized = normalized.rstrip("0").rstrip(".")
    return normalized or "0"


def _enum_name(value: object) -> str:
    return _text(getattr(value, "__name__", "") or value).upper()


def _canonical_records(records: list[Mapping[str, object]]) -> tuple[dict[str, object], ...]:
    return tuple(sorted((dict(record) for record in records), key=lambda record: json.dumps(record, sort_keys=True)))


def _read_collection(context: Any, name: str, **kwargs: object) -> tuple[Any, ...]:
    reader = getattr(context, name, None)
    if not callable(reader):
        raise LongBridgeReconciliationReadError(
            f"LongBridge reconciliation requires read-only {name} support."
        )
    try:
        value = reader(**kwargs)
    except Exception as exc:
        raise LongBridgeReconciliationReadError(
            f"LongBridge reconciliation could not read {name}."
        ) from exc
    if not isinstance(value, (list, tuple)):
        raise LongBridgeReconciliationReadError(
            f"LongBridge reconciliation received invalid {name} data."
        )
    return tuple(value)


def _normalize_position(position: Any, *, account_channel: str) -> dict[str, object]:
    symbol = _text(getattr(position, "symbol", "")).upper()
    currency = _text(getattr(position, "currency", "")).upper()
    if not symbol or not currency:
        raise LongBridgeReconciliationReadError("LongBridge reconciliation received an incomplete position.")
    return {
        "account_channel": account_channel,
        "symbol": symbol,
        "currency": currency,
        "quantity": _decimal_text(
            getattr(position, "quantity", None), field_name="position quantity"
        ),
    }


def _normalize_cash(balance: Any) -> dict[str, object]:
    cash_infos = getattr(balance, "cash_infos", None)
    if not isinstance(cash_infos, (list, tuple)) or not cash_infos:
        raise LongBridgeReconciliationReadError("LongBridge reconciliation received incomplete cash data.")
    cash_detail = []
    for cash_info in cash_infos:
        cash_currency = _text(getattr(cash_info, "currency", "")).upper()
        if not cash_currency:
            raise LongBridgeReconciliationReadError("LongBridge reconciliation received cash without currency.")
        cash_detail.append(
            {
                "currency": cash_currency,
                "available_cash": _decimal_text(
                    getattr(cash_info, "available_cash", None), field_name="available cash"
                ),
                "frozen_cash": _decimal_text(
                    getattr(cash_info, "frozen_cash", None), field_name="frozen cash"
                ),
                "settling_cash": _decimal_text(
                    getattr(cash_info, "settling_cash", None), field_name="settling cash"
                ),
            }
        )
    return {"cash_infos": list(_canonical_records(cash_detail))}


def _normalize_broker_balance(balance: Any) -> dict[str, object]:
    currency = _text(getattr(balance, "currency", "")).upper()
    if not currency:
        raise LongBridgeReconciliationReadError("Account snapshot balance currency is missing.")
    return {
        "currency": currency,
        "net_assets": _decimal_text(getattr(balance, "net_assets", None), field_name="net assets"),
        "total_cash": _decimal_text(getattr(balance, "total_cash", None), field_name="total cash"),
    }


def _normalize_order(order: Any) -> dict[str, object]:
    order_id = _text(getattr(order, "order_id", ""))
    # longport 3.0.23 stringifies enum values as "OrderStatus.Filled".
    status = _enum_name(getattr(order, "status", "")).removeprefix("ORDERSTATUS.")
    symbol = _text(getattr(order, "symbol", "")).upper()
    currency = _text(getattr(order, "currency", "")).upper()
    if not order_id or not status or not symbol or not currency:
        raise LongBridgeReconciliationReadError("LongBridge reconciliation received an incomplete order.")
    return {
        "order_id": order_id,
        "status": status,
        "symbol": symbol,
        "currency": currency,
        "side": _enum_name(getattr(order, "side", "")),
        "order_type": _enum_name(getattr(order, "order_type", "")),
        "quantity": _decimal_text(getattr(order, "quantity", None), field_name="order quantity"),
        "executed_quantity": _decimal_text(
            getattr(order, "executed_quantity", None), field_name="order executed quantity"
        ),
        "submitted_at": _text(getattr(order, "submitted_at", "")),
        "updated_at": _text(getattr(order, "updated_at", "")),
    }


def _normalize_execution(execution: Any) -> dict[str, object]:
    order_id = _text(getattr(execution, "order_id", ""))
    trade_id = _text(getattr(execution, "trade_id", ""))
    symbol = _text(getattr(execution, "symbol", "")).upper()
    if not order_id or not trade_id or not symbol:
        raise LongBridgeReconciliationReadError("LongBridge reconciliation received an incomplete execution.")
    return {
        "order_id": order_id,
        "trade_id": trade_id,
        "symbol": symbol,
        "trade_done_at": _text(getattr(execution, "trade_done_at", "")),
        "quantity": _decimal_text(
            getattr(execution, "quantity", None), field_name="execution quantity"
        ),
        "price": _decimal_text(getattr(execution, "price", None), field_name="execution price"),
    }


@dataclass(frozen=True)
class LongBridgeReconciliationObservations:
    """Sensitive in-memory broker observations; never serialize them to HTTP."""

    account_scope: Mapping[str, object]
    account_identity_match: bool
    positions: tuple[Mapping[str, object], ...]
    cash: tuple[Mapping[str, object], ...]
    open_orders: tuple[Mapping[str, object], ...]
    recent_executions: tuple[Mapping[str, object], ...]
    positions_complete: bool
    cash_complete: bool
    open_orders_complete: bool
    recent_executions_complete: bool
    # Dynamic valuation is diagnostic only; excluded from reconciliation digests.
    broker_reported_balances: tuple[Mapping[str, object], ...] = ()
    # Optional native financing; display/diagnostic only; never enters digests.
    financing: tuple[Mapping[str, object], ...] = ()
    recent_orders: tuple[Mapping[str, object], ...] = ()
    orders_query_start: str | None = None
    orders_query_end: str | None = None
    component_captures: tuple[Mapping[str, object], ...] = ()
    forward_report: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class LongBridgeReconciliationCandidate:
    evidence: BrokerReconciliationEvidence
    recovery_blockers: tuple[BrokerReconciliationFinding, ...]
    expected_digests_configured: bool
    execution_ledger_records_count: int

    @property
    def permits_active_lkg(self) -> bool:
        return not self.recovery_blockers

    def to_safe_dict(self) -> dict[str, object]:
        return {
            "schema_version": "longbridge_reconciliation_candidate.v1",
            "permits_active_lkg": self.permits_active_lkg,
            "expected_digests_configured": self.expected_digests_configured,
            "execution_ledger_records_count": self.execution_ledger_records_count,
            "recovery_blockers": [finding.value for finding in self.recovery_blockers],
            "evidence": self.evidence.to_dict(),
        }


def collect_read_only_reconciliation_observations(
    _quote_context: Any,
    trade_context: Any,
    *,
    account_scope: str,
    now: datetime | None = None,
    lookback: timedelta = timedelta(days=7),
    include_broker_balances: bool = False,
    allow_unauthorized_trade_history: bool = False,
    forward_anchor: datetime | None = None,
    forward_previous_cutoff: datetime | None = None,
    capture_clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> LongBridgeReconciliationObservations:
    """Read only documented SDK surfaces; never construct or invoke an order port.

    LongBridge exposes only partial account-channel evidence and no documented
    all-open-orders query. The resulting candidate records both limitations
    as unmatched, so this reader cannot unlock a frozen baseline.

    Optional forward reporting requires a caller-qualified actual anchor and
    explicit aware ``now`` cutoff. It never selects or authenticates an anchor.
    Without these arguments the legacy recovery reader is unchanged. Private
    component capture intervals are not broker source times; missing native
    event/paging/identity evidence always leaves this report UNRECONCILED.
    """

    scope = _text(account_scope).upper()
    if scope not in SUPPORTED_ACCOUNT_SCOPES or lookback <= timedelta(0):
        raise LongBridgeReconciliationReadError("LongBridge reconciliation scope is invalid.")
    forward = forward_anchor is not None or forward_previous_cutoff is not None
    report: dict[str, object] = {}
    if forward:
        cutoffs = (forward_anchor, forward_previous_cutoff or forward_anchor, now)
        if any(not isinstance(t, datetime) or t.utcoffset() is None for t in cutoffs):
            raise LongBridgeReconciliationReadError("Forward reconciliation requires aware cutoffs.")
        anchor, lower, upper = (t.astimezone(timezone.utc) for t in cutoffs)
        start = datetime(2026, 11, 2, 16, tzinfo=timezone.utc)  # November 3 HK
        if not start <= anchor <= lower <= upper:
            raise LongBridgeReconciliationReadError("Forward reconciliation cutoffs are invalid.")
        report = {
            "status": "UNRECONCILED",
            "reporting_timezone": "Asia/Hong_Kong",
            "forward_start": start.isoformat(),
            "anchor_at": anchor.isoformat(),
            "previous_cutoff": lower.isoformat(),
            "current_cutoff": upper.isoformat(),
            "interval": "(previous_cutoff,current_cutoff]",
            "snapshot_atomic": False,
            # An argument is not independent opening/account/source evidence.
            "gaps": ["opening_snapshot_missing", "account_identity_unproven",
                     "paper_identity_unproven", "unique_writer_unproven",
                     "event_pages_unproven", "carry_in_orders_unproven",
                     "native_cash_events_unproven", "source_as_of_missing",
                     "timing_bridge_missing"],
        }
    reference_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    query_start = lower if forward else reference_now - lookback
    captures: list[Mapping[str, object]] = []

    def capture_time() -> datetime:
        value = capture_clock()
        if not isinstance(value, datetime) or value.utcoffset() is None:
            raise LongBridgeReconciliationReadError("Forward reconciliation capture time is invalid.")
        value = value.astimezone(timezone.utc)
        if captures and value < datetime.fromisoformat(str(captures[-1]["observed_finished_at"])):
            raise LongBridgeReconciliationReadError("Forward reconciliation capture time reversed.")
        return value

    def read_component(name: str, reader: Callable[[], Any]) -> Any:
        if not forward:
            return reader()
        started = capture_time()
        value = reader()
        finished = capture_time()
        if finished < started:
            raise LongBridgeReconciliationReadError("Forward reconciliation capture time reversed.")
        captures.append({"component": name, "observed_started_at": started.isoformat(),
                         "observed_finished_at": finished.isoformat(), "source_as_of": None})
        return value

    def read_collection(name: str, **kwargs: object) -> tuple[Any, ...]:
        return read_component(name, lambda: _read_collection(trade_context, name, **kwargs))

    def read_optional_trade_collection(name: str, **kwargs: object) -> tuple[Any, ...]:
        try:
            return read_collection(name, **kwargs)
        except LongBridgeReconciliationReadError as exc:
            if allow_unauthorized_trade_history and not forward and _is_oauth_scope_not_authorized(exc):
                return ()
            raise

    balances = read_collection("account_balance")
    positions_reader = getattr(trade_context, "stock_positions", None)
    if not callable(positions_reader):
        raise LongBridgeReconciliationReadError("LongBridge reconciliation requires read-only stock_positions support.")
    try:
        stock_positions = read_component("stock_positions", positions_reader)
    except Exception as exc:
        raise LongBridgeReconciliationReadError("LongBridge reconciliation could not read stock_positions.") from exc
    channels = getattr(stock_positions, "channels", None)
    if not isinstance(channels, (list, tuple)) or not channels:
        raise LongBridgeReconciliationReadError("LongBridge reconciliation received incomplete positions.")
    orders = read_optional_trade_collection(
        "history_orders",
        start_at=query_start,
        end_at=reference_now,
    )
    executions = read_optional_trade_collection(
        "history_executions",
        start_at=query_start,
        end_at=reference_now,
    )
    # The history endpoint excludes today's trades; the SDK hides has_more.
    today_executions = read_optional_trade_collection("today_executions")
    normalized_executions: dict[str, dict[str, object]] = {}
    for execution in (*executions, *today_executions):
        traded_at = getattr(execution, "trade_done_at", None)
        if not isinstance(traded_at, datetime):
            raise LongBridgeReconciliationReadError("LongBridge reconciliation received an invalid execution time.")
        if forward and traded_at.utcoffset() is None:
            raise LongBridgeReconciliationReadError("Forward reconciliation has ambiguous execution time.")
        native_time = traded_at.isoformat()
        # longport 3.0.23 converts Unix timestamps to local naive datetimes.
        traded_at = traded_at.astimezone(timezone.utc)
        if forward:
            if not query_start < traded_at <= reference_now:
                continue
        elif not query_start <= traded_at <= reference_now:
            continue
        record = _normalize_execution(execution)
        record["trade_done_at"] = traded_at.isoformat()
        if forward:
            record["side"] = _enum_name(getattr(execution, "side", "")).removeprefix("ORDERSIDE.") or None
            record["currency"] = _text(getattr(execution, "currency", "")).upper() or None
        trade_id = str(record["trade_id"])
        previous = normalized_executions.get(trade_id)
        if previous is not None:
            # Compare canonical execution facts, excluding native-time provenance.
            if {key: previous[key] for key in record} != record:
                raise LongBridgeReconciliationReadError("LongBridge reconciliation received conflicting executions.")
            if forward:
                previous["native_trade_done_at_values"] = sorted(
                    {*previous["native_trade_done_at_values"], native_time}
                )
            continue
        if forward:
            record["native_trade_done_at"] = native_time
            record["native_trade_done_at_values"] = [native_time]
        normalized_executions[trade_id] = record
    account_channels: list[str] = []
    normalized_positions: list[dict[str, object]] = []
    for channel in channels:
        account_channel = _text(getattr(channel, "account_channel", "")).lower()
        raw_positions = getattr(channel, "positions", None)
        if not account_channel or not isinstance(raw_positions, (list, tuple)):
            raise LongBridgeReconciliationReadError("LongBridge reconciliation received an incomplete position channel.")
        account_channels.append(account_channel)
        normalized_positions.extend(
            _normalize_position(position, account_channel=account_channel) for position in raw_positions
        )
    normalized_orders = [_normalize_order(order) for order in orders]
    open_orders = [order for order in normalized_orders if order["status"] in _WORKING_ORDER_STATUSES]
    broker_balances = (
        _canonical_records([_normalize_broker_balance(balance) for balance in balances])
        if include_broker_balances
        else ()
    )
    if broker_balances:
        financing_currencies = {
            str(row["currency"])
            for row in broker_balances
            if isinstance(row, Mapping) and isinstance(row.get("currency"), str)
        }
    else:
        financing_currencies = {
            _text(getattr(balance, "currency", "")).upper()
            for balance in balances
            if _text(getattr(balance, "currency", "")).upper()
        }
    financing = tuple(
        project_native_financing(balances, balance_currencies=financing_currencies)
    )
    return LongBridgeReconciliationObservations(
        account_scope={"configured_scope": scope, "account_channels": sorted(set(account_channels))},
        # The SDK exposes account channels, not a stable account identity or paper/live marker.
        account_identity_match=False,
        positions=_canonical_records(normalized_positions),
        cash=_canonical_records([_normalize_cash(balance) for balance in balances]),
        open_orders=_canonical_records(open_orders),
        recent_executions=_canonical_records(list(normalized_executions.values())),
        positions_complete=True,
        cash_complete=True,
        # A bounded history query cannot prove every long-lived active order is present.
        open_orders_complete=False,
        # longport 3.0.23 returns rows without the HTTP has_more field or page
        # coverage evidence. A short or empty result cannot prove completeness.
        recent_executions_complete=False,
        broker_reported_balances=broker_balances,
        financing=financing,
        recent_orders=_canonical_records(normalized_orders),
        orders_query_start=query_start.isoformat(),
        orders_query_end=reference_now.isoformat(),
        component_captures=tuple(captures),
        forward_report=report,
    )


def _expected_digests(
    *, env_reader: Callable[[str, str | None], str | None] = os.getenv
) -> Mapping[str, str] | None:
    raw = _text(env_reader(EXPECTED_DIGESTS_ENV_NAME, None))
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise LongBridgeReconciliationReadError("LongBridge reconciliation expected digests are invalid.") from exc
    if not isinstance(value, Mapping) or set(value) != set(_EXPECTED_DIGEST_KEYS):
        raise LongBridgeReconciliationReadError("LongBridge reconciliation expected digests are incomplete.")
    normalized = {key: _text(value[key]).lower().removeprefix("sha256:") for key in _EXPECTED_DIGEST_KEYS}
    if any(not _SHA256_PATTERN.fullmatch(digest) for digest in normalized.values()):
        raise LongBridgeReconciliationReadError("LongBridge reconciliation expected digests are invalid.")
    return normalized


def _continuity_fields(runtime_target: Any) -> tuple[str, str, str]:
    continuity = getattr(runtime_target, "live_continuity", None)
    baseline_id = _text(getattr(continuity, "baseline_id", ""))
    baseline_target_sha256 = _text(getattr(continuity, "baseline_target_sha256", "")).lower()
    if (
        _text(getattr(continuity, "state", "")).upper() != "RECONCILE_ONLY"
        or not baseline_id
        or not _SHA256_PATTERN.fullmatch(baseline_target_sha256)
    ):
        raise LongBridgeReconciliationReadError("LongBridge reconciliation requires a frozen runtime target.")
    return baseline_id, baseline_target_sha256, baseline_target_sha256


def build_reconciliation_candidate(
    *,
    observations: LongBridgeReconciliationObservations,
    runtime_target: Any,
    project_id: str | None,
    env_reader: Callable[[str, str | None], str | None] = os.getenv,
    observed_at: datetime | None = None,
) -> LongBridgeReconciliationCandidate:
    """Build an immutable redacted candidate; no baseline always remains blocked."""

    expected = _expected_digests(env_reader=env_reader)
    platform_id = _text(getattr(runtime_target, "platform_id", ""))
    strategy_profile = _text(getattr(runtime_target, "strategy_profile", ""))
    account_scope = _text(getattr(runtime_target, "account_scope", ""))
    if platform_id != "longbridge" or not strategy_profile or account_scope.upper() not in SUPPORTED_ACCOUNT_SCOPES:
        raise LongBridgeReconciliationReadError("LongBridge reconciliation runtime target is incomplete.")
    baseline_id, baseline_target_sha256, runtime_target_sha256 = _continuity_fields(runtime_target)
    digests = {
        "account_scope_sha256": calculate_broker_observation_sha256(observations.account_scope),
        "positions_sha256": calculate_broker_observation_sha256(observations.positions),
        "cash_sha256": calculate_broker_observation_sha256(observations.cash),
        "open_orders_sha256": calculate_broker_observation_sha256(observations.open_orders),
        "recent_executions_sha256": calculate_broker_observation_sha256(observations.recent_executions),
    }
    marker_store = build_execution_marker_store_from_env(
        platform_env_prefix="LONGBRIDGE", env_reader=env_reader, project_id=project_id
    )
    ledger_digest, records_count = marker_store.calculate_recent_ledger_digest(
        platform=platform_id,
        strategy_profile=strategy_profile,
        account_scope=account_scope,
        execution_mode=_text(getattr(runtime_target, "execution_mode", "")),
    )
    digests["local_execution_ledger_sha256"] = ledger_digest
    timestamp = observed_at or datetime.now(timezone.utc)

    def matches(key: str, complete: bool = True) -> bool:
        return bool(complete and expected is not None and expected[key] == digests[key])

    evidence = build_broker_reconciliation_evidence(
        platform_id=platform_id,
        strategy_profile=strategy_profile,
        account_scope_sha256=digests["account_scope_sha256"],
        baseline_id=baseline_id,
        baseline_target_sha256=baseline_target_sha256,
        runtime_target_sha256=runtime_target_sha256,
        observed_at=timestamp,
        broker_connected=True,
        account_identity_match=observations.account_identity_match,
        positions_match=matches("positions_sha256", observations.positions_complete),
        cash_match=matches("cash_sha256", observations.cash_complete),
        open_orders_match=matches("open_orders_sha256", observations.open_orders_complete),
        recent_executions_match=matches(
            "recent_executions_sha256", observations.recent_executions_complete
        ),
        local_execution_ledger_match=matches("local_execution_ledger_sha256"),
        **{key: value for key, value in digests.items() if key != "account_scope_sha256"},
    )
    blockers = evaluate_broker_reconciliation_recovery(
        evidence,
        now=timestamp,
        expected_platform_id=platform_id,
        expected_strategy_profile=strategy_profile,
        expected_account_scope_sha256=(expected or {}).get("account_scope_sha256"),
        expected_baseline_id=baseline_id,
        expected_runtime_target_sha256=runtime_target_sha256,
        expected_positions_sha256=(expected or {}).get("positions_sha256"),
        expected_cash_sha256=(expected or {}).get("cash_sha256"),
        expected_open_orders_sha256=(expected or {}).get("open_orders_sha256"),
        expected_recent_executions_sha256=(expected or {}).get("recent_executions_sha256"),
        expected_local_execution_ledger_sha256=(expected or {}).get("local_execution_ledger_sha256"),
    )
    return LongBridgeReconciliationCandidate(
        evidence=evidence,
        recovery_blockers=blockers,
        expected_digests_configured=expected is not None,
        execution_ledger_records_count=records_count,
    )


def validate_reconciliation_candidate(candidate: object) -> dict[str, object]:
    """Accept only the canonical public-safe QPK receipt."""

    try:
        payload = candidate.to_safe_dict()
        evidence = BrokerReconciliationEvidence.from_dict(payload["evidence"])
    except Exception as exc:
        raise LongBridgeReconciliationReadError("LongBridge reconciliation receipt is invalid.") from exc
    if set(payload) != _SAFE_CANDIDATE_KEYS or payload.get("schema_version") != "longbridge_reconciliation_candidate.v1":
        raise LongBridgeReconciliationReadError("LongBridge reconciliation receipt is invalid.")
    if evidence.platform_id != "longbridge":
        raise LongBridgeReconciliationReadError("LongBridge reconciliation receipt is invalid.")
    normalized = dict(payload)
    normalized["evidence"] = evidence.to_dict()
    return normalized


def run_read_only_broker_reconciliation(
    *,
    enabled: bool,
    account_scope: object,
    runtime_target: object,
    strategy_profile: str,
    project_id: str | None,
    build_read_only_contexts: Callable[[], tuple[Any, Any]],
    collect_evidence: Callable[..., LongBridgeReconciliationObservations] | None,
    env_reader: Callable[[str, str | None], str | None] = os.getenv,
) -> tuple[dict[str, object], int]:
    """Collect one explicit redacted receipt without creating an execution port."""

    scope = _text(account_scope).upper()
    if not enabled:
        return {"status": "blocked", "reason": "broker_reconciliation_disabled"}, 503
    if scope not in SUPPORTED_ACCOUNT_SCOPES:
        return {"status": "blocked", "reason": "broker_reconciliation_account_scope_unsupported"}, 503
    if not callable(collect_evidence):
        return {"status": "blocked", "reason": "broker_reconciliation_collector_unavailable"}, 503
    if not callable(build_read_only_contexts):
        return {"status": "blocked", "reason": "broker_reconciliation_context_builder_unavailable"}, 503
    if runtime_target is None:
        return {"status": "blocked", "reason": "broker_reconciliation_runtime_target_unavailable"}, 503
    if (
        _text(getattr(runtime_target, "platform_id", "")).lower() != "longbridge"
        or _text(getattr(runtime_target, "account_scope", "")).upper() != scope
        or _text(getattr(runtime_target, "strategy_profile", "")) != _text(strategy_profile)
    ):
        return {"status": "blocked", "reason": "broker_reconciliation_runtime_target_unavailable"}, 503
    try:
        _continuity_fields(runtime_target)
    except LongBridgeReconciliationReadError:
        return {"status": "blocked", "reason": "broker_reconciliation_runtime_target_unavailable"}, 503
    try:
        quote_context, trade_context = build_read_only_contexts()
        observations = collect_evidence(quote_context, trade_context, account_scope=scope)
        candidate = build_reconciliation_candidate(
            observations=observations,
            runtime_target=runtime_target,
            project_id=project_id,
            env_reader=env_reader,
        )
        return validate_reconciliation_candidate(candidate), 200
    except Exception:
        return {"status": "blocked", "reason": "broker_reconciliation_collection_failed"}, 503


_TOKEN_EXPIRED_PATTERN = re.compile(
    r"\b(?:401001|401003)\b"
    r"|\bexpired\s+(?:access\s+)?token\b"
    r"|\b(?:access\s+)?token(?:\s+has|\s+is)?\s+expired\b"
)
_AUTH_REJECTED_PATTERN = re.compile(
    r"\b(?:401|403|401004|403205|unauthorized|unauthenticated|forbidden|"
    r"permission denied|ip is not allowed|invalid\s+(?:access\s+)?token|"
    r"(?:access\s+)?token(?:\s+is)?\s+invalid|app key|signature|"
    r"authentication|authorization|auth)\b"
)
_CLOUD_INFRA_PATTERN = re.compile(r"\b(?:secretmanager|secret manager|iam\.serviceaccounts)\b")
_OAUTH_FAILURE_CATEGORIES = {
    "longbridge_oauth_reauth_required": "broker_token_expired",
    "longbridge_oauth_config_invalid": "broker_auth_rejected",
    "longbridge_oauth_readonly_only": "broker_auth_rejected",
    "longbridge_oauth_store_unavailable": "collection_error",
    "longbridge_oauth_concurrency_conflict": "collection_error",
    "longbridge_oauth_upstream_error": "collection_error",
    SCOPE_NOT_AUTHORIZED: "broker_auth_rejected",
}


def _is_oauth_scope_not_authorized(exc: BaseException) -> bool:
    return any(
        isinstance(item, LongBridgeOAuthError) and item.reason_code == SCOPE_NOT_AUTHORIZED
        for item in _exception_chain(exc)
    )


def _supports_keyword_arg(func: Callable[..., Any], name: str) -> bool:
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


def _exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(chain) < 12:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ if current.__cause__ is not None else current.__context__
    return chain


def _classify_account_snapshot_failure(exc: Exception) -> str:
    """Map one failure (including wrapped causes) to a closed, redacted category."""

    chain = _exception_chain(exc)
    for item in chain:
        if isinstance(item, LongBridgeOAuthError):
            return _OAUTH_FAILURE_CATEGORIES.get(item.reason_code, "collection_error")
    for item in chain:
        module = type(item).__module__ or ""
        message = str(item).lower()
        if module.startswith("google.") or _CLOUD_INFRA_PATTERN.search(message):
            return "collection_error"
    for item in chain:
        message = str(item).lower()
        if _TOKEN_EXPIRED_PATTERN.search(message):
            return "broker_token_expired"
    for item in chain:
        message = str(item).lower()
        if _AUTH_REJECTED_PATTERN.search(message) or isinstance(item, PermissionError):
            return "broker_auth_rejected"
    for item in chain:
        message = str(item).lower()
        if isinstance(item, (TimeoutError, ConnectionError)) or any(
            marker in message
            for marker in ("timeout", "timed out", "deadline exceeded", "connection")
        ):
            return "broker_upstream_timeout"
    if isinstance(exc, (LongBridgeReconciliationReadError, ValueError, KeyError, TypeError)):
        return "snapshot_data_invalid"
    return "collection_error"


def run_read_only_account_snapshot(
    *,
    enabled: bool,
    account_scope: object,
    build_read_only_contexts: Callable[[], tuple[Any, Any, Mapping[str, object]]],
    collect_evidence: Callable[..., LongBridgeReconciliationObservations] | None,
    now_reader: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    order_digest_salt: str | None = None,
) -> tuple[dict[str, object], int]:
    """Return bounded account facts without granting execution or recovery authority."""

    scope = _text(account_scope).upper()
    if not enabled:
        return {"status": "blocked", "reason": "account_snapshot_disabled"}, 503
    if scope not in SUPPORTED_ACCOUNT_SCOPES:
        return {
            "status": "blocked",
            "reason": "account_snapshot_account_scope_unsupported",
        }, 503
    if not callable(collect_evidence) or not callable(build_read_only_contexts):
        return {"status": "blocked", "reason": "account_snapshot_collection_failed"}, 503

    try:
        started_at = now_reader()
        if not isinstance(started_at, datetime) or started_at.utcoffset() is None:
            raise LongBridgeReconciliationReadError("Account snapshot time is invalid.")
        started_at = started_at.astimezone(timezone.utc)
        built = build_read_only_contexts()
        if not isinstance(built, tuple) or len(built) != 3:
            raise LongBridgeReconciliationReadError("Account snapshot data is invalid.")
        quote_context, trade_context, source_binding = built
        collect_kwargs: dict[str, object] = {
            "account_scope": scope,
            "now": started_at,
            "include_broker_balances": True,
        }
        if _supports_keyword_arg(collect_evidence, "allow_unauthorized_trade_history"):
            collect_kwargs["allow_unauthorized_trade_history"] = True
        observations = collect_evidence(
            quote_context,
            trade_context,
            **collect_kwargs,
        )
        finished_at = now_reader()
        if not isinstance(finished_at, datetime) or finished_at.utcoffset() is None:
            raise LongBridgeReconciliationReadError("Account snapshot time is invalid.")
        finished_at = finished_at.astimezone(timezone.utc)
        if finished_at < started_at or not isinstance(
            observations, LongBridgeReconciliationObservations
        ):
            raise LongBridgeReconciliationReadError("Account snapshot data is invalid.")
        if not observations.cash_complete or not observations.positions_complete:
            raise LongBridgeReconciliationReadError("Account snapshot data is incomplete.")
        if not observations.broker_reported_balances:
            raise LongBridgeReconciliationReadError("Account snapshot balances are missing.")

        cash: list[dict[str, object]] = []
        for balance in observations.cash:
            cash_infos = balance.get("cash_infos") if isinstance(balance, Mapping) else None
            if not isinstance(cash_infos, list) or not cash_infos:
                raise LongBridgeReconciliationReadError("Account snapshot cash is incomplete.")
            for cash_info in cash_infos:
                if not isinstance(cash_info, Mapping):
                    raise LongBridgeReconciliationReadError("Account snapshot cash is invalid.")
                cash.append(
                    {
                        key: cash_info[key]
                        for key in (
                            "currency",
                            "available_cash",
                            "frozen_cash",
                            "settling_cash",
                        )
                    }
                )
        if not cash:
            raise LongBridgeReconciliationReadError("Account snapshot cash is missing.")

        positions = [
            {
                "symbol": position["symbol"],
                "currency": position["currency"],
                "quantity": position["quantity"],
            }
            for position in observations.positions
        ]
        safe_order_keys = (
            "status",
            "symbol",
            "currency",
            "side",
            "order_type",
            "quantity",
            "executed_quantity",
            "submitted_at",
            "updated_at",
        )
        known_orders = []
        for order in observations.open_orders:
            projected_order = {key: order[key] for key in safe_order_keys}
            projected_order["updated_at"] = _text(projected_order["updated_at"]) or None
            known_orders.append(projected_order)
        required_order_keys = tuple(key for key in safe_order_keys if key != "updated_at")
        if any(
            not all(_text(order[key]) for key in required_order_keys)
            for order in known_orders
        ):
            raise LongBridgeReconciliationReadError("Account snapshot order is invalid.")

        salt = order_digest_salt or os.getenv("OBSERVATION_ORDER_DIGEST_SALT", "")
        recent_orders = []
        for order in observations.recent_orders:
            record = {key: order[key] for key in safe_order_keys}
            record["side"] = str(record["side"]).removeprefix("ORDERSIDE.")
            record["order_type"] = str(record["order_type"]).removeprefix("ORDERTYPE.")
            # SDK naive timestamps represent local time; do not infer an event
            # date from updated_at, nor expose broker identifiers over HTTP.
            for key in ("submitted_at", "updated_at"):
                raw = _text(record[key])
                record[key] = datetime.fromisoformat(raw).astimezone(timezone.utc).isoformat() if raw else None
            record["order_digest"] = (
                hmac.new(salt.encode(), str(order["order_id"]).encode(), hashlib.sha256).hexdigest()
                if len(salt) >= 32 else None
            )
            recent_orders.append(record)

        payload: dict[str, object] = {
            "schema_version": "longbridge_account_snapshot.v1",
            "status": "partial",
            "account_scope": scope,
            "observed_started_at": started_at.isoformat(),
            "observed_finished_at": finished_at.isoformat(),
            "snapshot_atomic": False,
            "cash": cash,
            "broker_reported_balances": list(observations.broker_reported_balances),
            "positions": positions,
            "known_non_terminal_orders_7d": known_orders,
            "recent_orders_7d": recent_orders,
            "recent_orders_complete": False,
            "recent_orders_query": {
                "start_at": observations.orders_query_start,
                "end_at": observations.orders_query_end,
                "lookback_days": 7,
                "paging_complete": False,
            },
            "known_recent_executions_7d_count": len(observations.recent_executions),
            "positions_complete": True,
            "cash_complete": True,
            "open_orders_complete": False,
            # The SDK does not expose enough paging metadata to prove completeness.
            "recent_executions_complete": False,
            "stable_broker_account_id": None,
            "unique_writer_confirmed": False,
            "execution_fees": None,
            "market_value": None,
            "equity": None,
            "no_order": True,
            "live_authority_granted": False,
            "source_binding": _public_account_snapshot_source_binding(source_binding),
        }
        if observations.financing:
            payload["financing"] = list(observations.financing)
        return payload, 200
    except Exception as exc:
        LOGGER.warning(
            "account_snapshot_blocked scope=%s category=%s exception_type=%s",
            scope,
            _classify_account_snapshot_failure(exc),
            type(exc).__name__,
        )
        return {"status": "blocked", "reason": "account_snapshot_collection_failed"}, 503


__all__ = [
    "ACCOUNT_SNAPSHOT_ENABLED_ENV_NAME",
    "ACCOUNT_SNAPSHOT_STABLE_BINDING_ENV_NAME",
    "ACCOUNT_SNAPSHOT_STABLE_SOURCE_BINDING_KIND",
    "ACCOUNT_SNAPSHOT_VALID_SOURCE_BINDING_KINDS",
    "ENABLED_ENV_NAME",
    "EXPECTED_DIGESTS_ENV_NAME",
    "LongBridgeReconciliationCandidate",
    "LongBridgeReconciliationObservations",
    "LongBridgeReconciliationReadError",
    "ACCOUNT_SNAPSHOT_SOURCE_BINDING_KIND",
    "account_snapshot_enabled",
    "account_snapshot_stable_binding_enabled",
    "build_account_snapshot_source_binding",
    "build_reconciliation_candidate",
    "collect_read_only_reconciliation_observations",
    "reconciliation_enabled",
    "run_read_only_broker_reconciliation",
    "run_read_only_account_snapshot",
    "validate_reconciliation_candidate",
]
