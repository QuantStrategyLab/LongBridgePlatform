"""Builder helpers for LongBridge broker-side runtime adapters."""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import pandas as pd

from quant_platform_kit.common.models import PricePoint, PriceSeries, QuoteSnapshot
from quant_platform_kit.common.port_adapters import (
    CallableMarketDataPort,
    CallablePortfolioPort,
)
from quant_platform_kit.common.ports import ExecutionPort, MarketDataPort, PortfolioPort
from quant_platform_kit.common.runtime_inputs import (
    build_account_state_from_portfolio_snapshot,
    build_portfolio_snapshot_from_account_state,
)
from quant_platform_kit.execution import SessionGuardedExecutionPort
from us_equity_strategies.cash_only_equity import (
    normalize_account_state_from_snapshot,
)

try:
    from quant_platform_kit.common.runtime_inputs import (
        DEFAULT_SEMICONDUCTOR_ROTATION_HISTORY_LOOKBACK,
    )
except ImportError:  # pragma: no cover - compatibility with older packaged wheels
    DEFAULT_SEMICONDUCTOR_ROTATION_HISTORY_LOOKBACK = 420


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _declares_pre_place_check(submit_order_fn: Callable[..., Any]) -> bool:
    """Whether the submit function accepts the explicit last-moment check."""
    try:
        return "pre_place_check" in inspect.signature(submit_order_fn).parameters
    except (TypeError, ValueError):
        return False


class _BrokerExecutionPort:
    """Execution delegate that keeps submit and cancel on the same broker context.

    ``SessionGuardedExecutionPort`` only guards ``submit_order``; non-submit
    operations are forwarded to the delegate unchanged so cancels stay allowed
    after the close.  ``CallableExecutionPort`` implements only ``submit_order``,
    so the production factory must supply a delegate that also exposes the
    broker context's cancel path.
    """

    def __init__(
        self,
        *,
        submit_order: Callable[[Any], Any],
        trade_context: Any,
    ) -> None:
        self._submit_order = submit_order
        self._trade_context = trade_context

    def submit_order(self, order_intent):
        return self._submit_order(order_intent)

    def cancel_order(self, order_id):
        cancel = getattr(self._trade_context, "cancel_order", None)
        if not callable(cancel):
            raise AttributeError("trade context does not support cancel_order")
        return cancel(order_id)


