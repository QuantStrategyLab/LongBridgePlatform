"""Small-account sizing, quote, logging, and quantity helpers for execution."""

from __future__ import annotations

from collections.abc import Mapping

from quant_platform_kit.common.quantity import (
    floor_to_quantity_step,
    normalize_order_quantity,
)
from quant_platform_kit.common.small_account_compatibility import (
    DEFAULT_EXISTING_WHOLE_SHARE_RETENTION_SYMBOLS as QPK_DEFAULT_EXISTING_WHOLE_SHARE_RETENTION_SYMBOLS,
    DEFAULT_WHOLE_SHARE_BOOTSTRAP_MIN_TARGET_SHARE_RATIO_BY_SYMBOL as QPK_DEFAULT_WHOLE_SHARE_BOOTSTRAP_MIN_TARGET_SHARE_RATIO_BY_SYMBOL,
    DEFAULT_WHOLE_SHARE_RETENTION_MIN_TARGET_SHARE_RATIO_BY_SYMBOL as QPK_DEFAULT_WHOLE_SHARE_RETENTION_MIN_TARGET_SHARE_RATIO_BY_SYMBOL,
    SMALL_ACCOUNT_SAFE_HAVEN_CASH_SUBSTITUTE_LIMIT_USD as QPK_SMALL_ACCOUNT_SAFE_HAVEN_CASH_SUBSTITUTE_LIMIT_USD,
    format_small_account_cash_substitution_notes,
)

DEFAULT_SAFE_HAVEN_CASH_SUBSTITUTE_THRESHOLD_USD = 1000.0
# Shared with other platforms via QPK; LB-only ratio overrides (e.g. SOXX) are
# merged on top below so they don't drift from the shared defaults.
SMALL_ACCOUNT_SAFE_HAVEN_CASH_SUBSTITUTE_LIMIT_USD = QPK_SMALL_ACCOUNT_SAFE_HAVEN_CASH_SUBSTITUTE_LIMIT_USD
MIN_FRACTIONAL_BUY_NOTIONAL_USD = 1.0
DEFAULT_BUY_QUANTITY_STEP = 1.0
FRACTIONAL_BUY_QUANTITY_STEP = 0.0001
SMALL_ACCOUNT_EXISTING_WHOLE_SHARE_RETENTION_SYMBOLS = QPK_DEFAULT_EXISTING_WHOLE_SHARE_RETENTION_SYMBOLS
SMALL_ACCOUNT_EXISTING_WHOLE_SHARE_RETENTION_MIN_TARGET_SHARE_RATIO_BY_SYMBOL = {
    **QPK_DEFAULT_WHOLE_SHARE_RETENTION_MIN_TARGET_SHARE_RATIO_BY_SYMBOL,
    "SOXX": 0.90,  # LB-only override; not in QPK shared defaults
}
SMALL_ACCOUNT_WHOLE_SHARE_BOOTSTRAP_MIN_TARGET_SHARE_RATIO_BY_SYMBOL = {
    **QPK_DEFAULT_WHOLE_SHARE_BOOTSTRAP_MIN_TARGET_SHARE_RATIO_BY_SYMBOL,
    "SOXX": 0.90,  # LB-only override; not in QPK shared defaults
}


def _is_truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _format_optional_equity(value) -> str:
    try:
        return f"${float(value):,.0f}"
    except (TypeError, ValueError):
        return "unknown"


def _limit_buy_premium_for_symbol(symbol, default_premium, premium_by_symbol=None) -> float:
    normalized_symbol = str(symbol or "").strip().upper()
    try:
        fallback = float(default_premium)
    except (TypeError, ValueError):
        fallback = 1.005
    if not isinstance(premium_by_symbol, dict):
        return fallback
    raw_value = premium_by_symbol.get(normalized_symbol)
    if raw_value is None:
        return fallback
    try:
        premium = float(raw_value)
    except (TypeError, ValueError):
        return fallback
    return premium if premium > 0.0 else fallback


def _limit_buy_price(symbol, price, default_premium, premium_by_symbol=None) -> float:
    return round(
        float(price) * _limit_buy_premium_for_symbol(symbol, default_premium, premium_by_symbol),
        2,
    )


def _noop_sleep(_seconds):
    return None


