"""Additional failure boundaries for the shared PAPER replay fixture."""

from decimal import Decimal

import pytest
from longport import openapi as sdk

from test_intraday_paper import Crash, Rig, held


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
    r.at(10, 1)
    assert r.exit.tick()["ended"]
    r.fill()
    assert r.primary.tick()["stopped"]


def test_proven_same_day_credit_not_usable_and_unsettled_sale_excluded():
    r = Rig()
    r.move(-10000)
    r.move(10000)
    r.at(10, 0)
    assert r.primary.tick()["reason"] == "zero_size"
    r.next_day()
    r.buy()
    r.order(sdk.OrderSide.Sell, r.position)
    r.fill()
    r.primary.tick()
    r.at(10, 30)
    assert r.primary.tick()["reason"] == "zero_size"