@dataclass(frozen=True)
class LongBridgeBrokerAdapters:
    strategy_symbols: tuple[str, ...]
    account_hash: str
    fetch_last_price_fn: Callable[[Any, str], float | None]
    fetch_strategy_account_state_fn: Callable[[Any, Any], Mapping[str, Any]]
    submit_order_fn: Callable[..., Any]
    clock: Callable[[], datetime] = _utcnow
    market_calendar: str = "NYSE"
    market_timezone: str = "America/New_York"
    price_history_lookback: int = DEFAULT_SEMICONDUCTOR_ROTATION_HISTORY_LOOKBACK
    symbol_suffix: str = ".US"
    currency: str = "USD"
    cash_only_execution: bool = True

    def normalize_market_symbol(self, symbol: str) -> str:
        value = str(symbol or "").strip().upper()
        if not value:
            raise ValueError("Market data symbol must be non-empty.")
        if "." not in value:
            return f"{value}{self.symbol_suffix}"
        return value

    def fetch_daily_price_history(self, quote_context, symbol: str, *, lookback: int | None = None):
        from longport.openapi import AdjustType, Period

        normalized_symbol = self.normalize_market_symbol(symbol)
        bars = quote_context.candlesticks(
            normalized_symbol,
            Period.Day,
            int(lookback or self.price_history_lookback),
            AdjustType.ForwardAdjust,
        )
        if not bars:
            return None
        history = []
        for bar in bars:
            close = float(bar.close)
            history.append(
                {
                    "close": close,
                    "high": float(getattr(bar, "high", close)),
                    "low": float(getattr(bar, "low", close)),
                    "datetime": (
                        getattr(bar, "timestamp", None)
                        or getattr(bar, "time", None)
                        or getattr(bar, "datetime", None)
                    ),
                }
            )
        return history

    def _coerce_history_datetime(self, raw_value, fallback_timestamp):
        if raw_value is None:
            return fallback_timestamp.to_pydatetime().replace(tzinfo=timezone.utc)
        if isinstance(raw_value, datetime):
            return (
                raw_value.astimezone(timezone.utc)
                if raw_value.tzinfo is not None
                else raw_value.replace(tzinfo=timezone.utc)
            )
        if isinstance(raw_value, (int, float)):
            unit = "ms" if abs(raw_value) > 10_000_000_000 else "s"
            return pd.to_datetime(raw_value, unit=unit, utc=True).to_pydatetime()
        timestamp = pd.Timestamp(raw_value)
        if timestamp.tzinfo is None:
            timestamp = timestamp.tz_localize("UTC")
        else:
            timestamp = timestamp.tz_convert("UTC")
        return timestamp.to_pydatetime()

    def build_market_data_port(self, quote_context) -> MarketDataPort:
        quote_cache: dict[str, QuoteSnapshot] = {}
        price_series_cache: dict[str, PriceSeries] = {}

        def load_quote(symbol: str) -> QuoteSnapshot:
            normalized_symbol = self.normalize_market_symbol(symbol)
            cached = quote_cache.get(normalized_symbol)
            if cached is not None:
                return cached
            price = self.fetch_last_price_fn(quote_context, normalized_symbol)
            if price is None:
                raise ValueError(f"Quote unavailable for {normalized_symbol}")
            snapshot = QuoteSnapshot(
                symbol=normalized_symbol,
                as_of=self.clock(),
                last_price=float(price),
                currency=self.currency,
            )
            quote_cache[normalized_symbol] = snapshot
            return snapshot

        def load_price_series(symbol: str) -> PriceSeries:
            normalized_symbol = self.normalize_market_symbol(symbol)
            cached = price_series_cache.get(normalized_symbol)
            if cached is not None:
                return cached
            history = self.fetch_daily_price_history(quote_context, normalized_symbol)
            if not history:
                raise ValueError(f"Price history unavailable for {normalized_symbol}")
            fallback_index = pd.bdate_range(end=pd.Timestamp.now("UTC").normalize(), periods=len(history))
            points = []
            for index, bar in enumerate(history):
                points.append(
                    PricePoint(
                        as_of=self._coerce_history_datetime(bar.get("datetime"), fallback_index[index]),
                        close=float(bar["close"]),
                    )
                )
            series = PriceSeries(
                symbol=normalized_symbol,
                currency=self.currency,
                points=tuple(points),
            )
            price_series_cache[normalized_symbol] = series
            return series

        return CallableMarketDataPort(
            quote_loader=load_quote,
            price_series_loader=load_price_series,
        )

    def build_market_history_loader(self, market_data_port: MarketDataPort):
        def load_market_history(_broker_client, symbol, *_args, **_kwargs):
            series = market_data_port.get_price_series(str(symbol).strip().upper())
            if not series.points:
                return pd.Series(dtype=float)
            index = pd.DatetimeIndex([pd.Timestamp(point.as_of) for point in series.points])
            closes = [float(point.close) for point in series.points]
            return pd.Series(closes, index=index, dtype=float)

        return load_market_history

    def build_price_history(self, market_data_port: MarketDataPort, symbol: str):
        series = market_data_port.get_price_series(symbol)
        return [
            {
                "close": float(point.close),
                "high": float(point.close),
                "low": float(point.close),
            }
            for point in series.points
        ]

    def build_portfolio_snapshot_from_account_state(self, account_state):
        metadata = {
            "account_hash": self.account_hash,
            "broker_capital": account_state.get("broker_capital"),
            "heartbeat_account_snapshot": account_state.get("heartbeat_account_snapshot"),
            "position_currency_by_symbol": account_state.get("position_currency_by_symbol"),
        }
        for key in (
            "fuse_enabled",
            "fuse_readback",
            "market_timezone",
            "market",
        ):
            if key in account_state:
                metadata[key] = account_state[key]
        return build_portfolio_snapshot_from_account_state(
            account_state,
            strategy_symbols=self.strategy_symbols,
            metadata=metadata,
        )

    def build_account_state_from_snapshot(self, snapshot):
        account_state = build_account_state_from_portfolio_snapshot(
            snapshot,
            strategy_symbols=self.strategy_symbols,
        )
        if self.strategy_symbols:
            return normalize_account_state_from_snapshot(
                account_state,
                snapshot,
                cash_only_execution=self.cash_only_execution,
            )
        return account_state

    def build_managed_portfolio_snapshot(self, quote_context, trade_context):
        return self.build_portfolio_snapshot_from_account_state(
            self.fetch_strategy_account_state_fn(quote_context, trade_context)
        )

    def build_portfolio_port(self, quote_context, trade_context) -> PortfolioPort:
        return CallablePortfolioPort(
            lambda: self.build_managed_portfolio_snapshot(quote_context, trade_context)
        )

    def build_execution_port(self, trade_context) -> ExecutionPort:
        from longbridge_platform.application.longbridge_execution import pre_place_check_scope

        guard_ref: dict[str, SessionGuardedExecutionPort] = {}
        passes_check = _declares_pre_place_check(self.submit_order_fn)

        def submit_via_guard(order_intent):
            # The production submit function performs the FUSE/risk readback
            # itself; bind the port's last-moment check so it runs immediately
            # before the broker submit rather than only here.
            check = guard_ref["port"].require_open_now
            kwargs = {
                "order_kind": str(order_intent.order_type),
                "side": str(order_intent.side),
                "quantity": float(order_intent.quantity),
                "submitted_price": order_intent.limit_price,
            }
            if passes_check:
                kwargs["pre_place_check"] = check
            with pre_place_check_scope(check):
                return self.submit_order_fn(
                    trade_context,
                    str(order_intent.symbol),
                    **kwargs,
                )

        guard = SessionGuardedExecutionPort(
            _BrokerExecutionPort(
                submit_order=submit_via_guard,
                trade_context=trade_context,
            ),
            calendar_name=self.market_calendar,
            timezone_name=self.market_timezone,
            now=self.clock,
        )
        guard_ref["port"] = guard
        return guard