def _coerce_order_quantity(value):
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return value


def _serialize_quote_snapshot(snapshot) -> dict:
    return {
        "symbol": str(getattr(snapshot, "symbol", "") or "").strip().upper(),
        "as_of": str(getattr(snapshot, "as_of", "") or ""),
        "last_price": float(getattr(snapshot, "last_price", 0.0) or 0.0),
        "bid_price": getattr(snapshot, "bid_price", None),
        "ask_price": getattr(snapshot, "ask_price", None),
        "currency": str(getattr(snapshot, "currency", "") or "").strip(),
    }


def _safe_haven_cash_symbols(*, portfolio: dict, allocation: dict) -> tuple[str, ...]:
    symbols: list[str] = []
    for symbol in allocation.get("safe_haven_symbols", ()):
        normalized = str(symbol or "").strip().upper()
        if normalized:
            symbols.append(normalized)
    cash_sweep_symbol = str(portfolio.get("cash_sweep_symbol") or "").strip().upper()
    if cash_sweep_symbol:
        symbols.append(cash_sweep_symbol)
    return tuple(dict.fromkeys(symbols))


def _normalize_float_map(raw: object) -> dict[str, float]:
    return {
        str(symbol or "").strip().upper(): float(value or 0.0)
        for symbol, value in dict(raw or {}).items()
    }


def _candidate_risk_income_symbols(
    allocation: Mapping,
    *,
    portfolio: Mapping | None = None,
    targets: Mapping | None = None,
) -> tuple[str, ...]:
    candidate_symbols = tuple(
        dict.fromkeys(
            str(symbol or "").strip().upper()
            for symbol in tuple(allocation.get("risk_symbols", ()))
            + tuple(allocation.get("income_symbols", ()))
            if str(symbol or "").strip()
        )
    )
    if candidate_symbols:
        return candidate_symbols
    safe_haven_symbols = set(
        _safe_haven_cash_symbols(portfolio=dict(portfolio or {}), allocation=dict(allocation or {}))
    )
    target_source = targets if targets is not None else dict(allocation.get("targets") or {})
    return tuple(
        normalized
        for symbol in target_source
        if (normalized := str(symbol or "").strip().upper()) and normalized not in safe_haven_symbols
    )


def _small_account_drift_reference_targets(allocation: Mapping, *, portfolio: Mapping | None = None) -> dict:
    allocation = dict(allocation or {})
    targets = _normalize_float_map(allocation.get("targets"))
    candidate_symbols = _candidate_risk_income_symbols(
        allocation,
        portfolio=portfolio,
        targets=targets,
    )
    return {symbol: targets.get(symbol, 0.0) for symbol in candidate_symbols if symbol in targets}


def _positive_target_total(targets: dict) -> float:
    total = 0.0
    for value in dict(targets or {}).values():
        try:
            total += max(0.0, float(value or 0.0))
        except (TypeError, ValueError):
            continue
    return total



def _payload_blocks_execution(payload: dict) -> bool:
    if (
        bool(payload.get("no_execute"))
        or ("risk_gate" in payload and payload["risk_gate"] != "APPROVE")
        or payload.get("no_order") is True
        or payload.get("execution_authorized") is False
    ):
        return True
    raw_flags = payload.get("risk_flags") or ()
    flags = (raw_flags,) if isinstance(raw_flags, str) else raw_flags
    flag_set = {str(flag) for flag in flags}
    return "no_execute" in flag_set or any(
        str(flag).startswith("rejected:") for flag in flag_set
    )


def _execution_is_blocked(*, plan, execution, allocation) -> bool:
    # QPK's legacy and evidence gates both project their final action here.
    # A missing/unknown action must never authorize the mapper's raw targets.
    if (execution or {}).get("risk_gate") != "APPROVE":
        return True
    payloads = (
        dict(execution or {}),
        dict((plan or {}).get("execution") or {}),
        dict(allocation or {}),
    )
    return any(_payload_blocks_execution(payload) for payload in payloads)


