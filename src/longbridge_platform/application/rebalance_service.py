"""Application orchestration for LongBridgePlatform."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Mapping
from datetime import datetime
from functools import partial

from longbridge_platform.application import validation_cycle_observation
from longbridge_platform.application.account_new_risk_gate_support import (
    attach_snapshot_fuse_metadata,
    copy_fuse_telemetry,
)
from longbridge_platform.application.execution_service import (
    ExecutionCycleResult,
    _execution_is_blocked,
    execute_rebalance_cycle,
)
from longbridge_platform.application.execution_state import build_execution_marker_key, claim_account_owner
from longbridge_platform.application.durable_execution_commands import (
    enqueue_live_execution_command,
    enqueue_paper_execution_command,
    list_live_execution_commands,
)
from longbridge_platform.application.paper_strategy_risk_state import record_paper_strategy_risk_state_transition
from longbridge_platform.application.runtime_dependencies import LongBridgeRebalanceConfig, LongBridgeRebalanceRuntime
from quant_platform_kit.common.account_identity import (
    AccountIdentityGuardedExecutionPort,
    AccountIdentityPolicy,
    evaluate_account_identity,
)
from quant_platform_kit.common.models import ExecutionReport
from quant_platform_kit.common.execution_commands import (
    ExecutionCommandState,
    validate_execution_command_release_binding,
)
from quant_platform_kit.common.port_adapters import CallableExecutionPort
from quant_platform_kit.longbridge.market_data import fetch_lot_sizes
from longbridge_platform.application.signal_snapshot import build_signal_snapshot
from longbridge_platform.notifications.events import NotificationPublisher
from longbridge_platform.notifications import renderers as notification_renderers
from quant_platform_kit.common.notification_localization import (
    localize_notification_text as _base_localize_notification_text,
    translator_uses_zh as _base_translator_uses_zh,
)
from quant_platform_kit.common.strategy_plugins import attach_strategy_plugin_metadata
from quant_platform_kit.strategy_lifecycle.performance_monitor import try_record_platform_execution

_DETAIL_FIELD_SPLIT_RE = re.compile(r"\s+(?=[^\s=:：]+[=:：])")
DRY_RUN_BYPASS_EXECUTION_MARKER_ENV = "DRY_RUN_BYPASS_EXECUTION_MARKER"
_LIVE_COMMAND_BINDING_ERRORS = frozenset(
    {
        "invalid live execution command",
        "live execution command strategy release is invalid",
    }
)


def _env_flag_enabled(name: str) -> bool:
    return str(os.environ.get(name, "") or "").strip().lower() in {"1", "true", "yes", "on"}


def _dry_run_bypasses_execution_marker(config: LongBridgeRebalanceConfig) -> bool:
    """Allow dry-run verification to skip same-day marker/report dedup.

    Live ``/run`` is never affected. When enabled, dry-run also skips claiming or
    writing execution markers so verification does not pollute dedup state.
    """
    return bool(getattr(config, "dry_run_only", False)) and _env_flag_enabled(
        DRY_RUN_BYPASS_EXECUTION_MARKER_ENV
    )


def _record_platform_execution_telemetry(
    config: LongBridgeRebalanceConfig,
    execution_result: ExecutionCycleResult,
) -> None:
    profile = str(getattr(config, "strategy_profile", "") or "").strip()
    if not profile:
        return
    execution = dict(execution_result.execution or {})
    portfolio = dict(execution_result.portfolio or {})
    pending_orders = tuple(getattr(execution_result, "pending_orders", ()) or ())
    telemetry_payload = {
        "platform": "longbridge",
        "action_done": bool(execution_result.action_done) and not pending_orders,
        "broker_submission_done": bool(execution_result.action_done),
        "orders_pending_count": len(pending_orders),
        "effective_date": execution.get("effective_date"),
        "signal_date": execution.get("signal_date"),
        "dry_run_only": bool(getattr(config, "dry_run_only", False)),
        "total_equity": portfolio.get("total_strategy_equity") or portfolio.get("total_equity"),
    }
    copy_fuse_telemetry(telemetry_payload, execution)
    try_record_platform_execution(profile, telemetry_payload)


def _plan_portfolio(plan):
    return dict(plan.get("portfolio") or {})


def _plan_execution(plan):
    return dict(plan.get("execution") or {})


def _plan_allocation(plan):
    return dict(plan.get("allocation") or {})


def _noop_sleep(_seconds):
    return None


def _snapshot_session_date(snapshot) -> str:
    value = getattr(snapshot, "as_of", "")
    if hasattr(value, "date"):
        return value.date().isoformat()
    return str(value or "")[:10]


def _is_completed_session_soxl_command(command) -> bool:
    execution = command.intent.get("execution") if isinstance(command.intent, dict) else None
    if (
        not isinstance(execution, dict)
        or str(execution.get("completed_session_date") or "") != command.signal_date
    ):
        return False
    try:
        from longbridge_platform.application.runtime_strategy_adapters import _next_xnys_session_date

        return _next_xnys_session_date(command.signal_date) == command.effective_date
    except (TypeError, ValueError):
        return False


def _is_completed_session_soxl_plan(*, execution: dict, session_date: str, strategy_profile: str) -> bool:
    return (
        strategy_profile == "soxl_soxx_trend_income"
        and str(execution.get("completed_session_date") or "") == str(execution.get("signal_date") or "")
        and str(execution.get("signal_date") or "") < session_date
        and str(execution.get("effective_date") or "") == session_date
    )


def _physical_account_digest(config: LongBridgeRebalanceConfig) -> str:
    return hashlib.sha256(_resolve_physical_account_id(config=config).encode("utf-8")).hexdigest()


def _matching_live_commands(*, config):
    store = getattr(config, "execution_command_store", None)
    if store is None:
        raise RuntimeError("durable live execution command store is required")
    return tuple(
        command
        for command in list_live_execution_commands(store)
        if command.platform == "longbridge"
        and command.account_scope == str(config.execution_state_account_scope or "unknown").lower()
        and command.strategy_profile == str(config.strategy_profile or "unknown").lower()
        and command.execution_mode == "live"
    )


def _validate_live_command_binding(*, command, config) -> tuple[dict, dict]:
    intent = command.intent
    if intent.get("kind") != "longbridge_next_session_live":
        raise ValueError("invalid live execution command")
    if intent.get("physical_account_digest") != _physical_account_digest(config):
        raise ValueError("invalid live execution command")
    if intent.get("runtime_identity_digest") != str(
        config.durable_execution_runtime_identity_digest or ""
    ):
        raise ValueError("invalid live execution command")
    execution = intent.get("execution")
    allocation = intent.get("allocation")
    if not isinstance(execution, dict) or not isinstance(allocation, dict):
        raise ValueError("invalid live execution command")
    expected_release = getattr(config, "expected_strategy_release", None)
    if expected_release is not None:
        verification = validate_execution_command_release_binding(
            command,
            expected_strategy_release=expected_release,
        )
        if not verification.is_valid:
            raise ValueError("live execution command strategy release is invalid")
    if (
        str(execution.get("signal_date") or "") != command.signal_date
        or str(execution.get("effective_date") or "") != command.effective_date
        or str(execution.get("execution_timing_contract") or "")
        != command.execution_timing_contract
        or allocation.get("target_mode") != "value"
    ):
        raise ValueError("invalid live execution command")
    return dict(execution), dict(allocation)


def _record_live_command_outcome(*, command, store, result) -> None:
    pending = tuple(getattr(result, "pending_orders", ()) or ())
    orders = tuple(
        {
            "broker_order_id": str(item.get("broker_order_id") or ""),
            "symbol": str(item.get("symbol") or ""),
            "side": str(item.get("side") or ""),
            "quantity": float(item.get("quantity") or 0.0),
            "submission_status": str(item.get("submission_status") or "").lower(),
        }
        for item in pending
    )
    details = {
        "action_done": bool(getattr(result, "action_done", False)),
        "orders_count": len(pending),
        "orders": orders,
    }
    exec_payload = dict(getattr(result, "execution", {}) or {})
    exec_status = str(exec_payload.get("execution_status") or "").strip().lower()
    if exec_status == "blocked":
        details["execution_status"] = "blocked"
        blocked_reason = str(exec_payload.get("blocked_reason") or "").strip()
        session_guard_reason = str(
            exec_payload.get("session_guard_reason_code") or ""
        ).strip()
        if blocked_reason:
            details["blocked_reason"] = blocked_reason
        if session_guard_reason:
            details["session_guard_reason_code"] = session_guard_reason
        reason_codes = list(
            exec_payload.get("fuse_readback_reason_codes")
            or exec_payload.get("account_new_risk_reason_codes")
            or ()
        )
        # A session refusal is not a FUSE/account-risk reason code, but the
        # command log still has to distinguish close, calendar and clock errors.
        for reason in (session_guard_reason, blocked_reason):
            if reason and reason not in reason_codes:
                reason_codes.append(reason)
        if reason_codes:
            details["reason_codes"] = reason_codes
    if pending and all(str(item.get("submission_status") or "").lower() == "filled" for item in pending):
        for state in (
            ExecutionCommandState.SUBMITTED,
            ExecutionCommandState.ACCEPTED,
            ExecutionCommandState.FILLED,
        ):
            if store.append_event(command, next_state=state, details=details) is None:
                return
        return
    statuses = {item["submission_status"] for item in orders}
    if pending and statuses and statuses <= {"submitted", "accepted"} and all(
        item["broker_order_id"] for item in orders
    ):
        if store.append_event(
            command,
            next_state=ExecutionCommandState.SUBMITTED,
            details=details,
        ) is None:
            return
        if statuses == {"accepted"}:
            store.append_event(
                command,
                next_state=ExecutionCommandState.ACCEPTED,
                details=details,
            )
        return
    next_state = (
        ExecutionCommandState.RECONCILIATION_REQUIRED
        if pending or result.action_done
        else ExecutionCommandState.REJECTED
        if (result.execution.get("no_execute") or exec_status == "blocked")
        else ExecutionCommandState.CANCELLED
    )
    store.append_event(command, next_state=next_state, details=details)


def _reconcile_live_command(*, command, store, trade_context, fetch_order_status) -> None:
    state = store.current_state(command)
    if state not in {
        ExecutionCommandState.SUBMITTED,
        ExecutionCommandState.ACCEPTED,
        ExecutionCommandState.PARTIALLY_FILLED,
        ExecutionCommandState.RECONCILIATION_REQUIRED,
    } or not callable(fetch_order_status):
        return
    events = store.events(command)
    orders = tuple((events[-1].details if events else {}).get("orders") or ())
    if not orders or any(not str(item.get("broker_order_id") or "").strip() for item in orders):
        return
    statuses = []
    for item in orders:
        try:
            payload = fetch_order_status(trade_context, str(item["broker_order_id"]))
        except Exception:
            return
        if not isinstance(payload, dict):
            return
        status = str(payload.get("status") or "").strip().lower().replace("_", "")
        statuses.append(status)
    terminal = {"filled", "cancelled", "canceled", "rejected", "expired"}
    if all(status == "filled" for status in statuses):
        next_state = ExecutionCommandState.FILLED
    elif all(status in terminal for status in statuses):
        next_state = ExecutionCommandState.CANCELLED
    elif any(status in {"partiallyfilled", "partial"} for status in statuses):
        next_state = ExecutionCommandState.PARTIALLY_FILLED
    elif all(status in {"accepted", "new", "submitted"} for status in statuses):
        next_state = ExecutionCommandState.ACCEPTED
    else:
        return
    if next_state is state:
        return
    store.append_event(
        command,
        next_state=next_state,
        details={"orders_count": len(orders), "orders": orders},
        expected_previous_state=state,
    )

def _translator_uses_zh(translator) -> bool:
    return _base_translator_uses_zh(translator)


def _localize_notification_text(text, *, translator):
    return _base_localize_notification_text(text, translator=translator)


def _split_detail_segment(text):
    value = str(text or "").strip()
    if not value:
        return []
    if "=" not in value and ":" not in value and "：" not in value:
        return [value]
    return [part.strip() for part in _DETAIL_FIELD_SPLIT_RE.split(value) if part.strip()]


def _split_labeled_text(text):
    segments = [segment.strip() for segment in str(text or "").split(" | ") if segment.strip()]
    if not segments:
        return []
    lines = [segments[0]]
    for segment in segments[1:]:
        lines.extend(_split_detail_segment(segment))
    return lines


def _append_labeled_text(lines, template_key, value, *, translator, value_key):
    parts = _split_labeled_text(value)
    if not parts:
        return
    lines.append(translator(template_key, **{value_key: parts[0]}))
    lines.extend(f"  - {part}" for part in parts[1:])


def _has_benchmark_context(execution):
    return any(
        float(execution.get(key) or 0.0) > 0.0
        for key in ("benchmark_price", "long_trend_value", "exit_line")
    )


def _build_benchmark_lines(execution, *, translator):
    if not _has_benchmark_context(execution):
        return []
    benchmark_symbol = str(execution.get("benchmark_symbol") or "QQQ")
    benchmark_price = float(execution.get("benchmark_price") or 0.0)
    long_trend_value = float(execution.get("long_trend_value") or 0.0)
    exit_line = float(execution.get("exit_line") or 0.0)
    return [
        translator("benchmark_title", symbol=benchmark_symbol),
        f"  - {translator('benchmark_price', symbol=benchmark_symbol, value=f'{benchmark_price:.2f}')}",
        f"  - {translator('benchmark_ma200', value=f'{long_trend_value:.2f}')}",
        f"  - {translator('benchmark_exit', value=f'{exit_line:.2f}')}",
    ]


def _format_dashboard_text(text) -> str:
    return "\n".join(
        line.rstrip()
        for line in str(text or "").splitlines()
        if line.strip()
    )


def _append_dashboard_lines(lines, *, execution) -> None:
    dashboard_text = _format_dashboard_text(execution.get("dashboard_text"))
    if dashboard_text:
        lines.extend(dashboard_text.splitlines())


def _append_status_lines(lines, *, execution, translator, signal_key):
    status_display = _localize_notification_text(execution.get("status_display"), translator=translator)
    if status_display:
        _append_labeled_text(lines, "market_status", status_display, translator=translator, value_key="status")

    deploy_ratio_text = str(execution.get("deploy_ratio_text") or "").strip()
    if deploy_ratio_text:
        lines.append(translator("risk_position", ratio=deploy_ratio_text))

    income_ratio_text = str(execution.get("income_ratio_text") or "").strip()
    if income_ratio_text:
        lines.append(translator("income_target", ratio=income_ratio_text))

    income_locked_ratio_text = str(execution.get("income_locked_ratio_text") or "").strip()
    if income_locked_ratio_text:
        lines.append(translator("income_locked", ratio=income_locked_ratio_text))

    signal_display = _localize_notification_text(execution.get("signal_display"), translator=translator)
    if signal_display:
        _append_labeled_text(lines, signal_key, signal_display, translator=translator, value_key="msg")

    lines.extend(_build_benchmark_lines(execution, translator=translator))


def _first_detail_line(text) -> str:
    parts = _split_labeled_text(text)
    return parts[0] if parts else ""


def _append_compact_status_lines(lines, *, execution, translator, signal_key):
    status_summary = _first_detail_line(
        _localize_notification_text(execution.get("status_display"), translator=translator)
    )
    if status_summary:
        lines.append(translator("market_status", status=status_summary))

    signal_summary = _first_detail_line(
        _localize_notification_text(execution.get("signal_display"), translator=translator)
    )
    if signal_summary:
        lines.append(translator(signal_key, msg=signal_summary))



def _append_strategy_line(lines, *, strategy_display_name, translator):
    name = str(strategy_display_name or "").strip()
    if name:
        lines.append(translator("strategy_label", name=name))


_localize_notification_text = notification_renderers._localize_notification_text
_format_dashboard_text = notification_renderers._format_dashboard_text
_append_status_lines = notification_renderers._append_status_lines



_FORBIDDEN_LB_ACCOUNT_OWNER_LABELS = frozenset(
    {
        "PAPER",
        "LIVE",
        "HK",
        "SG",
        "US",
        "CN",
        "DEFAULT",
        "CASH",
        "MARGIN",
        "LONGBRIDGE",
    }
)


def _resolve_physical_account_id(*, config) -> str:
    """Resolve an explicit LongBridge physical account id for the account-owner fence.

    LongBridge public APIs do not expose a stable account number, so ownership
    fencing requires an explicit configured id. Region/channel labels are rejected.
    """
    account_id = str(getattr(config, "physical_account_id", "") or "").strip()
    if not account_id:
        raise RuntimeError(
            "LongBridge account owner fence requires LONGBRIDGE_PHYSICAL_ACCOUNT_ID "
            "(refusing region/channel labels as substitutes)"
        )
    upper = account_id.upper()
    scope = str(getattr(config, "execution_state_account_scope", "") or "").strip().upper()
    if upper in _FORBIDDEN_LB_ACCOUNT_OWNER_LABELS or (scope and upper == scope):
        raise RuntimeError(
            "LongBridge account owner fence requires a physical account id; "
            f"refusing label={account_id!r}"
        )
    return account_id


def _build_execution_marker_key(*, config: LongBridgeRebalanceConfig, execution: dict) -> str:
    if not getattr(config, "execution_dedup_enabled", False):
        return ""
    execution_mode = "paper" if bool(getattr(config, "dry_run_only", False)) else "live"
    return build_execution_marker_key(
        platform="longbridge",
        strategy_profile=getattr(config, "strategy_profile", "") or "unknown",
        account_scope=getattr(config, "execution_state_account_scope", "") or "unknown",
        execution_mode=execution_mode,
        signal_date=execution.get("signal_date"),
        effective_date=execution.get("effective_date"),
        execution_timing_contract=execution.get("execution_timing_contract"),
    )


def _execution_already_recorded_message(*, config: LongBridgeRebalanceConfig, marker_key: str, execution: dict) -> str:
    message = config.translator(
        "execution_already_recorded",
        marker=marker_key,
        signal_date=str(execution.get("signal_date") or ""),
        effective_date=str(execution.get("effective_date") or ""),
    )
    if not message or message == "execution_already_recorded":
        message = f"Execution already recorded for signal={execution.get('signal_date')} effective={execution.get('effective_date')}"
    return message


def _direct_live_routing_requires_durable_command(*, execution: dict, dry_run_only: bool) -> bool:
    """Fail closed when a direct live cycle carries a next-session decision.

    The direct cycle has no durable command consumer, so it cannot safely hold
    an immutable signal until its effective session.  Paper previews remain
    available for staged validation, but a live broker path must not route a
    decision whose explicit effective date differs from its signal date.
    """
    if dry_run_only:
        return False
    effective_date = str(execution.get("effective_date") or "").strip()
    signal_date = str(execution.get("signal_date") or "").strip()
    return bool(effective_date) and (not signal_date or effective_date != signal_date)


def _durable_command_required_message(*, execution: dict) -> str:
    return (
        "Direct live routing blocked because the strategy decision is not effective in the "
        "signal session; a durable execution command and reconciliation path is required. "
        f"signal_date={execution.get('signal_date') or ''} "
        f"effective_date={execution.get('effective_date') or ''}"
    )


def _account_identity_blocked_message(*, findings: tuple[str, ...]) -> str:
    detail = ", ".join(findings) or "account_identity_blocked"
    return f"Broker orders blocked by account identity gate: {detail}"


def _evaluate_execution_account_identity(
    *,
    runtime: LongBridgeRebalanceRuntime,
    config: LongBridgeRebalanceConfig,
    trade_context,
):
    policy = getattr(config, "account_identity_policy", None)
    if policy is None:
        policy = AccountIdentityPolicy()
    if not isinstance(policy, AccountIdentityPolicy):
        policy = AccountIdentityPolicy.from_mapping(policy)
    if not policy.is_configured:
        return None
    observer = getattr(runtime, "account_identity_observer", None)
    observation = observer(trade_context) if callable(observer) else None
    return evaluate_account_identity(
        expected_platform_id=getattr(
            config,
            "account_identity_expected_platform_id",
            "longbridge",
        ),
        policy=policy,
        observation=observation,
    )


def _has_notification_attention(*, config, result: ExecutionCycleResult) -> bool:
    """Read structured cycle facts without changing execution or gate dedup."""
    if getattr(config, "notification_attention_reason_codes", ()) or getattr(
        result, "notification_attention_reason_codes", ()
    ):
        return True
    for scope in (result.execution, result.allocation):
        if any(scope.get(key) for key in (
            "error", "errors", "fail_reason", "blocked_reason", "execution_blocked_reason",
            "plugin_error", "data_error", "persistence_error", "report_persistence_error",
            "reconciliation_required", "pending_reconciliation",
            "account_identity_blocked",
        )):
            return True
        command = scope.get("durable_live_execution_command") or {}
        command_status = str(command.get("status") or "").strip().upper()
        if command_status and command_status not in {"QUEUED", "ALREADY_QUEUED"}:
            return True
        if scope.get("direct_live_routing_blocked") and not (
            scope.get("heartbeat_execution_state") == "waiting_window"
            and command_status in {"QUEUED", "ALREADY_QUEUED"}
        ):
            return True
        for key in ("execution_status", "heartbeat_execution_state"):
            status = str(scope.get(key) or "").strip().lower()
            if status == "waiting_window":
                if command_status not in {"QUEUED", "ALREADY_QUEUED"}:
                    return True
            elif status not in {
                "", "no_op", "no_action", "completed", "executed", "dry_run",
                "dry_run_completed", "already_recorded",
            }:
                if (
                    key == "execution_status"
                    and status == "blocked"
                    and scope.get("account_new_risk_gate_attention_notified")
                ):
                    continue
                return True
        if str(scope.get("risk_gate") or "").strip().upper() in {
            "REJECT", "REJECTED", "BLOCK", "BLOCKED", "DENY", "DENIED"
        }:
            return True
        flags = scope.get("risk_flags") or ()
        if isinstance(flags, str):
            flags = (flags,)
        if any(str(flag).startswith("rejected:") for flag in flags):
            return True
        if scope.get("no_execute") or "no_execute" in flags:
            # This explicit research contract is a normal non-execution lane.
            # A bare/unknown no_execute is not evidence of a healthy cycle.
            if not (scope.get("no_order") is True and scope.get("execution_authorized") is False):
                return True
    return False


def _should_publish_no_order_notification(*, config, result: ExecutionCycleResult) -> bool:
    if _has_notification_attention(config=config, result=result):
        return True
    return not bool(getattr(config, "dry_run_only", False)) and bool(
        getattr(config, "notify_no_trade_cycles", False)
    )


def _should_record_execution_marker(*, result: ExecutionCycleResult, config: LongBridgeRebalanceConfig) -> bool:
    if not getattr(config, "execution_dedup_enabled", False):
        return False
    if bool(getattr(config, "dry_run_only", False)) and tuple(getattr(result, "dry_run_orders", ()) or ()):
        return True
    return bool(getattr(result, "action_done", False) or getattr(result, "pending_orders", ()))


def _record_execution_marker(
    *,
    config: LongBridgeRebalanceConfig,
    marker_key: str,
    result: ExecutionCycleResult,
    notify_issue,
) -> None:
    store = getattr(config, "execution_state_store", None)
    if not store or not marker_key:
        return
    try:
        record = store.record_outcome if result.pending_orders else store.record_marker
        record(
            marker_key,
            metadata={
                "strategy_profile": getattr(config, "strategy_profile", ""),
                "account_scope": getattr(config, "execution_state_account_scope", ""),
                "dry_run_only": bool(getattr(config, "dry_run_only", False)),
                "action_done": bool(getattr(result, "action_done", False)),
                "dry_run_orders_count": len(tuple(getattr(result, "dry_run_orders", ()) or ())),
                "pending_orders_count": len(tuple(getattr(result, "pending_orders", ()) or ())),
                "pending_orders": list(result.pending_orders),
                "signal_date": str(dict(getattr(result, "execution", {}) or {}).get("signal_date") or ""),
                "effective_date": str(dict(getattr(result, "execution", {}) or {}).get("effective_date") or ""),
            },
        )
    except Exception:
        try:
            notify_issue("Execution marker write failed", "execution_outcome_persistence_failed")
        except Exception:
            print("order_notification_failed", flush=True)



def _defer_cycle_notification(result, *, config):
    from longbridge_platform.notifications.digest_snapshot.digest_routing import defer_routine_cycle_to_digest
    evidence = {**dict(result.allocation or {}), **dict(result.execution or {})}
    evidence.setdefault("execution_status", "completed" if result.action_done else "no_action")
    evidence["orders_pending_count"] = len(tuple(getattr(result, "pending_orders", ()) or ()))
    orders = tuple(getattr(result, "submitted_orders", ()) or ())
    return not config.dry_run_only and defer_routine_cycle_to_digest(
        evidence, submitted_order_count=len(orders), submitted_orders=orders)


def run_strategy(
    *,
    runtime: LongBridgeRebalanceRuntime,
    config: LongBridgeRebalanceConfig,
):
    if validation_cycle_observation.current() is not None:
        if not getattr(config, "dry_run_only", False) or any(
            getattr(config, name, False)
            for name in (
                "strategy_risk_state_paper_enabled",
                "durable_execution_command_paper_enabled",
                "durable_execution_command_live_enabled",
            )
        ):
            raise RuntimeError("validation_side_effect_enabled")
        store = getattr(config, "execution_state_store", None)
        if (
            not getattr(config, "execution_dedup_enabled", False)
            or _dry_run_bypasses_execution_marker(config)
            or not callable(getattr(store, "has_marker", None))
            or not callable(getattr(store, "has_prior_execution_report", None))
        ):
            raise RuntimeError("validation_journal_unavailable")
    print(config.with_prefix(f"[{datetime.now()}] Starting strategy..."), flush=True)
    notification_publisher = NotificationPublisher(
        log_message=lambda message: print(config.with_prefix(message), flush=True),
        send_message=runtime.notifications.send_text,
    )
    quote_context, trade_context, indicators = runtime.bootstrap()
    market_data_port = runtime.market_data_port_factory(quote_context)
    execution_port = runtime.execution_port_factory(trade_context)
    account_identity_decision = _evaluate_execution_account_identity(
        runtime=runtime,
        config=config,
        trade_context=trade_context,
    )
    if account_identity_decision is not None:
        execution_port = AccountIdentityGuardedExecutionPort(
            delegate=execution_port,
            decision=account_identity_decision,
        )

    def load_plan(*, current_snapshot):
        current_snapshot = attach_strategy_plugin_metadata(
            current_snapshot,
            getattr(config, "strategy_plugin_signals", ()) or (),
        )
        current_plan = runtime.resolve_rebalance_plan(
            indicators=indicators,
            snapshot=current_snapshot,
        )
        current_portfolio = _plan_portfolio(current_plan)
        attach_snapshot_fuse_metadata(current_portfolio, current_snapshot)
        current_execution = _plan_execution(current_plan)
        current_allocation = _plan_allocation(current_plan)
        if current_allocation.get("target_mode") != "value":
            raise ValueError("LongBridgePlatform requires allocation.target_mode=value")
        return current_plan, current_portfolio, current_execution, current_allocation

    portfolio_port = runtime.portfolio_port_factory(quote_context, trade_context)

    frozen_execution = None
    frozen_allocation = None

    def fetch_replanned_state():
        current_snapshot = portfolio_port.get_portfolio_snapshot()
        if live_command_claimed and frozen_execution is not None and frozen_allocation is not None:
            return_plan = runtime.resolve_frozen_rebalance_plan(
                allocation=frozen_allocation,
                execution=frozen_execution,
                snapshot=current_snapshot,
            )
            current_portfolio = _plan_portfolio(return_plan)
            attach_snapshot_fuse_metadata(current_portfolio, current_snapshot)
            return (
                return_plan,
                current_portfolio,
                _plan_execution(return_plan),
                _plan_allocation(return_plan),
            )
        return load_plan(current_snapshot=current_snapshot)

    live_command = None
    live_command_claimed = False
    live_command_blocked = False
    live_command_waiting = False
    live_command_risk_blocked = False
    live_command_observation = None
    live_command_enabled = bool(getattr(config, "durable_execution_command_live_enabled", False))
    matching_commands = ()
    if live_command_enabled:
        if not getattr(config, "durable_live_execution_session_authorized", False):
            raise RuntimeError("durable live execution requires an open exchange session")
        matching_commands = _matching_live_commands(config=config)
        terminal_states = {
            ExecutionCommandState.FILLED,
            ExecutionCommandState.CANCELLED,
            ExecutionCommandState.REJECTED,
        }
        unresolved_matching_commands = []
        for command in matching_commands:
            if config.execution_command_store.current_state(command) in terminal_states:
                continue
            try:
                _validate_live_command_binding(command=command, config=config)
            except ValueError as exc:
                if str(exc) not in _LIVE_COMMAND_BINDING_ERRORS:
                    raise
                message = config.translator("issue_durable_execution_binding_invalid")
                runtime.notify_issue(
                    config.translator("issue_durable_execution_blocked_title"), message
                )
                blocked_execution = {
                    "execution_status": "blocked",
                    "blocked_reason": "durable_live_execution_command_binding_invalid",
                    "heartbeat_execution_state": "blocked",
                    "durable_live_execution_command": {
                        "command_id": command.command_id,
                        "status": "BLOCKED_INVALID_BINDING",
                        "effective_date": command.effective_date,
                    },
                }
                notification_publisher.publish(
                    notification_renderers.render_heartbeat_notification(
                        execution=blocked_execution,
                        skip_logs=(),
                        note_logs=(),
                        translator=config.translator,
                        separator=config.separator,
                        strategy_display_name=config.strategy_display_name,
                        dry_run_only=config.dry_run_only,
                        extra_notification_lines=config.extra_notification_lines,
                        title_key=config.notification_title_key or "heartbeat_title",
                    )
                )
                return ExecutionCycleResult(
                    plan={},
                    portfolio={},
                    execution=blocked_execution,
                    allocation={},
                    logs=(),
                    skip_logs=(),
                    note_logs=(message,),
                    action_done=False,
                )
            unresolved_matching_commands.append(command)
        for command in unresolved_matching_commands:
            _reconcile_live_command(
                command=command, store=config.execution_command_store,
                trade_context=trade_context, fetch_order_status=runtime.fetch_order_status,
            )
    # Reconciliation precedes this fresh account read; never size from a snapshot
    # captured before an old order was confirmed filled.
    initial_snapshot = portfolio_port.get_portfolio_snapshot()
    selected_plan = None
    if live_command_enabled:
        session_date = _snapshot_session_date(initial_snapshot)
        terminal = {ExecutionCommandState.FILLED, ExecutionCommandState.CANCELLED, ExecutionCommandState.REJECTED}
        states = {c.command_id: config.execution_command_store.current_state(c) for c in matching_commands}
        unresolved_before_enqueue = tuple(c for c in matching_commands if states[c.command_id] not in terminal)
        completed_session_path = str(config.strategy_profile or "") == "soxl_soxx_trend_income"
        if completed_session_path:
            # A same-day consumer is safe only for commands minted with the
            # completed-session marker. Old future-dated commands remain
            # immutable and are blocked rather than reinterpreted as fresh.
            current_session_commands = tuple(
                c for c in matching_commands if c.effective_date == session_date
            )
            terminal_today = tuple(c for c in current_session_commands if states[c.command_id] in terminal)
            unsafe_due = tuple(
                c for c in unresolved_before_enqueue
                if c.effective_date == session_date and not _is_completed_session_soxl_command(c)
            )
            today_commands = tuple(
                c for c in unresolved_before_enqueue
                if c.effective_date == session_date and _is_completed_session_soxl_command(c)
            )
            if terminal_today:
                # A command already ended in this session remains its own
                # immutable record. Do not evaluate a changed target or mint a
                # replacement decision for the same session.
                live_command = terminal_today[0]
                live_command_blocked = True
            elif unsafe_due:
                live_command = unsafe_due[0]
                live_command_blocked = True
            elif not today_commands:
                selected_plan = load_plan(current_snapshot=initial_snapshot)
                _, _, signal_execution, signal_allocation = selected_plan
                if not _is_completed_session_soxl_plan(
                    execution=signal_execution,
                    session_date=session_date,
                    strategy_profile=str(config.strategy_profile or ""),
                ):
                    raise RuntimeError("production SOXL live signal requires a completed session proof")
                if _execution_is_blocked(
                    plan=selected_plan[0], execution=signal_execution, allocation=signal_allocation,
                ):
                    live_command_blocked = live_command_risk_blocked = True
                    signal_execution["no_execute"] = True
                else:
                    produced = enqueue_live_execution_command(
                        enabled=True, dry_run_only=config.dry_run_only,
                        store=config.execution_command_store, platform="longbridge",
                        account_scope=str(config.execution_state_account_scope or "unknown"),
                        strategy_profile=str(config.strategy_profile or "unknown"),
                        physical_account_id=_resolve_physical_account_id(config=config),
                        runtime_identity_digest=config.durable_execution_runtime_identity_digest,
                        execution=signal_execution, allocation=signal_allocation,
                        strategy_release=getattr(config, "expected_strategy_release", None),
                    )
                    command, created = produced
                    matching_commands = (*matching_commands, command)
                    today_commands = (command,)
                    live_command_observation = {
                        "command_id": command.command_id, "status": "QUEUED" if created else "ALREADY_QUEUED",
                        "effective_date": command.effective_date,
                    }
            else:
                live_command_observation = {
                    "command_id": today_commands[0].command_id, "status": "ALREADY_QUEUED",
                    "effective_date": today_commands[0].effective_date,
                }
        else:
            # Existing non-SOXL and V7 queues retain their next-session flow.
            today_commands = tuple(c for c in matching_commands if c.signal_date == session_date)
            if not today_commands:
                selected_plan = load_plan(current_snapshot=initial_snapshot)
                _, _, signal_execution, signal_allocation = selected_plan
                if str(signal_execution.get("signal_date") or "") != session_date:
                    raise RuntimeError("live signal session does not match fresh account session")
                if not str(signal_execution.get("effective_date") or "") > session_date:
                    raise RuntimeError("durable live signal must target a future session")
                if _execution_is_blocked(
                    plan=selected_plan[0], execution=signal_execution, allocation=signal_allocation,
                ):
                    live_command_blocked = live_command_risk_blocked = True
                    signal_execution["no_execute"] = True
                else:
                    produced = enqueue_live_execution_command(
                        enabled=True, dry_run_only=config.dry_run_only,
                        store=config.execution_command_store, platform="longbridge",
                        account_scope=str(config.execution_state_account_scope or "unknown"),
                        strategy_profile=str(config.strategy_profile or "unknown"),
                        physical_account_id=_resolve_physical_account_id(config=config),
                        runtime_identity_digest=config.durable_execution_runtime_identity_digest,
                        execution=signal_execution, allocation=signal_allocation,
                        strategy_release=getattr(config, "expected_strategy_release", None),
                    )
                    command, created = produced
                    matching_commands = (*matching_commands, command)
                    today_commands = (command,)
                    live_command_observation = {
                        "command_id": command.command_id, "status": "QUEUED" if created else "ALREADY_QUEUED",
                        "effective_date": command.effective_date,
                    }
            else:
                live_command_observation = {
                    "command_id": today_commands[0].command_id, "status": "ALREADY_QUEUED",
                    "effective_date": today_commands[0].effective_date,
                }
        states = {c.command_id: config.execution_command_store.current_state(c) for c in matching_commands}
        unresolved = tuple(c for c in matching_commands if states[c.command_id] not in terminal)
        due = tuple(c for c in unresolved if c.is_due_on(session_date))
        prior_unresolved = tuple(c for c in unresolved if (
            states[c.command_id] is not ExecutionCommandState.QUEUED or c.effective_date < session_date
        ))
        if live_command_blocked or prior_unresolved or len(due) > 1 or len(today_commands) > 1:
            blocked_commands = prior_unresolved or due or today_commands
            live_command = live_command or (blocked_commands[0] if blocked_commands else None)
            live_command_blocked = True
        elif due:
            live_command = due[0]
        elif unresolved:
            live_command = unresolved[0]
            live_command_blocked = True
            live_command_waiting = True
        if live_command is not None:
            frozen_execution, frozen_allocation = _validate_live_command_binding(command=live_command, config=config)
            resolver = runtime.resolve_frozen_rebalance_plan
            if not callable(resolver):
                raise RuntimeError("frozen live decision resolver is required")
            frozen_plan = resolver(allocation=frozen_allocation, execution=frozen_execution, snapshot=initial_snapshot)
            frozen_portfolio = _plan_portfolio(frozen_plan)
            attach_snapshot_fuse_metadata(frozen_portfolio, initial_snapshot)
            selected_plan = (frozen_plan, frozen_portfolio, _plan_execution(frozen_plan), _plan_allocation(frozen_plan))
            if not live_command_blocked:
                if _execution_is_blocked(
                    plan=frozen_plan, execution=selected_plan[2], allocation=selected_plan[3],
                ):
                    live_command_blocked = live_command_risk_blocked = True
                    selected_plan[2]["no_execute"] = True
                else:
                    claim = config.execution_command_store.claim_due(
                        live_command, as_of_date=session_date, claimant=str(config.strategy_profile),
                    )
                    live_command_claimed = claim is not None
                    live_command_blocked = not live_command_claimed
    if selected_plan is None:
        selected_plan = load_plan(current_snapshot=initial_snapshot)
    plan, portfolio, execution, allocation = selected_plan
    if live_command_observation is not None:
        execution["durable_live_execution_command"] = live_command_observation
    account_identity_blocked = bool(
        account_identity_decision is not None
        and not account_identity_decision.broker_write_allowed
    )
    if account_identity_decision is not None:
        execution["account_identity"] = account_identity_decision.to_receipt()
        if account_identity_decision.would_block:
            print(
                config.with_prefix(
                    "account_identity_gate "
                    f"enforcement={account_identity_decision.policy.enforcement.value} "
                    f"findings={','.join(account_identity_decision.findings)}"
                ),
                flush=True,
            )
    if account_identity_blocked:
        execution["account_identity_blocked"] = True
        execution["account_identity_block_reason"] = "account_identity_verification_failed"
    paper_strategy_risk_state_observation = record_paper_strategy_risk_state_transition(
        enabled=bool(getattr(config, "strategy_risk_state_paper_enabled", False)),
        dry_run_only=bool(getattr(config, "dry_run_only", False)),
        store=getattr(config, "strategy_risk_state_store", None),
        transition_payload=execution.get("strategy_risk_state_transition"),
        expected_strategy_profile=str(getattr(config, "strategy_profile", "") or "unknown"),
        expected_account_scope=str(getattr(config, "execution_state_account_scope", "") or "unknown"),
    )
    if paper_strategy_risk_state_observation is not None:
        execution["strategy_risk_state"] = paper_strategy_risk_state_observation
    paper_command_observation = enqueue_paper_execution_command(
        enabled=bool(getattr(config, "durable_execution_command_paper_enabled", False))
        and not _execution_is_blocked(plan=plan, execution=execution, allocation=allocation),
        dry_run_only=bool(getattr(config, "dry_run_only", False)),
        store=getattr(config, "execution_command_store", None),
        platform="longbridge",
        account_scope=str(getattr(config, "execution_state_account_scope", "") or "unknown"),
        strategy_profile=str(getattr(config, "strategy_profile", "") or "unknown"),
        execution=execution,
        allocation=allocation,
        runtime_release_receipt=getattr(config, "runtime_release_receipt", None),
        expected_strategy_release=getattr(config, "expected_strategy_release", None),
        paper_risk_admission_receipt=getattr(config, "paper_risk_admission_receipt", None),
    )
    if paper_command_observation is not None:
        execution["durable_execution_command"] = paper_command_observation

    execution_marker_key = _build_execution_marker_key(config=config, execution=execution)
    if validation_cycle_observation.current() is not None and not execution_marker_key:
        raise RuntimeError("validation_journal_unavailable")
    execution_state_store = getattr(config, "execution_state_store", None)
    direct_live_routing_blocked = (
        _direct_live_routing_requires_durable_command(
        execution=execution,
        dry_run_only=bool(getattr(config, "dry_run_only", False)),
        )
        and not live_command_claimed
    )
    if direct_live_routing_blocked:
        execution["direct_live_routing_blocked"] = True
        execution["direct_live_routing_block_reason"] = "durable_execution_command_required"
    if (
        account_identity_blocked
        or (direct_live_routing_blocked and not live_command_waiting)
        or (live_command_blocked and not live_command_waiting)
        or str(execution.get("execution_status") or "").strip().lower() == "blocked"
    ):
        execution["heartbeat_execution_state"] = "blocked"
    elif live_command_waiting:
        execution["heartbeat_execution_state"] = "waiting_window"
    execution_already_recorded = (
        direct_live_routing_blocked or account_identity_blocked or live_command_blocked
    )
    live_command_deduplicated = False
    dry_run_bypass_marker = _dry_run_bypasses_execution_marker(config)
    if dry_run_bypass_marker:
        print(
            config.with_prefix(
                "Dry-run bypassing execution marker "
                f"({DRY_RUN_BYPASS_EXECUTION_MARKER_ENV}=true); no marker claim/write this cycle"
            ),
            flush=True,
        )
    elif not execution_already_recorded and execution_marker_key and execution_state_store:
        try:
            execution_already_recorded = bool(execution_state_store.has_marker(execution_marker_key))
            live_command_deduplicated = execution_already_recorded
        except Exception as exc:
            if validation_cycle_observation.current() is not None:
                raise RuntimeError("validation_journal_read_failed") from None
            detail = (
                "execution_marker_read_failed"
                if live_command_claimed
                else f"Marker: {execution_marker_key}\n{type(exc).__name__}: {exc}"
            )
            runtime.notify_issue(
                "Execution marker read failed",
                detail,
            )
            if live_command_claimed:
                execution_already_recorded = True
        if not execution_already_recorded and hasattr(execution_state_store, "has_prior_execution_report"):
            try:
                report_reader = execution_state_store.has_prior_execution_report
                if validation_cycle_observation.current() is not None:
                    report_reader = partial(
                        validation_cycle_observation.strict_prior_report_exists, execution_state_store,
                        report_base_dir=validation_cycle_observation.current().report_base_dir,
                    )
                execution_already_recorded = bool(
                    report_reader(
                        platform="longbridge",
                        strategy_profile=getattr(config, "strategy_profile", "") or "unknown",
                        account_scope=getattr(config, "execution_state_account_scope", "") or "unknown",
                        signal_date=execution.get("signal_date"),
                        effective_date=execution.get("effective_date"),
                        dry_run_only=bool(getattr(config, "dry_run_only", False)),
                    )
                )
                live_command_deduplicated = execution_already_recorded
            except Exception as exc:
                if validation_cycle_observation.current() is not None:
                    if isinstance(exc, RuntimeError) and str(exc) == "validation_journal_empty":
                        raise RuntimeError("validation_journal_empty") from None
                    raise RuntimeError("validation_journal_read_failed") from None
                detail = (
                    "execution_report_dedup_read_failed"
                    if live_command_claimed
                    else f"Marker: {execution_marker_key}\n{type(exc).__name__}: {exc}"
                )
                runtime.notify_issue(
                    "Execution report dedup read failed",
                    detail,
                )
                if live_command_claimed:
                    execution_already_recorded = True

    if execution_already_recorded:
        if account_identity_blocked:
            message = _account_identity_blocked_message(
                findings=tuple(account_identity_decision.findings),
            )
            runtime.notify_issue("Account identity gate blocked broker orders", message)
        elif live_command_waiting:
            message = "Durable live execution command queued; waiting for its effective trading session"
        elif live_command_risk_blocked:
            message = "Final risk approval unavailable; durable execution command unchanged"
            runtime.notify_issue("Durable live execution risk blocked", message)
        elif live_command_blocked:
            message = config.translator("issue_durable_execution_unresolved")
            runtime.notify_issue(
                config.translator("issue_durable_execution_blocked_title"), message
            )
        elif direct_live_routing_blocked:
            message = _durable_command_required_message(execution=execution)
            runtime.notify_issue("Next-session execution blocked", message)
        else:
            message = _execution_already_recorded_message(
                config=config,
                marker_key=execution_marker_key,
                execution=execution,
            )
        print(config.with_prefix(message), flush=True)
        execution_result = ExecutionCycleResult(
            plan=plan,
            portfolio=portfolio,
            execution=execution,
            allocation=allocation,
            logs=(),
            skip_logs=(),
            note_logs=(message,),
            action_done=False,
        )
        if live_command_claimed and live_command is not None and live_command_deduplicated:
            try:
                _record_live_command_outcome(
                    command=live_command,
                    store=config.execution_command_store,
                    result=execution_result,
                )
            except Exception:
                runtime.notify_issue(
                    "Durable live execution outcome write failed",
                    "durable_live_execution_outcome_persistence_failed",
                )
    else:
        if not config.dry_run_only:
            delegate = execution_port
            execution_claim_attempted = False
            execution_claim_acquired = False

            def submit_claimed_order(order_intent):
                nonlocal execution_claim_attempted, execution_claim_acquired
                rejected = ExecutionReport(
                    symbol=order_intent.symbol, side=order_intent.side,
                    quantity=order_intent.quantity, status="rejected",
                )
                # Claim only when an order is ready; failed claims are never retried in this cycle.
                if not execution_claim_attempted:
                    execution_claim_attempted = True
                    if config.execution_dedup_enabled and execution_marker_key and execution_state_store is not None:
                        account_id = _resolve_physical_account_id(config=config)
                        owner_id = str(getattr(config, "strategy_profile", "") or "").strip() or "unknown"
                        try:
                            owner_claim = claim_account_owner(
                                execution_state_store,
                                broker="longbridge",
                                account_id=account_id,
                                owner_id=owner_id,
                                metadata={
                                    "platform": "longbridge",
                                    "strategy_profile": owner_id,
                                    "dry_run_only": bool(getattr(config, "dry_run_only", False)),
                                },
                            )
                        except Exception:
                            return rejected
                        if not owner_claim.allowed:
                            return rejected
                        try:
                            execution_claim_acquired = bool(execution_state_store.claim_marker(
                                execution_marker_key,
                                metadata={
                                    "platform": "longbridge", "strategy_profile": config.strategy_profile,
                                    "order_intent": {
                                        "symbol": order_intent.symbol, "side": order_intent.side,
                                        "quantity": order_intent.quantity, "order_type": order_intent.order_type,
                                        "limit_price": order_intent.limit_price,
                                    },
                                },
                            ))
                        except Exception:
                            return rejected
                if not execution_claim_acquired:
                    return rejected
                return delegate.submit_order(order_intent)

            execution_port = CallableExecutionPort(submit_claimed_order)
        # Fetch per-symbol board-lot sizes for HK stocks so quantity
        # flooring uses the correct lot_size (e.g. 100, 200) instead of 1.
        _lot_sizes: dict[str, int] = {}
        if config.symbol_suffix == ".HK":
            _candidates = [
                f"{str(s).strip().upper()}{config.symbol_suffix}"
                for s in allocation.get("strategy_symbols", [])
                if str(s).strip()
            ]
            if _candidates:
                try:
                    _lot_sizes = fetch_lot_sizes(quote_context, _candidates)
                except Exception:
                    _lot_sizes = {}
        execution_result = execute_rebalance_cycle(
            trade_context=trade_context,
            plan=plan,
            portfolio=portfolio,
            execution=execution,
            allocation=allocation,
            fetch_replanned_state=fetch_replanned_state,
            market_data_port=market_data_port,
            estimate_max_purchase_quantity=runtime.estimate_max_purchase_quantity,
            execution_port=execution_port,
            fetch_order_status=runtime.fetch_order_status,
            post_submit_order=runtime.post_submit_order,
            notify_issue=runtime.notify_issue,
            translator=config.translator,
            with_prefix=config.with_prefix,
            limit_sell_discount=config.limit_sell_discount,
            limit_buy_premium=config.limit_buy_premium,
            limit_buy_premium_by_symbol=config.limit_buy_premium_by_symbol,
            dry_run_only=config.dry_run_only,
            symbol_suffix=config.symbol_suffix,
            post_sell_refresh_attempts=config.post_sell_refresh_attempts,
            post_sell_refresh_interval_sec=config.post_sell_refresh_interval_sec,
            sleeper=config.sleeper or _noop_sleep,
            min_order_notional_usd=config.min_order_notional_usd,
            safe_haven_cash_substitute_threshold_usd=config.safe_haven_cash_substitute_threshold_usd,
            cash_only_execution=config.cash_only_execution,
            fractional_buy_execution=config.fractional_buy_execution,
            buy_quantity_step=config.buy_quantity_step,
            lot_sizes=_lot_sizes or None,
            notional_buy_compat_mode=config.notional_buy_compat_mode,
        )
        if not dry_run_bypass_marker and _should_record_execution_marker(result=execution_result, config=config):
            if validation_cycle_observation.current() is not None:
                raise RuntimeError("validation_marker_write_blocked")
            _record_execution_marker(
                config=config,
                marker_key=execution_marker_key,
                result=execution_result,
                notify_issue=runtime.notify_issue,
            )
        if live_command_claimed and live_command is not None:
            try:
                _record_live_command_outcome(
                    command=live_command,
                    store=config.execution_command_store,
                    result=execution_result,
                )
            except Exception:
                runtime.notify_issue(
                    "Durable live execution outcome write failed",
                    "durable_live_execution_outcome_persistence_failed",
                )
    execution = execution_result.execution
    execution["cash_only_execution"] = bool(getattr(config, "cash_only_execution", True))
    execution["signal_snapshot"] = build_signal_snapshot(
        platform="longbridge",
        strategy_profile=config.strategy_profile,
        execution={
            **execution,
            "latest_price_source": "longbridge_candlesticks",
        },
        allocation=execution_result.allocation,
    )
    logs = list(execution_result.logs)
    skip_logs = list(execution_result.skip_logs)
    note_logs = list(execution_result.note_logs)
    action_done = execution_result.action_done
    pending_orders = tuple(getattr(execution_result, "pending_orders", ()) or ())
    # Display-only evidence from this cycle's existing initial broker read.
    # Share it with the cycle notification and report; never fetch another balance.
    account_snapshot = (getattr(initial_snapshot, "metadata", {}) or {}).get("heartbeat_account_snapshot")
    execution.pop("heartbeat_account_snapshot", None)
    if isinstance(account_snapshot, dict):
        execution["heartbeat_account_snapshot"] = dict(account_snapshot)
    position_currency_by_symbol = (getattr(initial_snapshot, "metadata", {}) or {}).get(
        "position_currency_by_symbol"
    )
    if isinstance(position_currency_by_symbol, dict):
        execution["position_currency_by_symbol"] = dict(position_currency_by_symbol)

    from longbridge_platform.notifications.unified import prepare_cycle
    routine_to_digest, notification_publisher = prepare_cycle(
        execution_result, config=config, publisher=notification_publisher,
        notify_issue=lambda title, detail: runtime.notifications.send_text(f"{title}\n{detail}"),
    )
    if routine_to_digest:
        print(config.with_prefix("notification_suppressed reason=daily_digest"), flush=True)
    elif pending_orders:
        try:
            notification_publisher.publish(
                notification_renderers.render_rebalance_notification(
                    execution=execution,
                    logs=logs,
                    skip_logs=skip_logs,
                    note_logs=note_logs,
                    translator=config.translator,
                    separator=config.separator,
                    strategy_display_name=config.strategy_display_name,
                    dry_run_only=config.dry_run_only,
                    extra_notification_lines=config.extra_notification_lines,
                    title_key="pending_order_title",
                )
            )
        except Exception:
            print("pending_order_notification_failed", flush=True)
    elif action_done and not config.dry_run_only:
        notification_publisher.publish(
            notification_renderers.render_rebalance_notification(
                execution=execution,
                logs=logs,
                skip_logs=skip_logs,
                note_logs=note_logs,
                translator=config.translator,
                separator=config.separator,
                strategy_display_name=config.strategy_display_name,
                dry_run_only=config.dry_run_only,
                extra_notification_lines=config.extra_notification_lines,
                title_key=config.notification_title_key or "rebalance_title",
            )
        )
    elif _should_publish_no_order_notification(config=config, result=execution_result):
        notification_publisher.publish(
            notification_renderers.render_heartbeat_notification(
                execution=execution,
                skip_logs=skip_logs,
                note_logs=note_logs,
                translator=config.translator,
                separator=config.separator,
                strategy_display_name=config.strategy_display_name,
                dry_run_only=config.dry_run_only,
                extra_notification_lines=config.extra_notification_lines,
                title_key=config.notification_title_key or "heartbeat_title",
            )
        )
    else:
        print(config.with_prefix("notification_suppressed reason=healthy_no_order_cycle"), flush=True)
    if validation_cycle_observation.current() is None:
        _record_platform_execution_telemetry(config, execution_result)
    return execution_result
