"""Offline LongPort contract and portfolio runner replay."""

import json
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace as Row
from zoneinfo import ZoneInfo

import pytest
from longport import openapi as sdk

book = pytest.importorskip("quant_platform_kit.portfolio_book")
from quant_platform_kit.portfolio_book.broker import Answer, Cash, Order, Position
from quant_platform_kit.portfolio_book.journal import State
from quant_platform_kit.portfolio_book.reconciliation import balances

from longbridge_platform.application.portfolio_broker import PortfolioBroker, Settings, closes
from scripts import probe_portfolio_broker as probe

NOW = datetime(2026, 12, 8, 10, tzinfo=ZoneInfo("America/New_York"))
START = NOW.replace(hour=0)
BUY = Order("TEST", "buy", D(3), D("4.0025"), "limit")


def cash(value, currency="USD", frozen=0, settling=0, withdraw=None):
    return Row(currency=currency, available_cash=D(value), frozen_cash=D(frozen), settling_cash=D(settling),
               withdraw_cash=D(value if withdraw is None else withdraw))


def movement(name, amount, at=NOW, business="Cash"):
    return Row(business_time=at, balance=abs(D(amount)), currency="USD", transaction_flow_name=name,
               direction="In" if amount > 0 else "Out", business_type=business, symbol=None, description="private")


class Context:
    def __init__(self):
        self.now = NOW
        self.cash, self.channels = [], []
        self.orders, self.executions, self.flows = [], [], []
        self.details, self.writes, self.ranges = [], [], []
        self.error = None

    def account_balance(self, currency=None):
        return [Row(cash_infos=[r for r in self.cash if not currency or r.currency == currency])]

    def stock_positions(self):
        return Row(channels=[Row(positions=items) for items in self.channels])

    def history_orders(self, start_at, end_at):
        self.ranges.append((start_at, end_at))
        return [o for o in self.orders if start_at <= o.submitted_at <= end_at]

    def today_orders(self):
        return [o for o in self.orders if o.submitted_at.date() == self.now.date()]

    def history_executions(self, start_at, end_at):
        return [f for f in self.executions if start_at <= f.trade_done_at <= end_at]

    def today_executions(self):
        return [f for f in self.executions if f.trade_done_at.date() == self.now.date()]

    def cash_flow(self, start_at, end_at, page, size):
        rows = [r for r in self.flows if start_at <= r.business_time <= end_at]
        return rows[(page - 1) * size:page * size]

    def order_detail(self, key):
        self.details.append(key)
        return self.orders[int(key)]

    def submit_order(self, symbol, kind, side, qty, tif, *, submitted_price, outside_rth, remark):
        self.writes.append("submit")
        if self.error:
            raise self.error
        row = Row(order_id=str(len(self.orders)), symbol=symbol, order_type=kind, side=side, quantity=qty,
                  time_in_force=tif, outside_rth=outside_rth, price=submitted_price, remark=remark,
                  status=sdk.OrderStatus.New, submitted_at=self.now, currency="USD", executed_quantity=D(0))
        self.orders.append(row)
        return row

    def fill(self, order, quantity, price=D(4)):
        order.executed_quantity += D(quantity)
        order.status = "Filled" if order.quantity == order.executed_quantity else "PartialFilled"
        self.executions.append(Row(trade_id=str(len(self.executions)), order_id=order.order_id, price=price,
                                   quantity=D(quantity), trade_done_at=self.now, symbol=order.symbol))

    def cancel_order(self, key):
        self.writes.append("cancel")
        if self.error:
            raise self.error
        self.orders[int(key)].status = sdk.OrderStatus.Canceled

    def quote(self, symbols):
        return [Row(symbol=s, trade_status=sdk.TradeStatus.Halted if s == "HALT.US" else sdk.TradeStatus.Normal)
                for s in symbols if s != "NONE.US"]

    def depth(self, symbol):
        if symbol == "ERROR.US":
            raise ValueError("private")
        return Row(bids=[Row(price=D(4), volume=2)], asks=[Row(price=D(4), volume=3)])

    def history_candlesticks_by_offset(self, symbol, period, adjustment, forward, count, end):
        assert (period, adjustment, forward) == (sdk.Period.Day, sdk.AdjustType.NoAdjust, False)
        return [Row(timestamp=end - timedelta(days=3), close=D(4), volume=20)]