def _apply_safe_haven_cash_substitution(
    *,
    plan,
    portfolio,
    allocation,
    threshold_usd,
) -> tuple[dict, dict]:
    threshold = max(0.0, float(threshold_usd or 0.0))
    target_values = {
        str(symbol).strip().upper(): float(value or 0.0)
        for symbol, value in dict(allocation.get("targets") or {}).items()
    }
    if threshold <= 0.0:
        return dict(plan or {}), {**dict(allocation or {}), "targets": target_values}

    changed = False
    for symbol in _safe_haven_cash_symbols(portfolio=portfolio, allocation=allocation):
        target_value = float(target_values.get(symbol, 0.0) or 0.0)
        if 0.0 < target_value < threshold:
            target_values[symbol] = 0.0
            changed = True
    adjusted_allocation = {**dict(allocation or {}), "targets": target_values}
    adjusted_plan = dict(plan or {})
    if changed:
        adjusted_plan["allocation"] = adjusted_allocation
    return adjusted_plan, adjusted_allocation


def _should_retain_existing_whole_share(symbol, *, target_value, price) -> bool:
    normalized_symbol = str(symbol or "").strip().upper()
    if normalized_symbol in SMALL_ACCOUNT_EXISTING_WHOLE_SHARE_RETENTION_SYMBOLS:
        return True

    min_target_share_ratio = (
        SMALL_ACCOUNT_EXISTING_WHOLE_SHARE_RETENTION_MIN_TARGET_SHARE_RATIO_BY_SYMBOL.get(normalized_symbol)
    )
    if min_target_share_ratio is None:
        return False
    quote_price = max(0.0, float(price or 0.0))
    if quote_price <= 0.0:
        return False
    return max(0.0, float(target_value or 0.0)) >= quote_price * float(min_target_share_ratio)


def _should_bootstrap_whole_share_buy(symbol, *, target_value, limit_price) -> bool:
    normalized_symbol = str(symbol or "").strip().upper()
    min_target_share_ratio = (
        SMALL_ACCOUNT_WHOLE_SHARE_BOOTSTRAP_MIN_TARGET_SHARE_RATIO_BY_SYMBOL.get(normalized_symbol)
    )
    if min_target_share_ratio is None:
        return False
    effective_limit_price = max(0.0, float(limit_price or 0.0))
    if effective_limit_price <= 0.0:
        return False
    return max(0.0, float(target_value or 0.0)) >= effective_limit_price * float(min_target_share_ratio)


def _should_top_up_existing_whole_share_buy(
    symbol,
    *,
    target_value,
    current_value,
    quantity=0.0,
    limit_price,
    quantity_step: float = 1.0,
) -> bool:
    del symbol
    if abs(float(quantity_step or 0.0) - 1.0) > 1e-9:
        return False
    held_quantity = max(0.0, float(quantity or 0.0))
    effective_limit_price = max(0.0, float(limit_price or 0.0))
    if held_quantity < 1.0 or effective_limit_price <= 0.0:
        return False
    remaining_value = max(0.0, float(target_value or 0.0) - float(current_value or 0.0))
    if remaining_value <= 0.0 or remaining_value >= effective_limit_price:
        return False
    held_whole_shares = int(held_quantity)
    if held_whole_shares <= 0:
        return False
    target_quantity = max(0.0, float(target_value or 0.0)) / effective_limit_price
    return target_quantity >= held_whole_shares + 0.5


def _planned_whole_share_buy_quantity(
    symbol,
    *,
    target_value,
    current_value,
    quantity=0.0,
    buy_budget,
    available_buying_power,
    ref_price,
    quantity_step: float = 1.0,
    allow_top_up=False,
):
    effective_ref_price = max(0.0, float(ref_price or 0.0))
    if effective_ref_price <= 0.0:
        return 0
    planned_quantity = _normalize_buy_quantity(
        max(0.0, float(buy_budget or 0.0)) / effective_ref_price,
        quantity_step=quantity_step,
    )
    if planned_quantity > 0:
        return planned_quantity
    if not allow_top_up:
        return 0
    if max(0.0, float(available_buying_power or 0.0)) < effective_ref_price:
        return 0
    if _should_top_up_existing_whole_share_buy(
        symbol,
        target_value=target_value,
        current_value=current_value,
        quantity=quantity,
        limit_price=effective_ref_price,
        quantity_step=quantity_step,
    ):
        return _normalize_buy_quantity(1.0, quantity_step=quantity_step)
    return 0


