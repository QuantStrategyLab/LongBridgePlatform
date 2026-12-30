"""Offline SDK replay. The journal and exchange outlive either process."""

import json
from dataclasses import replace
from datetime import datetime, time, timedelta
from decimal import Decimal
from functools import wraps
from itertools import count
from types import SimpleNamespace as Row

import pytest
from longport import openapi as sdk
from quant_research.research.intraday_engine import Market
from quant_research.research.intraday_noise_area import session

from longbridge_platform.entrypoints.intraday import Binding, Job, NY, Settings, stamp, tag

START = datetime(2026, 3, 2, 9, 20, tzinfo=NY)
PRICE = Decimal("10")
BASE = dict(o=100, h=100, l=100, c=100, v=1)
HISTORY = (session(dict.fromkeys(range(390), BASE)),) * 14


class Crash(BaseException):
    pass


def boundary(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        try:
            self.event("before", method.__name__)
            result = method(self, *args, **kwargs)
            self.event("after", method.__name__)
            return result
        except AssertionError as exc:
            pytest.fail(str(exc))
    return call


class Rig:
    def __init__(self, **kwargs):
        self.settings = Settings("memory", "test", "binding", "v1", 10000, 5000, 0,
                                 shadow=False, transient=("cancelled", "expired"), **kwargs)
        self.now = START
        self.orders, self.fills, self.flows, self.objects = {}, [], [], {}
        self.trace, self.sends, self.cancels = [], [], []
        self.crash = self.hook = None
        self.half = self.halt = self.stale = self.lost = self.offline = False
        self.lag, self.mark, self.fee = 0, PRICE, Decimal(0)
        self.cash = self.settled = 10000
        self.position = self.error = 0
        self.extra = False
        self.start()
        self.primary.log.seed(self.now.replace(hour=0, minute=0), self.cash)
        self.permit()
        self.ready()

    def start(self):
        self.binding = Binding("PAPER", "test", self.settings.credential, self.now + timedelta(days=60), self, self, self.feed)
        self.primary, self.exit = self.job(False), self.job(True)

    def job(self, backup):
        job = Job(self.settings, self.binding, self, backup=backup, clock=lambda: self.now)
        # These single-step fault injections sample arbitrary intervals between calls.
        job.trade.clock = count(0, 31).__next__
        return job

    def permit(self, enabled=True):
        self.objects[self.primary.log.root + "/permit.json"] = json.dumps(dict(
            scope="PAPER", account="test", enabled=enabled, revision="v1", issued=stamp(self.now),
            expires=stamp(self.now + timedelta(days=60))))

    def ready(self):
        self.primary.tick()
        self.exit.tick()
        self.at(9, 25)
        assert not self.primary.tick()["locked"] or self.head.ended or self.head.entry

    @property
    def head(self): return self.primary.log.head()[0]

    @property
    def data(self): return self.primary.log.head()[1]

    def at(self, hour, minute, second=0):
        self.now = self.now.replace(hour=hour, minute=minute, second=second)
        # Between sampled intervals both independent schedulers have kept publishing.
        for name in ("exit", "primary"):
            key = self.primary.log.root + "/" + name + ".json"
            if key in self.objects:
                self.objects[key] = json.dumps(dict(json.loads(self.objects[key]), at=stamp(self.now), broker_at=stamp(self.now)))

    def next_day(self, days=1):
        self.now = self.now.replace(hour=9, minute=20, second=0) + timedelta(days=days)
        self.settled = self.cash
        self.start()
        self.ready()

    def event(self, phase, action):
        self.trace.append((phase, action))
        self.invariants()
        if self.crash == len(self.trace):
            raise Crash()
        if self.hook:
            self.hook(phase, action)

    def invariants(self):
        assert self.position >= 0
        assert sum(o.side == sdk.OrderSide.Sell for o in self.working) <= 1
        assert len(self.sends) == len(set(self.sends))
        if self.now.time() >= time(16) and not self.halt:
            assert self.position == 0

    def list(self, prefix): return [key for key in self.objects if key.startswith(prefix)]

    def exists(self, key): return key in self.objects

    def read_text(self, key): return self.objects[key]

    @boundary
    def write_text(self, key, value):
        assert "/journal/" not in key
        self.objects[key] = value

    @boundary
    def create_text(self, key, value, content_type):
        if key in self.objects:
            return False
        self.objects[key] = value
        return True

    @boundary
    def trading_days(self, market, start, end):
        return Row(trading_days=[start], half_trading_days=[start] if self.half else [])

    def feed(self, source, now):
        if self.stale:
            raise TimeoutError
        bars = dict.fromkeys(range(390), BASE)
        for i in range(29, 390, 30):
            bars[i] = dict(BASE, c=104)
        return Market(now, time(16), bars, now, 100, HISTORY, {})

    @boundary
    def quote(self, symbols):
        if self.offline:
            raise TimeoutError
        return [Row(symbol=s, timestamp=self.now - timedelta(seconds=self.lag), last_done=self.mark,
                    trade_status=sdk.TradeStatus.Halted if self.halt else sdk.TradeStatus.Normal) for s in symbols]

    @boundary
    def depth(self, symbol):
        return Row(bids=[Row(price=self.mark, volume=30)], asks=[Row(price=self.mark, volume=50)])

    @boundary
    def account_balance(self, currency):
        info = Row(currency="USD", available_cash=Decimal(self.cash + self.error) / 100,
                   withdraw_cash=Decimal(self.settled) / 100, frozen_cash=0, settling_cash=0)
        infos = [info, Row(**{**vars(info), "currency": "EUR"})] if self.extra else [info]
        return [Row(cash_infos=infos)]

    @boundary
    def stock_positions(self):
        rows = [Row(symbol=self.fills[-1].symbol if self.fills else "TQQQ.US", quantity=self.position, currency="USD", available_quantity=self.position)]
        if self.extra:
            rows.append(Row(symbol="OTHER.US", quantity=10))
        return Row(channels=[Row(account_channel="synthetic", positions=rows)])

    @boundary
    def cash_flow(self, start_at, end_at, page, size):
        rows = [f for f in self.flows if start_at <= f.business_time <= end_at]
        return rows[(page - 1) * size:page * size]

    def move(self, amount):
        self.cash, self.settled = self.cash + amount, self.settled + amount
        self.flows.append(Row(currency="USD", business_type=sdk.BalanceType.Cash,
                              business_time=self.now, balance=Decimal(abs(amount)) / 100,
                              direction="In" if amount > 0 else "Out"))

    @boundary
    def history_orders(self, start_at, end_at):
        return [o for o in self.orders.values() if start_at <= o.submitted_at <= end_at]

    @boundary
    def history_executions(self, start_at, end_at):
        return [f for f in self.fills if start_at <= f.trade_done_at <= end_at]

    @boundary
    def today_orders(self):
        return [o for o in self.orders.values() if o.submitted_at.date() == self.now.date()]

    @boundary
    def today_executions(self):
        return [f for f in self.fills if f.trade_done_at.date() == self.now.date()]

    @boundary
    def order_detail(self, key):
        return self.orders[key]

    @property
    def working(self):
        return [o for o in self.orders.values() if o.status in (sdk.OrderStatus.New, sdk.OrderStatus.PartialFilled)]

    @boundary
    def submit_order(self, symbol, kind, side, qty, tif, *, submitted_price, outside_rth, remark):
        j = self.head
        assert not self.halt and not self.working and j.attempt == "submit"
        assert remark.split("-")[0] == tag(j.intent) and j.intent.shares == int(qty) > 0
        assert tif == sdk.TimeInForceType.Day and outside_rth == sdk.OutsideRTH.RTHOnly
        assert time(9, 30) <= self.now.time() < time(16) and symbol == j.intent.symbol + ".US"
        assert remark == next(reversed(self.data["attempts"])) and "retired" not in self.data["attempts"][remark]
        if side == sdk.OrderSide.Buy:
            assert self.primary.read("permit")["enabled"] and j.intent.check.time() <= time(15, 30)
            assert not self.position and kind == sdk.OrderType.LO and submitted_price == self.mark
            assert submitted_price * qty * 100 <= self.settled
        else:
            assert self.position == qty and kind == sdk.OrderType.MO and not submitted_price
        self.sends.append(remark)
        result = self.order(side, qty, remark, submitted_price)
        result.symbol = symbol
        if self.lost:
            raise TimeoutError
        return result

    def order(self, side, qty, remark="", price=None):
        key = str(len(self.orders) + 1)
        self.orders[key] = Row(order_id=key, symbol="TQQQ.US", submitted_at=self.now, currency="USD",
            executed_quantity=0, price=price, quantity=qty, side=side, status=sdk.OrderStatus.New,
            order_type=sdk.OrderType.LO if price else sdk.OrderType.MO, outside_rth=sdk.OutsideRTH.RTHOnly,
            time_in_force=sdk.TimeInForceType.Day, remark=remark, charge_detail=Row(currency="USD", total_amount=0))
        return self.orders[key]

    @boundary
    def cancel_order(self, key):
        assert self.head.broker_id == key and self.head.attempt == "cancel"
        self.cancels.append(key)

    def fill(self, qty=None):
        order, = self.working
        qty = int(qty or order.quantity - order.executed_quantity)
        order.executed_quantity += qty
        order.executed_price = self.mark
        order.charge_detail.total_amount += self.fee
        order.status = sdk.OrderStatus.Filled if order.executed_quantity == order.quantity else sdk.OrderStatus.PartialFilled
        self.fills.append(Row(trade_id=str(len(self.fills)), order_id=order.order_id, symbol=order.symbol,
                              trade_done_at=self.now, price=self.mark, quantity=qty))
        signed = qty if order.side == sdk.OrderSide.Buy else -qty
        self.position += signed
        self.cash -= int((signed * self.mark + self.fee) * 100)
        self.settled = min(self.cash, self.settled)
        self.invariants()

    def buy(self):
        self.at(10, 0, 10)
        result = self.primary.tick()
        assert result["state"] == "entering", result
        assert self.cancels
        self.fill()
        proof = self.exit.tick()
        assert proof["state"] == "held", proof

    def close(self):
        self.at(15, 58)
        status = self.primary.tick()
        assert status["state"] == "closing", status
        self.fill()
        self.at(16, 0)
        assert self.exit.tick()["flat"]
        self.at(16, 5)
        assert self.primary.tick()["flat"]


def test_lost_response_late_fill_cancel_and_partial_sale():
    r = Rig()
    r.lost = True
    r.at(10, 0, 10)
    assert r.primary.tick()["state"] == "entering"
    assert r.cancels == ["1"]
    r.fill(2)
    r.exit.tick()
    r.fill(3)
    r.working[0].status = sdk.OrderStatus.Canceled
    assert r.exit.tick()["state"] == "held"
    r.permit(False)
    assert r.exit.tick()["closing"]
    r.fill(3)
    assert r.primary.tick()["position"] == 2
    r.working[0].status = sdk.OrderStatus.Canceled
    assert r.exit.tick()["attempt"] == "submit"
    assert r.head.intent.number == 2
    r.fill()
    assert r.primary.tick()["stopped"]
    assert len(r.sends) == 3


def test_healthy_month():
    r = Rig()
    for i in range(22):
        if i:
            r.next_day(3 if r.now.weekday() == 4 else 1)
        r.buy()
        r.close()
    assert len(r.sends) == 44
    assert len(r.data["costs"]) == 20 and not r.data["expensive"]


@pytest.mark.parametrize("scope,account,credential", [
    ("LIVE", "test", "binding"), ("PAPER", "different", "binding"), ("PAPER", "test", "other"),
])
def test_binding_refused_before_broker_read(scope, account, credential):
    r = Rig()
    r.trace.clear()
    r.binding = replace(r.binding, scope=scope, account=account, credential=credential)
    with pytest.raises(ValueError, match="paper_binding"):
        r.job(False)
    assert not r.trace


@pytest.mark.parametrize("cause", ["stale", "age", "half", "missing", "expired", "late", "backup", "window"])
def test_no_entry(cause):
    r = Rig(window=20)
    r.at(10, 0, 10)
    if cause == "stale":
        r.stale = True
    if cause == "age":
        r.lag = 61
    if cause == "half":
        r.half = True
        r.primary = r.job(False)
        r.primary.ready = START
    if cause == "missing":
        r.objects.pop(r.primary.log.root + "/permit.json")
    if cause == "expired":
        r.primary.binding = replace(r.binding, refreshed_until=r.now)
    if cause in ("late", "window"):
        r.at(*{"late": (15, 31, 1), "window": (10, 0, 21)}[cause])
    status = (r.exit if cause == "backup" else r.primary).tick()
    assert status["flat"] and not r.sends


def held():
    r = Rig()
    r.buy()
    return r


def test_stale_feed_deadline_halt_and_failover():
    r = held()
    r.stale = r.offline = True
    r.at(10, 30, 59)
    assert r.primary.tick()["state"] == "held"
    r.at(10, 31)
    assert r.exit.tick()["closing"] and r.working
    r.fill()
    assert r.exit.tick()["flat"]

    r = held()
    r.at(15, 58)
    assert r.exit.tick()["state"] == "held"
    r.halt = True
    r.now += timedelta(seconds=15)
    result = r.exit.tick()
    assert result["alarm"] == "close_incident" and not r.working
    r.at(16, 0)
    assert not r.exit.tick()["flat"]
    r.halt = False
    r.next_day()
    r.at(9, 30)
    assert r.exit.tick()["closing"] and r.working
    r.fill()
    assert r.primary.tick()["flat"]


def test_peer_dies_and_missing_permit_cannot_veto_exit():
    r = held()
    r.now += timedelta(seconds=60)
    assert r.exit.tick()["alarm"] == "lost_supervision"
    r.fill()
    assert r.exit.tick()["stopped"]
    r = held()
    r.objects.pop(r.primary.log.root + "/permit.json")
    assert r.exit.tick()["closing"] and r.working


def test_two_exit_creators_interleave_on_same_sequence():
    r = held()
    r.at(15, 58, 15)

    def race(phase, action):
        if (phase, action) == ("before", "create_text"):
            r.hook = None
            assert r.exit.tick()["closing"]
    r.hook = race
    assert r.primary.tick()["closing"]
    assert len(r.sends) == 2 and len(r.working) == 1
    r.fill()
    assert r.primary.tick()["flat"]


@pytest.mark.parametrize("change", ["permit", "clock", "rollover", "book"])
def test_recheck_after_reservation(change):
    r = Rig()
    r.at(15, 30, 10)

    def pause(phase, action):
        if (phase, action) == ("after", "create_text") and r.head.attempt == "submit":
            r.hook = None
            if change == "permit":
                r.permit(False)
            elif change == "book":
                r.mark += 1
            else:
                r.now += timedelta(days=1) if change == "rollover" else timedelta(seconds=51)
    r.hook = pause
    r.primary.tick()
    assert "retired" in next(iter(r.data["attempts"].values()))
    r.exit.tick()
    assert len(r.sends) == int(change == "book")


def test_unknown_sale_recovers_after_two_reads_over_rollover():
    r = held()
    r.at(15, 58)
    def crash(phase, action):
        if (phase, action) == ("before", "submit_order"):
            raise Crash
    r.hook = crash
    with pytest.raises(Crash):
        r.primary.tick()
    r.hook = None
    pending = r.head.intent
    r.next_day()
    r.at(10, 0, 10)
    result = r.exit.tick()
    assert result["alarm"] == "close_incident" and r.head.intent == pending and r.working


def test_deposit_withdraw_manual_sale_and_ignored_assets():
    r = Rig()
    r.extra = True
    r.move(-6000)
    assert r.primary.tick()["notices"] == ["other_currency", "other_fund"]
    assert r.data["peak"] == 4000
    r.move(10000)
    r.buy()
    assert r.position == 4 and not r.head.ended
    r.order(sdk.OrderSide.Sell, 2)
    r.fill()
    result = r.primary.tick()
    assert result["state"] == "held" and result["position"] == 2
    r.close()
    r.next_day()
    r.buy()
    assert r.position == 10
    r.order(sdk.OrderSide.Sell, 10)
    r.fill()
    assert r.primary.tick()["flat"] and not r.working


def test_manual_purchase_is_reconciled_and_reduced():
    r = Rig()
    r.at(10, 0, 10)
    r.order(sdk.OrderSide.Buy, 3)
    r.fill()
    assert r.primary.tick()["state"] == "held"
    r.close()
    assert len(r.sends) == 1


def test_cash_review_auto_clears_and_still_closes():
    r = Rig()
    r.at(10, 0, 10)
    r.error = 100
    assert r.primary.tick()["review"] == "cash_mismatch" and not r.working
    r.error = 0
    r.buy()
    r.error = 1
    r.at(15, 58)
    assert r.primary.tick()["review"] == "cash_mismatch" and r.working
    r.fill()
    assert not r.exit.tick()["flat"]
    r.error = 0
    assert r.primary.tick()["flat"]


def test_daily_and_permanent_loss_boundaries():
    r = Rig()
    r.primary.s = replace(r.settings, daily_limit=100)
    r.buy()
    r.mark = Decimal("9.90")
    assert r.primary.tick()["closing"]
    r.fill()
    assert r.primary.tick()["stopped"]
    r.next_day()
    r.buy()
    r.mark = Decimal("6")
    assert not r.primary.tick()["ended"] and r.working
    r.fill()
    assert r.exit.tick()["stopped"]
    r.next_day()
    r.at(10, 0, 10)
    assert r.primary.tick()["ended"] and not r.working


def test_monthly_cost_stop_and_reset():
    r = Rig()
    r.fee = Decimal("0.06")
    for i in range(10):
        if i:
            r.next_day()
        r.buy()
        r.close()
    assert r.data["expensive"]
    r.next_day()
    r.at(10, 0, 10)
    assert r.primary.tick()["expensive"] and not r.working
    r.next_day(21)
    r.buy()
    assert len(r.data["costs"]) == 1


@pytest.mark.parametrize("sale", [False, True])
def test_crash_on_every_boundary(sale):
    def setup():
        r = held() if sale else Rig()
        r.at(*((15, 58) if sale else (10, 0, 10)))
        r.trace.clear()
        return r

    baseline = setup()
    baseline.primary.tick()
    for n, event in enumerate(baseline.trace, 1):
        r = setup()
        r.crash = n
        with pytest.raises(Crash):
            r.primary.tick()
        assert r.trace[-1] == event
        r.crash = None
        r.exit.tick()
        r.job(False).tick()
        r.invariants()
        assert len(r.cancels) <= 1 and len(r.sends) <= 1 + sale


def test_broken_journal_and_late_evidence():
    r = held()
    missing = r.fills.pop()
    assert r.primary.tick()["review"] == "await_fills"
    r.fills.append(missing)
    assert not r.exit.tick()["review"]
    r.objects.pop(r.primary.log.path(1))
    r.primary = r.job(False)  # Startup validates the whole active prefix.
    assert r.primary.tick()["review"] == "journal_gap"


def test_malformed_permit_and_late_charge():
    r = held()
    r.orders["1"].charge_detail.total_amount = Decimal("0.01")
    r.cash -= 1
    permit = r.primary.read("permit")
    permit.pop("issued")
    r.objects[r.primary.log.root + "/permit.json"] = json.dumps(permit)
    assert r.exit.tick()["closing"] and r.working
    assert r.data["costs"] == [["1", 1.0]]
    r.fill()
    r.at(16, 5)
    status = r.primary.tick()
    assert status["flat"] and set(status["receipts"]) == {"close+0", "close+5"}


def test_cancel_races_terminal_fill():
    r = Rig()
    r.at(10, 0, 10)

    def race(phase, action):
        if (phase, action) == ("after", "create_text") and r.head.attempt == "cancel":
            r.hook = None
            r.fill()
    r.hook = race
    assert r.primary.tick()["state"] == "held" and not r.cancels
    r.close()


def test_shadow_day():
    r = Rig()
    r.now, r.settings = START, replace(r.settings, shadow=True)
    r.start()
    r.primary.log.seed(START, r.cash)
    r.permit()
    r.ready()
    for minute in range(0, 391, 30):
        at = START + timedelta(minutes=10 + minute)
        r.at(at.hour, at.minute, 10)
        r.primary.tick()
        r.exit.tick()
    r.at(16, 5)
    assert r.exit.tick()["flat"]
    assert r.data["samples"]["primary"]["1000+10"]["reason"] == "buy"
    assert not r.sends and not r.cancels
