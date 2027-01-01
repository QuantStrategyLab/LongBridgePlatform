"""Additional failure boundaries for the shared PAPER replay fixture."""

from datetime import date
from decimal import Decimal

import pytest
from longport import openapi as sdk

from test_intraday_paper import Crash, Rig, Row, held


@pytest.mark.parametrize("phase", ["before", "after"])
def test_calendar_crash_does_not_acquire_a_right(phase):
    r = Rig()

    def interrupt(when, action):
        if when == phase and action == "trading_days":
            raise Crash()

    r.hook = interrupt
    with pytest.raises(Crash):
        r.job(False)
    r.hook = None
    assert not r.head.attempt and not r.sends
    r.buy()
    r.close()


def test_cash_outage_does_not_block_reduction(monkeypatch):
    r = held()
    r.at(15, 58, 15)

    def unavailable(currency):
        raise TimeoutError

    with monkeypatch.context() as m:
        m.setattr(r, "account_balance", unavailable)
        assert r.exit.tick()["review"] == "cash_unavailable"
        assert r.data["account"]["settled"] == 0
        assert r.working and r.head.closing
        r.fill()
        assert not r.primary.tick()["flat"]
    assert r.exit.tick()["flat"]


def test_no_third_sale_after_two_terminal_failures():
    r = held()
    r.at(15, 58)
    r.primary.tick()
    r.working[0].status = sdk.OrderStatus.Expired
    r.exit.tick()
    r.working[0].status = sdk.OrderStatus.Expired
    assert r.primary.tick()["review"] == "sale_exhausted"
    assert r.exit.tick()["review"] and not r.working
    assert len(r.sends) == 3
    r.order(sdk.OrderSide.Sell, r.position)
    r.fill()
    assert r.primary.tick()["flat"]


def test_exact_loss_boundary_and_cap_above_sleeve():
    r = Rig()
    r.move(10000)
    r.next_day()
    r.buy()
    r.mark = Decimal("6.51")
    assert not r.primary.tick()["ended"]
    r.mark = Decimal("6.50")
    assert not r.exit.tick()["ended"]
    r.at(10, 1, 10)
    assert r.exit.tick()["ended"]
    r.fill()
    assert r.primary.tick()["stopped"]


def test_proven_same_day_credit_not_usable_and_unsettled_sale_excluded():
    r = Rig()
    r.move(-10000)
    r.move(10000)
    r.at(10, 0, 10)
    assert r.primary.tick()["reason"] == "zero_size"
    r.next_day()
    r.buy()
    r.order(sdk.OrderSide.Sell, r.position)
    r.fill()
    r.settled = r.cash  # Even if the broker would allow immediate reuse.
    r.primary.tick()
    r.at(10, 30, 10)
    assert r.primary.tick()["reason"] == "zero_size"
    assert not r.working


@pytest.mark.parametrize("known", [True, False])
def test_partial_manual_sale_reserves_net_or_gross(known):
    r = Rig()
    r.at(10, 0, 10)
    r.order(sdk.OrderSide.Buy, 6)
    r.fill()
    sale = r.order(sdk.OrderSide.Sell, 6)
    r.fee = Decimal("0.03")
    r.fill(2)
    sale.status = sdk.OrderStatus.Canceled
    if not known:
        sale.charge_detail.total_amount = None
    r.settled = r.cash
    r.primary.tick()
    assert r.data["account"]["settled"] == (4000 if known else 3997)
    assert r.data["review"] == ("" if known else "missing_fee")


def test_fills_in_other_securities_are_not_spendable_today():
    r = Rig()
    r.at(9, 59)
    for side in (sdk.OrderSide.Buy, sdk.OrderSide.Sell):
        order = r.order(side, 2)
        order.symbol = "OTHER.US"
        r.fill()
        r.fills[-1].symbol = order.symbol
    value = round(sum(f.price * f.quantity for f in r.fills) * 100)
    assert r.primary.tick()["flat"] and value > 0
    assert r.data["account"]["settled"] == r.cash - value
    r.next_day()
    r.primary.tick()
    assert r.data["account"]["settled"] == r.cash


@pytest.mark.parametrize("sale,session", [
    (date(2026, 3, 6), date(2026, 3, 9)),
    (date(2026, 4, 2), date(2026, 4, 6)),
])
def test_sale_released_on_next_session_despite_stale_broker(sale, session):
    r = Rig()
    r.next_day((sale - r.now.date()).days)
    r.buy()
    r.close()
    assert r.data["account"]["settled"] == 0
    r.next_day((session - sale).days)
    r.settled = 0
    assert r.primary.tick()["flat"]
    assert r.data["account"]["settled"] == r.cash


def sold_at_a_fraction():
    """A filled market sale whose price and charge the broker reports with fractions of a cent."""
    r = Rig()
    r.buy()
    r.at(15, 58)
    assert r.primary.tick()["state"] == "closing"
    sale, = r.working
    r.fill()
    sale.price = Decimal("41.385")
    sale.charge_detail.total_amount = Decimal("0.0012")
    return r


def test_market_sale_with_a_fractional_price_is_booked():
    r = sold_at_a_fraction()
    r.at(16, 0)
    status = r.exit.tick()
    assert status["flat"] and not status["review"]


def test_market_sale_missed_all_evening_is_booked_on_the_next_session():
    r = sold_at_a_fraction()
    r.next_day()
    status = r.primary.tick()
    assert status["flat"] and not status["review"] and not status["alarm"]
    sends = len(r.sends)
    r.buy()
    assert len(r.sends) == sends + 1


def test_cost_counts_half_the_spread(monkeypatch):
    r = Rig()

    def depth(symbol):
        return Row(bids=[Row(price=r.mark - Decimal("0.02"), volume=30)], asks=[Row(price=r.mark, volume=50)])

    monkeypatch.setattr(r, "depth", depth)
    r.buy()
    [[_, cost]] = r.data["costs"]
    assert cost == pytest.approx(float(100 / (r.mark - Decimal("0.01"))))