def _filled_sell_release_value(
    *,
    trade_context,
    submitted_sell_orders,
    fetch_order_status,
) -> float:
    if fetch_order_status is None:
        return 0.0
    released_value = 0.0
    for order in tuple(submitted_sell_orders or ()):
        broker_order_id = str((order or {}).get("broker_order_id") or "").strip()
        if not broker_order_id:
            continue
        try:
            status_payload = fetch_order_status(trade_context, broker_order_id)
        except Exception:
            continue
        if not isinstance(status_payload, Mapping):
            continue
        status = str(status_payload.get("status") or "").strip()
        try:
            executed_qty = max(0.0, float(status_payload.get("executed_qty") or 0.0))
            executed_price = max(0.0, float(status_payload.get("executed_price") or 0.0))
        except (TypeError, ValueError):
            continue
        if status not in {"Filled", "PartiallyFilled", "Partial"} and executed_qty <= 0.0:
            continue
        released_value += executed_qty * executed_price
    return released_value


def _normalize_cash_by_currency(raw_cash) -> dict[str, float]:
    if not isinstance(raw_cash, Mapping):
        return {}
    cash_by_currency: dict[str, float] = {}
    for currency, amount in raw_cash.items():
        normalized_currency = str(currency or "").strip().upper()
        if not normalized_currency:
            continue
        cash_by_currency[normalized_currency] = float(amount)
    return cash_by_currency


def _format_cash_by_currency(cash_by_currency: Mapping[str, float]) -> str:
    parts = []
    for currency in sorted(cash_by_currency, key=lambda value: (value != "USD", value)):
        amount = float(cash_by_currency[currency])
        if amount == 0.0:
            continue
        parts.append(f"{currency} {amount:,.2f}")
    return ", ".join(parts)


def _has_positive_non_usd_cash(cash_by_currency: Mapping[str, float]) -> bool:
    return any(
        currency != "USD" and float(amount) > 0.0
        for currency, amount in cash_by_currency.items()
    )


def record_skip_log(skip_logs, *, translator, with_prefix, kind, detail):
    message = translator(kind, detail=detail)
    skip_logs.append(message)
    print(with_prefix(message), flush=True)


def record_note_log(note_logs, *, translator, with_prefix, kind, **kwargs):
    detail = translator(kind, **kwargs)
    message = translator("buy_deferred", detail=detail)
    note_logs.append(message)
    print(with_prefix(message), flush=True)


def _small_account_cash_substitution_note_key(note) -> str:
    if not isinstance(note, Mapping):
        return ""
    symbol = str(note.get("symbol") or "").strip().upper()
    if not symbol:
        return ""
    cash_symbols = tuple(
        dict.fromkeys(
            str(cash_symbol or "").strip().upper()
            for cash_symbol in tuple(note.get("cash_symbols") or ())
            if str(cash_symbol or "").strip()
        )
    )
    cash_symbols_key = ",".join(cash_symbols) if cash_symbols else "__cash__"
    return f"small_account_cash_substitution:{symbol}:{cash_symbols_key}"


def record_small_account_cash_substitution_notes(
    note_logs,
    *,
    allocation,
    translator,
    with_prefix,
    seen_keys,
    symbol_suffix=".US",
):
    for raw_note in tuple(allocation.get("small_account_whole_share_cash_notes") or ()):
        messages = format_small_account_cash_substitution_notes(
            (raw_note,),
            translator=translator,
            symbol_suffix=symbol_suffix,
        )
        if not messages:
            continue
        message = messages[0]
        note_key = _small_account_cash_substitution_note_key(raw_note) or message
        if note_key in seen_keys or message in seen_keys:
            continue
        seen_keys.add(note_key)
        seen_keys.add(message)
        note_logs.append(message)
        print(with_prefix(message), flush=True)


def _format_symbol_with_suffix(symbol, *, suffix=".US") -> str:
    normalized = str(symbol or "").strip().upper()
    if not normalized:
        return normalized
    if "." in normalized:
        return normalized
    normalized_suffix = str(suffix or "").strip().upper()
    return f"{normalized}{normalized_suffix}" if normalized_suffix else normalized


