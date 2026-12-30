"""LongPort evidence and single-attempt writes for one configured login."""

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from functools import lru_cache, wraps
from hashlib import sha256
from zoneinfo import ZoneInfo

from longport import openapi as sdk
from quant_platform_kit.portfolio_book.broker import (
    Account, Answer, Capabilities, Cash, Fill, History, Movement, Order, OrderRecord, Position, Quote,
)
from quant_platform_kit.portfolio_book.reconciliation import FINAL

from .broker_reconciliation import _WORKING_ORDER_STATUSES
from .external_flow_sync import _DEPOSIT_FLOW_NAMES, _WITHDRAWAL_FLOW_NAMES
from .intraday_broker import TERMINAL, _name, require
from .intraday_calls import Calls, Deferred, Throttled

ZERO = D(0)
# Localized labels from the external-flow fixtures, including both FX legs.
KINDS = {**dict.fromkeys(_DEPOSIT_FLOW_NAMES, "deposit"), **dict.fromkeys(_WITHDRAWAL_FLOW_NAMES, "withdrawal"),
         "\u8d27\u5e01\u5151\u6362\u5165\u8d26": "conversion", "\u8d27\u5e01\u5151\u6362\u51fa\u8d26": "conversion",
         # A cash fund sweep moves money out of sight. It is neither a gain nor a loss.
         "\u8f6c\u5165\u4f59\u989d\u901a": "conversion", "\u4f59\u989d\u901a\u8f6c\u51fa": "conversion",
         "\u73b0\u91d1\u5206\u7ea2": "dividend", "\u878d\u8d44\u5229\u606f": "interest",
         **{k: k for k in ("conversion", "dividend", "tax", "interest", "fee", "other")}}
TRADES = {"\u80a1\u7968\u5356\u51fa\u6210\u4ea4", "\u80a1\u7968\u4e70\u5165\u624b\u7eed\u8d39"}


@dataclass(frozen=True)
class Settings:
    simulated_account: bool
    currency: str = "USD"
    suffix: str = ".US"
    timezone: str = "America/New_York"
    calendar: str = "NYSE"
    source: str = "longport"
    echoes_tag: bool = False
    max_pending_fee: D = ZERO
    history_days: int = 30
    row_limit: int = 1000  # Documented ceiling of one history response.
    page_size: int = 1000
    max_pages: int = 5
    charge_reads: int = 3  # Per process. An order without its charge is asked again by the next call.
    trade_calls: int = 14


class _TradeCalls(Calls):
    """Book reads can wait across windows. A write must have room immediately."""

    def __init__(self, context, limit):
        super().__init__(context)
        require(type(limit) is int and limit > 0, "trade_calls")
        self.limit = limit

    def room(self, count, priority=False):
        while True:
            now = self.clock()
            while self.times and now - self.times[0] >= self.period:
                self.times.popleft()
            if len(self.times) + count <= self.limit:
                return
            if not priority:
                raise Deferred
            self.pause(self.times[count - self.limit - 1] + self.period - now + .001)