def adapter(ctx, state=None, **kwargs):
    b = PortfolioBroker(ctx, ctx, Settings(True, source="feed", **kwargs), now=lambda: ctx.now, state=state)
    for calls in (b.trade, b.market):
        calls.clock = lambda: ctx.now.timestamp()
        calls.pause = lambda seconds: setattr(ctx, "now", ctx.now + timedelta(seconds=seconds))
    return b


def test_simulated_cash_settles_by_our_own_sales():
    ctx = Context()
    ctx.cash = [cash(100, frozen=5, settling=117, withdraw=-17), cash(50, "HKD")]
    b = adapter(ctx)
    assert b.account().cash == {"USD": Cash(105, 105, 5), "HKD": Cash(50, 50, 0)}
    for side in (sdk.OrderSide.Buy, sdk.OrderSide.Sell):
        ctx.fill(ctx.submit_order("TEST.US", sdk.OrderType.LO, side, D(5), sdk.TimeInForceType.Day,
                                  submitted_price=D(4), outside_rth=sdk.OutsideRTH.RTHOnly, remark=""), 3)
    assert b.account().cash == {"USD": Cash(105, 93, 5), "HKD": Cash(50, 50, 0)}
    ctx.orders[1].submitted_at -= timedelta(days=3)  # An older order filled today.
    assert b.account().cash == {"USD": Cash(105, 93, 5), "HKD": Cash(50, 38, 0)}
    ctx.now += timedelta(days=1)
    assert b.account().cash["USD"] == Cash(105, 105, 5)


def test_cash_channels_and_foreign_holdings():
    ctx = Context()
    ctx.cash = [cash(50, "HKD", 7, 9)]
    own = Row(symbol="TEST.US", quantity=D("1.5"), available_quantity=D(1), currency="USD")
    ctx.channels = [[own], [own, Row(**(vars(own) | dict(currency="HKD"))),
                            Row(**(vars(own) | dict(symbol="TEST.HK"))),
                            Row(**(vars(own) | dict(symbol="ALT.US", market=sdk.Market.HK)))]]
    b = adapter(ctx)
    b.cfg = replace(b.cfg, simulated_account=False)
    assert b.account().cash == {"HKD": Cash(57, 48, 7), "USD": Cash(0, 0, 0)}
    ctx.cash.append(cash(70, frozen=5, settling=-1, withdraw=60))
    account = b.account()
    assert account.cash["USD"] == Cash(75, 65, 5)
    assert account.positions == {"TEST": Position(3, 2), "TEST.HK": Position(D("1.5"), 1),
                                 "TEST.US": Position(D("1.5"), 1), "ALT.US": Position(D("1.5"), 1)}


@pytest.mark.parametrize("status,expected", [
    ("New", "working"), ("PartialWithdrawal", "cancelled"), ("Canceled", "cancelled"), ("Filled", "filled"),
    ("Expired", "expired"), ("Rejected", "rejected"), ("Surprise", "unknown"),
])
def test_overlapping_orders(status, expected):
    ctx = Context()
    b = adapter(ctx, history_days=2)
    assert b.submit(BUY, "tag") == Answer("accepted", "0")
    order, = ctx.orders
    assert (order.symbol, order.side, order.order_type, order.price, order.remark) == (
        "TEST.US", sdk.OrderSide.Buy, sdk.OrderType.LO, BUY.limit, "tag")
    assert (order.time_in_force, order.outside_rth) == (sdk.TimeInForceType.Day, sdk.OutsideRTH.RTHOnly)
    order.status, order.updated_at = status, NOW + timedelta(minutes=7)
    history = b.orders(START - timedelta(days=5))
    row, = history.rows
    assert history.closed_through == START.date() - timedelta(days=1)
    assert history.complete and len(ctx.ranges) == 3 and ctx.ranges[0][1] == ctx.ranges[1][0]
    assert (row.status, row.order, row.at, row.tag) == (expected, BUY, NOW, "tag")