def format_small_account_whole_share_bootstrap_notes(
    symbols,
    *,
    translator,
    symbol_suffix=".US",
) -> tuple[str, ...]:
    normalized_symbols = tuple(
        dict.fromkeys(
            _format_symbol_with_suffix(symbol, suffix=symbol_suffix)
            for symbol in tuple(symbols or ())
            if str(symbol or "").strip()
        )
    )
    if not normalized_symbols:
        return ()
    try:
        message = translator(
            "buy_lifted_small_account_whole_share",
            symbols=", ".join(normalized_symbols),
        )
    except Exception:
        message = ""
    if not message or message == "buy_lifted_small_account_whole_share":
        message = (
            f"ℹ️ [买入说明] {', '.join(normalized_symbols)} 目标金额接近 1 股；"
            "小账户整数股兼容，本轮允许按 1 股下单"
        )
    return (message,)


def record_small_account_whole_share_bootstrap_notes(
    note_logs,
    *,
    allocation,
    translator,
    with_prefix,
    seen_keys,
    symbol_suffix=".US",
):
    for message in format_small_account_whole_share_bootstrap_notes(
        tuple(allocation.get("small_account_whole_share_bootstrap_symbols") or ()),
        translator=translator,
        symbol_suffix=symbol_suffix,
    ):
        note_key = f"small_account_bootstrap:{message}"
        if note_key in seen_keys or message in seen_keys:
            continue
        seen_keys.add(note_key)
        seen_keys.add(message)
        note_logs.append(message)
        print(with_prefix(message), flush=True)


def _floor_whole_share_quantity(quantity):
    return normalize_order_quantity(floor_to_quantity_step(quantity, 1.0))


def _floor_lot_quantity(quantity, *, lot_size: int = 100):
    """Floor to the nearest board lot for HK stocks."""
    step = float(max(1, int(lot_size)))
    return normalize_order_quantity(floor_to_quantity_step(float(quantity), step))


def _normalize_trade_quantity(quantity, *, lot_size: int = 1):
    raw_quantity = max(0.0, float(quantity or 0.0))
    if raw_quantity <= 0.0:
        return 0
    if lot_size > 1:
        return _floor_lot_quantity(raw_quantity, lot_size=lot_size)
    return _floor_whole_share_quantity(raw_quantity)


def _normalize_buy_quantity(quantity, *, quantity_step: float):
    raw_quantity = max(0.0, float(quantity or 0.0))
    if raw_quantity <= 0.0:
        return 0
    return normalize_order_quantity(floor_to_quantity_step(raw_quantity, quantity_step))


def _market_symbol(symbol, *, symbol_suffix=".US"):
    normalized = str(symbol or "").strip().upper()
    if not normalized:
        return normalized
    if "." in normalized:
        return normalized
    suffix = str(symbol_suffix or "").strip().upper()
    return f"{normalized}{suffix}" if suffix else normalized


def _sell_order_quantity(
    *,
    current_value,
    target_value,
    price,
    sellable_quantity,
    lot_size: int = 1,
):
    sellable = max(0.0, float(sellable_quantity or 0.0))
    if sellable <= 0.0:
        return 0

    target = max(0.0, float(target_value or 0.0))
    if target <= 0.0:
        return _normalize_trade_quantity(sellable, lot_size=lot_size)

    sell_value = max(0.0, float(current_value or 0.0) - target)
    if sell_value <= 0.0 or float(price or 0.0) <= 0.0:
        return 0
    return _normalize_trade_quantity(
        min(sell_value / float(price), sellable),
        lot_size=lot_size,
    )


def _sell_delta_exceeds_floor(
    *,
    current_value,
    target_value,
    threshold_value,
    min_trade_value,
) -> bool:
    current = max(0.0, float(current_value or 0.0))
    target = max(0.0, float(target_value or 0.0))
    diff = current - target
    if diff <= max(0.0, float(threshold_value or 0.0)):
        return False
    if target <= 0.0:
        return True
    return diff > max(0.0, float(min_trade_value or 0.0))


def safe_quote_last_price(symbol, *, market_data_port, notify_issue, quote_recorder=None):
    try:
        snapshot = market_data_port.get_quote(symbol)
        if quote_recorder is not None:
            quote_recorder(snapshot)
        return float(snapshot.last_price)
    except Exception as exc:
        notify_issue("Quote failed", f"Symbol: {symbol}\n{exc}")
        return None