def _read(fn):
    @wraps(fn)
    def safe(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:
            pass
        raise ValueError("broker_read_failed")
    return safe


@lru_cache(maxsize=2)
def _previous(day, calendar):
    import pandas_market_calendars as calendars

    days = calendars.get_calendar(calendar).valid_days(day - timedelta(days=30), day - timedelta(days=1))
    return days[-1].date()


def _status(row):
    key = _name(row.status).upper()
    return TERMINAL.get(key, "working" if key in _WORKING_ORDER_STATUSES else "unknown")


def _movement(row, at, seen, suffix):
    name, business = row.transaction_flow_name.strip().lower(), _name(row.business_type)
    if name in TRADES or business == "Stock" and KINDS.get(name) in (None, "fee"):
        return None
    amount = {"In": 1, "Out": -1}[_name(row.direction)] * abs(row.balance)
    fields = (at.isoformat(), row.currency, str(amount.normalize()), business, name, row.symbol, row.description)
    key = sha256(repr(fields).encode()).hexdigest()
    seen[key] += 1
    symbol = row.symbol and row.symbol.removesuffix(suffix)
    return Movement(f"{key}-{seen[key]}", at, row.currency, amount, KINDS.get(name, "other"), symbol or None)


class PortfolioBroker:
    def __init__(self, trade, quotes, settings: Settings, *, now=lambda: datetime.now(timezone.utc), state=None):
        self.cfg, self.zone, self.now = settings, ZoneInfo(settings.timezone), now
        self.trade, self.market = _TradeCalls(trade, settings.trade_calls), Calls(quotes, quotes=True)
        self.trade.priority = self.market.priority = True
        self._asked, self._accounts, self._evidence, self._quoted = set(), 0, 0, False
        self.capabilities = Capabilities(settings.echoes_tag, "next_day", D(1), frozenset({"limit"}),
                                         frozenset(KINDS.values()), settings.simulated_account, D(str(settings.max_pending_fee)))
        self._orders, self._fees = {}, defaultdict(D)
        if state:
            for fill in state.fills.values():
                order = state.orders[fill.order_id]
                if order.status in FINAL and fill.fee is not None:
                    self._fees[order.id] += fill.fee

    def _symbol(self, row):
        market = _name(getattr(row, "market", self.cfg.suffix))
        local = row.currency == self.cfg.currency and "." + market == self.cfg.suffix
        return row.symbol.removesuffix(self.cfg.suffix) if local else row.symbol

    def _native(self, symbol):
        return symbol if "." in symbol else symbol + self.cfg.suffix

    @_read
    def account(self) -> Account:
        self._accounts += 1
        if self._accounts % 2:
            self._wait()
        cash, positions = {}, defaultdict(lambda: Position(ZERO, ZERO))
        unsettled = self._sales_today() if self.cfg.simulated_account else None
        for balance in self.trade.account_balance():
            for row in balance.cash_infos:
                available, frozen = row.available_cash, row.frozen_cash
                if unsettled is None:
                    free = min(row.withdraw_cash, available - max(ZERO, row.settling_cash))
                else:
                    free = available - unsettled[row.currency] - unsettled[None]
                cash[row.currency] = Cash(available + frozen, free + frozen, frozen)
        cash.setdefault(self.cfg.currency, Cash(ZERO, ZERO, ZERO))
        for channel in self.trade.stock_positions().channels:
            for row in channel.positions:
                symbol = self._symbol(row)
                old = positions[symbol]
                positions[symbol] = Position(old.quantity + row.quantity, old.sellable + row.available_quantity)
        if self._accounts == 2:
            self._evidence = len(self.trade.times) - len(self._asked)
        return Account(cash, dict(positions))

    def _sales_today(self):
        """The simulator never settles old sales. Reserve the gross value of today's, by currency.

        A fill without its order carries no side or currency, so it counts against every currency.
        """
        orders = {row.order_id: row for row in self.trade.today_orders()}
        fills = {}
        for row in self.trade.today_executions():
            require(fills.setdefault(row.trade_id, row).quantity == row.quantity, "duplicate_execution")
        sales = defaultdict(D)
        for row in fills.values():
            order = orders.get(row.order_id)
            if order is None or _name(order.side) != "Buy":
                sales[order and order.currency] += row.quantity * row.price
        return sales

    def _wait(self):
        """Reserve up to one window before refreshing the proof."""
        self.trade.room(min(self.cfg.trade_calls, self._evidence + 1), True)

    def _ranges(self, since):
        start, end = since.astimezone(timezone.utc), self.now().astimezone(timezone.utc)
        step = timedelta(days=self.cfg.history_days)
        require(step > timedelta(0), "invalid_range")
        while start + step < end:
            yield start, start + step
            start += step
        yield start, end

    def _history(self, since, kind):
        rows, complete = [], True
        for start, stop in self._ranges(since):
            page = getattr(self.trade, "history_" + kind)(start_at=start, end_at=stop)
            complete &= len(page) < self.cfg.row_limit
            rows.extend(page)
        today = getattr(self.trade, "today_" + kind)()
        return [*rows, *today], complete and len(today) < self.cfg.row_limit

    @_read
    def orders(self, since) -> History[OrderRecord]:
        day = self.now().astimezone(self.zone).date()
        rows, complete = self._history(since, "orders")
        orders = {}
        for row in rows:
            at = row.submitted_at.astimezone(self.zone)
            if at < since:
                continue
            side = {"Buy": "buy", "Sell": "sell"}[_name(row.side)]
            kind = _name(row.order_type)
            if kind == "LO" and _name(row.time_in_force) == "Day" and _name(row.outside_rth) == "RTHOnly":
                kind = "limit"
            terms = Order(self._symbol(row), side, row.quantity, row.price, kind)
            orders[row.order_id] = OrderRecord(row.order_id, at, terms, row.currency, _status(row),
                                               row.executed_quantity, row.remark or None)
        self._orders = orders
        return History(tuple(orders[k] for k in sorted(orders)), complete, _previous(day, self.cfg.calendar) if complete else None)

    def _fee(self, key, order):
        if order and order.status not in FINAL:
            return None
        if key not in self._fees and key not in self._asked and len(self._asked) < self.cfg.charge_reads:
            self._asked.add(key)
            detail = self.trade.order_detail(key)
            charge = getattr(detail, "charge_detail", None)
            require(detail.order_id == key, "order_identity")
            currency = order.currency if order else detail.currency
            if _status(detail) in FINAL and charge and charge.currency == currency and charge.total_amount is not None:
                self._fees[key] = charge.total_amount
        return self._fees.get(key)

    @_read
    def fills(self, since) -> History[Fill]:
        orders, self._orders = self._orders, {}
        rows, complete = self._history(since, "executions")
        unique, groups = {}, defaultdict(list)
        for row in rows:
            at = row.trade_done_at.astimezone(self.zone)
            if at >= since:
                fill = Fill(row.trade_id, at, row.order_id, row.quantity, row.price, None)
                require(unique.setdefault(fill.id, fill) == fill, "duplicate_execution")
        for fill in sorted(unique.values(), key=lambda f: (f.at, f.id)):
            groups[fill.order_id].append(fill)
        result = []
        # Start at another order every few minutes, so one missing charge cannot hold up the others.
        keys = sorted(groups)
        start = int(self.now().timestamp()) // 300 % max(1, len(keys))
        for key in keys[start:] + keys[:start]:
            trades = groups[key]
            fee = self._fee(key, orders.get(key))
            result.extend(replace(f, fee=fee if f is trades[-1] or fee is None else ZERO) for f in trades)
        return History(tuple(result), complete)

    @_read
    def movements(self, since) -> History[Movement]:
        result, seen = [], Counter()
        for start, stop in self._ranges(since):
            previous = None
            for page in range(1, self.cfg.max_pages + 1):
                rows = self.trade.cash_flow(start_at=start, end_at=stop, page=page, size=self.cfg.page_size)
                terms = [(r.business_time, r.currency, r.balance, r.transaction_flow_name, r.description,
                          str(r.direction), str(r.business_type), r.symbol) for r in rows]
                if rows and terms == previous:
                    # The endpoint can ignore page and size and repeat a complete answer. A page of just
                    # the asked size proves nothing: rows after it can be missing.
                    if len(rows) <= self.cfg.page_size:
                        return History(tuple(result), False)
                    break
                previous = terms
                for row in rows:
                    at = row.business_time.astimezone(self.zone)
                    if (at > start or at == start == since) and at <= stop:
                        if item := _movement(row, at, seen, self.cfg.suffix):
                            result.append(item)
                if len(rows) < self.cfg.page_size:
                    break
            else:
                return History(tuple(result), False)
        return History(tuple(sorted(result, key=lambda m: m.id)), True)

    def quotes(self, symbols) -> dict[str, Quote]:
        if self._quoted:
            self._wait()  # The second proof follows. Wait before the quotes, so that they stay fresh.
        self._quoted = True
        result = {}
        for symbol in symbols:
            try:
                native = self._native(symbol)
                at = self.now()
                quote, = self.market.quote([native])
                depth = self.market.depth(native)
                bid, ask = depth.bids[0], depth.asks[0]
                if quote.symbol == native and bid.price is not None and ask.price is not None:
                    result[symbol] = Quote(bid.price, ask.price, D(bid.volume), D(ask.volume), at,
                                           self.cfg.source, quote.trade_status != sdk.TradeStatus.Normal)
            except Exception:
                continue
        return result

    def _write(self, method, *args, **kwargs):
        # Calls also infers throttling from arbitrary error text. Only use its local budget here.
        try:
            self.trade.room(1)
        except (Deferred, Throttled):
            return Answer("rejected")
        try:
            self.trade.times.append(self.trade.clock())
            result = getattr(self.trade.context, method)(*args, **kwargs)
            key = args[0] if method == "cancel_order" else result.order_id
            return Answer("accepted", key) if key else Answer("unknown")
        except Exception as exc:
            limited = 429 in (getattr(exc, "code", None), getattr(exc, "status_code", None))
            return Answer("rejected" if limited else "unknown")

    def submit(self, order: Order, tag: str) -> Answer:
        if not (order.kind == "limit" and order.side in ("buy", "sell") and order.symbol and "." not in order.symbol
                and isinstance(order.limit, D) and order.limit.is_finite() and order.limit > 0
                and isinstance(order.quantity, D) and order.quantity.is_finite()
                and order.quantity > 0 and order.quantity == order.quantity.to_integral()):
            return Answer("rejected")
        side = sdk.OrderSide.Buy if order.side == "buy" else sdk.OrderSide.Sell
        return self._write("submit_order", self._native(order.symbol), sdk.OrderType.LO, side, order.quantity,
                           sdk.TimeInForceType.Day, submitted_price=order.limit, outside_rth=sdk.OutsideRTH.RTHOnly,
                           remark=tag)

    def cancel(self, id: str) -> Answer:
        return self._write("cancel_order", id)


@_read
def closes(broker: PortfolioBroker, day, symbols) -> dict[str, D]:
    result = {}
    for symbol in symbols:
        through = day
        while True:
            end = datetime.combine(through, datetime.max.time(), broker.zone)
            bar, = broker.market.history_candlesticks_by_offset(
                broker._native(symbol), sdk.Period.Day, sdk.AdjustType.NoAdjust, False, 1, end)
            observed = bar.timestamp.astimezone(broker.zone).date()
            require(observed <= through, "future_bar")
            if bar.volume > 0:
                result[symbol] = bar.close
                break
            through = observed - timedelta(days=1)
    return result