def test_partial_then_late_fee_and_restarts():
    ctx = Context()
    b = adapter(ctx, max_pending_fee=D("0.45"))
    assert b.capabilities.max_pending_fee == D("0.45") and b.capabilities.fee_at == "next_day"
    b.submit(BUY, "tag")
    row, = ctx.orders
    ctx.fill(row, 1)
    b.orders(START)
    assert b.fills(START).rows[0].fee is None and not ctx.details
    ctx.fill(row, 1)
    ctx.fill(row, 1)
    ctx.executions.reverse()
    history = b.orders(START)
    assert [f.fee for f in b.fills(START).rows] == [None] * 3
    b = adapter(ctx)
    b.orders(START)
    row.charge_detail = Row(currency="USD", total_amount=D("0.321"))
    fills = b.fills(START)
    assert {f.id: f.fee for f in fills.rows} == {"0": 0, "1": 0, "2": D("0.321")}
    assert b.fills(START) == fills and ctx.details == ["0", "0"]
    state = State(START, {}, {}, orders={"0": history.rows[0]}, fills={f.id: f for f in fills.rows})
    assert adapter(ctx, state).fills(START) == fills and len(ctx.details) == 2
    ctx.now += timedelta(days=1)
    assert adapter(ctx, state).fills(START) == fills and len(ctx.details) == 2
    state.fills = {k: replace(f, fee=None) for k, f in state.fills.items()}
    assert adapter(ctx, state).fills(START) == fills and len(ctx.details) == 3


def test_repeated_page_and_fund_sweep():
    ctx = Context()
    ctx.flows = [movement("deposit", 2), movement("\u8f6c\u5165\u4f59\u989d\u901a", -2)]
    ctx.cash_flow = lambda **kwargs: ctx.flows
    history = adapter(ctx, page_size=1).movements(START)
    assert history.complete and sorted(m.kind for m in history.rows) == ["conversion", "deposit"]


def test_repeated_page_of_the_asked_size_is_not_complete():
    ctx = Context()
    ctx.flows = [movement("deposit", 2), movement("deposit", 2), movement("deposit", 3)]
    assert not adapter(ctx, page_size=1).movements(START).complete
    ctx.flows[1] = movement("deposit", 2, business="Stock")
    history = adapter(ctx, page_size=1).movements(START)
    assert history.complete and len(history.rows) == 3


def test_charge_requests_are_bounded_and_reach_every_order():
    ctx = Context()
    for _ in range(8):
        adapter(ctx).submit(replace(BUY, quantity=D(1)), "tag")
        ctx.fill(ctx.orders[-1], 1)
    asked = set()
    for _ in range(8):
        before = len(ctx.details)
        b = adapter(ctx)
        for _ in range(2):
            b.orders(START)
            assert len(b.fills(START).rows) == 8
        assert len(ctx.details) - before == 3
        asked.update(ctx.details)
        ctx.now += timedelta(minutes=5)
    assert len(asked) == 8


def test_limits_and_holiday():
    ctx = Context()
    b = adapter(ctx, row_limit=1, page_size=1, max_pages=1)
    b.submit(BUY, "tag")
    ctx.fill(ctx.orders[0], 1)
    ctx.flows = [movement("deposit", 2)]
    assert not b.orders(START).complete and not b.fills(START).complete and not b.movements(START).complete
    ctx.now = NOW.replace(day=28)
    assert adapter(ctx).orders(START).closed_through == NOW.date().replace(day=24)


def test_movements_pages_types_and_overlap():
    ctx = Context()
    duplicate = movement("bank deposit", 5, START)
    ctx.flows = [movement("withdrawal", -1, START - timedelta(days=1)), duplicate, duplicate,
                 movement("unknown", 9, business="Stock"), movement("unknown", -7),
                 movement("\u8d27\u5e01\u5151\u6362\u5165\u8d26", 3),
                 movement("\u80a1\u7968\u4e70\u5165\u624b\u7eed\u8d39", -1),
                 movement("\u73b0\u91d1\u5206\u7ea2", 2), movement("\u878d\u8d44\u5229\u606f", -3),
                 movement("tax", -4), movement("fee", -2)]
    a = adapter(ctx, page_size=2, max_pages=9).movements(START)
    ctx.flows.reverse()
    b = adapter(ctx, page_size=3, history_days=1).movements(START - timedelta(days=1))
    assert a.complete and b.complete and len({r.id for r in a.rows}) == 8
    assert set(a.rows) == {r for r in b.rows if r.at >= START}
    assert {r.kind: r.amount for r in b.rows} == dict(withdrawal=-1, deposit=5, conversion=3,
                                                       dividend=2, interest=-3, other=-7, tax=-4, fee=-2)