def build_runtime_broker_adapters(
    *,
    strategy_symbols: tuple[str, ...],
    account_hash: str,
    fetch_last_price_fn: Callable[[Any, str], float | None],
    fetch_strategy_account_state_fn: Callable[[Any, Any], Mapping[str, Any]],
    submit_order_fn: Callable[..., Any],
    clock: Callable[[], datetime] = _utcnow,
    market_calendar: str = "NYSE",
    market_timezone: str = "America/New_York",
    price_history_lookback: int = DEFAULT_SEMICONDUCTOR_ROTATION_HISTORY_LOOKBACK,
    symbol_suffix: str = ".US",
    currency: str = "USD",
    cash_only_execution: bool = True,
) -> LongBridgeBrokerAdapters:
    return LongBridgeBrokerAdapters(
        strategy_symbols=tuple(strategy_symbols),
        account_hash=str(account_hash),
        fetch_last_price_fn=fetch_last_price_fn,
        fetch_strategy_account_state_fn=fetch_strategy_account_state_fn,
        submit_order_fn=submit_order_fn,
        clock=clock,
        market_calendar=str(market_calendar or "NYSE"),
        market_timezone=str(market_timezone or "America/New_York"),
        price_history_lookback=int(price_history_lookback),
        symbol_suffix=str(symbol_suffix or ""),
        currency=str(currency or "USD").upper(),
        cash_only_execution=bool(cash_only_execution),
    )
