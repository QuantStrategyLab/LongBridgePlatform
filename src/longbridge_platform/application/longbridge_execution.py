from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from longbridge_platform.application.account_new_risk_gate_support import (
    evaluate_cycle_new_risk_admission,
    get_cycle_snapshot,
    is_effective_new_risk_gate_enabled,
    new_risk_buy_prohibited,
)
from quant_platform_kit.common.models import ExecutionReport

_qpk_submit_order = None

# The adapter that owns the execution port binds its ``require_open_now`` for the
# duration of one submit, so the check can run after the FUSE/risk readback even
# though ``submit_order_fn`` has no port-specific signature.
_CURRENT_PRE_PLACE_CHECK: ContextVar[Callable[[], Any] | None] = ContextVar(
    "longbridge_pre_place_check", default=None
)


@contextmanager
def pre_place_check_scope(check: Callable[[], Any] | None) -> Iterator[None]:
    """Bind the last-moment session check used by the next ``submit_order`` call."""
    token = _CURRENT_PRE_PLACE_CHECK.set(check)
    try:
        yield
    finally:
        _CURRENT_PRE_PLACE_CHECK.reset(token)


def fetch_live_order_status(t_ctx: Any, order_id: str) -> dict[str, str] | None:
    """Read an exact durable order, including orders from prior sessions."""
    if not str(order_id or "").strip():
        return None
    try:
        order = t_ctx.order_detail(order_id)
        if str(getattr(order, "order_id", "")) != str(order_id):
            return None
        status = str(getattr(order, "status", "Unknown")).rsplit(".", 1)[-1]
        if status == "PartialFilled":
            status = "PartiallyFilled"
        return {
            "status": status,
            "executed_qty": str(getattr(order, "executed_quantity", "0")),
            "executed_price": str(getattr(order, "executed_price", "0")),
        }
    except Exception:
        return None


def _get_qpk_submit_order():
    global _qpk_submit_order
    if _qpk_submit_order is None:
        from quant_platform_kit.longbridge.execution import submit_order as qpk_submit_order

        _qpk_submit_order = qpk_submit_order
    return _qpk_submit_order


def submit_order(
    t_ctx: Any,
    symbol: str,
    *,
    order_kind: str,
    side: str,
    quantity: float,
    submitted_price: float | None = None,
    allow_fractional_shares: bool = False,
    quantity_step: float = 1.0,
    pre_place_check: Callable[[], Any] | None = None,
) -> ExecutionReport:
    side_normalized = str(side or "").strip().lower()
    if is_effective_new_risk_gate_enabled(snapshot=get_cycle_snapshot()) and side_normalized == "buy":
        admission = evaluate_cycle_new_risk_admission()
        if new_risk_buy_prohibited(admission):
            return ExecutionReport(
                symbol=str(symbol or "").strip().upper(),
                side=side_normalized,
                quantity=float(quantity or 0.0),
                status="rejected",
                raw_payload={
                    "detail": "account_new_risk_gate",
                    "reason_codes": list(admission.reason_codes),
                    "live_authority_granted": admission.live_authority_granted,
                },
            )
    submit = _get_qpk_submit_order()
    # This is the last step before the broker submit: the FUSE state read and
    # the risk decision above may block, so a check taken before them cannot
    # authorize the broker call.
    # The port-bound session check always runs; a caller-supplied check can only
    # add to it, never replace it. With no check at all the broker call is
    # refused (fail closed). Validation-only runs never reach this function:
    # their submit function is replaced by the validation port's block_submit.
    checks = [c for c in (_CURRENT_PRE_PLACE_CHECK.get(), pre_place_check) if c is not None]
    if not checks:
        from quant_platform_kit.execution import SessionGuardRejected
        raise SessionGuardRejected("SESSION_GUARD_MISSING")
    for check in checks:
        check()
    return submit(
        t_ctx,
        symbol,
        order_kind=order_kind,
        side=side,
        quantity=quantity,
        submitted_price=submitted_price,
        allow_fractional_shares=allow_fractional_shares,
        quantity_step=quantity_step,
    )