def test_quotes_and_closes():
    ctx = Context()
    b = adapter(ctx)
    quotes = b.quotes(["NONE", "TEST", "ERROR", "HALT"])
    assert set(quotes) == {"TEST", "HALT"} and quotes["HALT"].halted
    q = quotes["TEST"]
    assert (q.bid, q.ask, q.bid_size, q.ask_size, q.source, q.halted) == (4, 4, 2, 3, "feed", False)
    assert NOW <= q.at < ctx.now
    assert closes(b, START.date(), ["TEST", "TEST.HK"]) == {"TEST": 4, "TEST.HK": 4}


def test_no_trade_bar_uses_earlier_day_and_never_looks_ahead():
    ctx = Context()
    days = []

    def bars(symbol, period, adjustment, forward, count, end):
        days.append(end.date())
        return [Row(timestamp=end, volume=0 if end.date() == NOW.date() else 2, close=D(len(days)))]

    ctx.history_candlesticks_by_offset = bars
    assert closes(adapter(ctx), NOW.date(), ["TEST"]) == {"TEST": 2}
    assert days == [NOW.date(), NOW.date() - timedelta(days=1)]
    ctx.history_candlesticks_by_offset = lambda *args: [Row(timestamp=NOW, volume=1, close=D(9))]
    with pytest.raises(ValueError, match="^broker_read_failed$"):
        closes(adapter(ctx), days[-1], ["TEST"])


@pytest.mark.parametrize("changes", [dict(kind="market"), dict(quantity=D("0.1")), dict(side="invalid"),
                                     dict(quantity=D(-1)), dict(quantity=1.5), dict(limit=None), dict(limit=D("NaN"))])
def test_refuse_before_submit(changes):
    ctx = Context()
    assert adapter(ctx).submit(replace(BUY, **changes), "tag") == Answer("rejected")
    assert not ctx.writes


@pytest.mark.parametrize("code,status", [(429, "rejected"), (None, "unknown"), (500, "unknown")])
def test_uncertain_writes_are_never_retried(code, status):
    ctx = Context()
    ctx.error = TimeoutError("private 429")
    ctx.error.code = code
    b = adapter(ctx)
    assert b.submit(BUY, "tag") == b.cancel("0") == Answer(status)
    assert ctx.writes == ["submit", "cancel"]


def test_local_budget_and_safe_read_failures():
    ctx = Context()
    b = adapter(ctx)
    b.trade.times.extend([ctx.now.timestamp()] * 14)
    assert b.submit(BUY, "tag") == b.cancel("0") == Answer("rejected")
    assert not ctx.writes
    ctx.now += timedelta(minutes=1)
    ctx.account_balance = lambda **kw: (_ for _ in ()).throw(ValueError("private"))
    with pytest.raises(ValueError, match="^broker_read_failed$") as exc:
        b.account()
    assert exc.value.__context__ is None


def test_zero_fee_and_conflicting_duplicate():
    ctx = Context()
    b = adapter(ctx)
    b.submit(replace(BUY, side="sell"), "tag")
    row, = ctx.orders
    assert row.side == sdk.OrderSide.Sell
    ctx.fill(row, 3)
    row.charge_detail = Row(currency="USD", total_amount=D(0))
    assert b.fills(START).rows[0].fee == b.fills(START).rows[0].fee == 0
    assert ctx.details == ["0"]
    ctx.today_executions = lambda: [Row(**(vars(ctx.executions[0]) | dict(price=D(5))))]
    with pytest.raises(ValueError, match="^broker_read_failed$"):
        b.fills(START)


def test_real_runner_smoke_fill_flows_and_cancel(monkeypatch):
    # Reuse the kit checkout's synthetic approval, signal history and create-only memory store.
    monkeypatch.syspath_prepend(str(Path(book.__file__).resolve().parents[3] / "tests"))
    market = pytest.importorskip("portfolio_book_market")
    market.offline(monkeypatch)
    job, ctx = market.Job(), Context()
    ctx.cash = [cash(job.limits.initial_nav_usd)]

    def run():
        broker = adapter(ctx, echoes_tag=True, state=job.j.head())  # One process per call.
        return market.runner.run(job.j, broker, job.limits, job.cfg, now=lambda: ctx.now,
                                 closes=lambda day: closes(broker, day, job.limits.allowed_symbols),
                                 history_key="synthetic", read_stop=job.read_stop,
                                 read_halt=lambda: market.build_halt_marker(halted=False, reason="test", updated_at=ctx.now))

    assert run()["reason"] == "order_accepted"
    first, = ctx.orders
    assert first.quantity == 1
    ctx.fill(first, 1)
    first.charge_detail = Row(currency="USD", total_amount=D("0.01"))
    ctx.channels = [[Row(symbol=first.symbol, currency="USD", quantity=D(1), available_quantity=D(1))]]
    ctx.flows = [movement("deposit", 5, ctx.now), movement("dividend", 1, ctx.now)]
    ctx.cash = [cash(ctx.cash[0].available_cash - D("4.01") + 6)]
    ctx.now += timedelta(minutes=5)
    assert run()["reason"] == "order_accepted"
    second = ctx.orders[1]
    assert job.j.head().tested and second.quantity > 1
    assert run()["reason"] == "working"
    ctx.now = second.submitted_at + timedelta(minutes=5)
    assert run()["reason"] == "cancel_accepted"
    assert second.status == sdk.OrderStatus.Canceled and ctx.writes == ["submit", "submit", "cancel"]
    job.cfg = market.runner.Settings("shadow")
    ctx.now += timedelta(minutes=5)
    result = run()
    assert result["broker_reconciliation"] == "exact"
    head = job.j.head()
    assert head.orders["1"].status == "cancelled" and head.flows == {"USD": 5} and head.income == {"USD": 1}
    assert balances(head) == ({"USD": ctx.cash[0].available_cash}, {first.symbol[:-3]: 1})


def test_read_only_probe_and_independent_opening(monkeypatch, capsys):
    ctx = Context()
    adapter(ctx).submit(replace(BUY, quantity=D(1)), "private-tag")
    ctx.fill(ctx.orders[0], 1)
    ctx.orders[0].charge_detail = Row(currency="USD", total_amount=D("0.01"))
    ctx.cash = [cash("7.99")]
    ctx.flows = [movement("opaque 123", 2)]
    ctx.writes.clear()
    monkeypatch.setattr(probe, "_access_secret_latest", lambda *args: "private")
    monkeypatch.setattr(probe.sdk, "Config", lambda *args, **kw: object())
    monkeypatch.setattr(probe.sdk, "TradeContext", lambda config: ctx)
    monkeypatch.setattr(probe.sdk, "QuoteContext", lambda config: ctx)

    def connect(trade, quotes, settings):
        assert not hasattr(trade, "submit_order") and not hasattr(trade, "cancel_order")
        assert settings.simulated_account
        broker = PortfolioBroker(trade, quotes, settings, now=lambda: ctx.now)
        for calls in (broker.trade, broker.market):
            calls.clock = lambda: ctx.now.timestamp()
            calls.pause = lambda seconds: setattr(ctx, "now", ctx.now + timedelta(seconds=seconds))
        return broker

    monkeypatch.setattr(probe, "PortfolioBroker", connect)
    for opening, exact in [({"USD": "10"}, True), ({"USD": "11"}, False), ({}, False)]:
        cfg = dict(login="paper", funds=["TEST"], opening_cash=opening, expected_remark="private-tag")
        monkeypatch.setenv("PORTFOLIO_SETTINGS", json.dumps(cfg))
        probe.main()
        raw = capsys.readouterr().out
        assert all(s not in raw for s in ("TEST", "private", "opaque 123", "7.99", "USD"))
        out = json.loads(raw)
        assert out["completed"] and out["cash_exact"] is exact and out["names"] == ["opaque ###"]
        assert out["all_quotes"] and out["reads_equal"] and out["movement_ids_equal"]
        assert out["charges_present"] and out["remark_echoed"] and out["calls"]["order_detail"] == 1
        assert not ctx.writes
