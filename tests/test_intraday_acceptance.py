"""Unattended PAPER recovery against the shared synthetic exchange."""

import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from longport import openapi as sdk

from longbridge_platform.application.intraday_calls import Calls
from test_intraday_budget import advance, peak
from test_intraday_paper import Crash, Rig, held


def manual(r, quantity):
    r.order(sdk.OrderSide.Sell, quantity)
    r.fill()


def test_unsent_reprice_retires_before_new_dispatch():
    r = Rig()
    r.at(10, 0, 10)

    def reprice(phase, action):
        if (phase, action) == ("after", "create_text") and r.head.attempt:
            r.hook = None
            r.mark += Decimal(".01")

    r.hook = reprice
    r.primary.tick()
    first, second = r.data["attempts"]
    assert r.data["attempts"][first]["retired"]
    assert r.sends == [second] and r.orders["1"].quantity == 9


def test_invalidated_creator_replans_exit_in_same_tick():
    r = held()
    r.at(15, 58)

    def change(phase, action):
        if (phase, action) == ("after", "create_text") and r.head.attempt:
            r.hook = None
            r.move(500)
            r.exit.tick()

    r.hook = change
    r.primary.tick()
    assert r.working and r.head.baseline == 10500
    assert sum("retired" in a for a in r.data["attempts"].values()) == 1


def test_two_post_grace_lists_across_processes_no_replay():
    r = held()
    r.at(12, 0)
    r.permit(False)

    def interrupt(phase, action):
        if (phase, action) == ("before", "submit_order"):
            raise Crash()

    r.hook = interrupt
    with pytest.raises(Crash):
        r.primary.tick()
    r.hook = None
    restarted = r.job(False)
    r.at(12, 0, 59)
    r.exit.tick()
    r.at(12, 1, 5)
    restarted.tick()
    r.at(12, 2, 4)
    r.exit.tick()
    assert not r.working and r.head.attempt
    r.at(12, 2, 5)
    r.exit.tick()
    assert len(r.working) == 1 and len(r.sends) == 2
    r.fill()
    assert r.primary.tick()["flat"]


def backlog(at_deadline):
    r = held()
    r.at(*((15, 58) if at_deadline else (12, 0)))
    start = r.now
    for _ in range(7):
        manual(r, 1)
    for _ in range(210):
        r.move(1)
    calls = []

    def record(phase, action):
        if phase == "before" and action not in ("write_text", "create_text", "quote", "depth"):
            calls.append((r.now.timestamp(), action))

    r.hook = record
    for job in (r.primary, r.exit):
        job.trade = Calls(r, clock=lambda: r.now.timestamp(), pause=lambda n: advance(r, n))
        job.next_read = 0
        job.complete = start
    for t in range(0, 120, 5):
        r.now = start + timedelta(seconds=t)
        for job in (r.primary, r.exit):
            job.tick()
            if r.working:
                assert r.working[0].quantity == 3
                r.fill()
        if len(r.data["flows"]) == 210 and not r.data["review"]:
            break
    return r, calls, start


@pytest.mark.parametrize("at_deadline", [False, True])
def test_reconciliation_spans_windows_and_never_starves_exit(at_deadline):
    r, calls, start = backlog(at_deadline)
    assert len(r.data["flows"]) == 210 and not r.data["review"]
    assert len(r.data["orders"]) == 8 + at_deadline
    assert r.now - start <= timedelta(seconds=120)
    assert peak([at for at, _ in calls]) <= 28
    sent = [at - start.timestamp() for at, method in calls if method == "submit_order"]
    print("backlog seconds", (r.now - start).total_seconds(), "peak", peak([at for at, _ in calls]), "exit", sent)
    if at_deadline:
        assert len(sent) == 1 and 0 <= sent[0] <= 30 and not r.position
    else:
        assert not sent and r.head.final == 3


@pytest.mark.parametrize("manual_first", [False, True])
def test_terminal_cancel_and_manual_sale_converge(manual_first):
    r = Rig()
    r.at(10, 0, 10)
    r.primary.tick()
    r.at(15, 57)
    r.fill(6)
    r.working[0].status = sdk.OrderStatus.Canceled
    manual(r, 1)
    if manual_first:
        late = r.fills.pop(0)
        assert r.exit.tick()["review"] and not r.working
        r.fills.insert(0, late)
    r.at(15, 58)
    r.primary.tick()
    assert r.data["orders"]["1"]["filled"] == 6
    assert r.working[0].quantity == 5
    r.fill()
    assert r.exit.tick()["flat"]


def test_owner_sale_during_dispatch_quotes_reduces_order():
    r = held()
    r.at(15, 58)

    def race(phase, action):
        if (phase, action) == ("after", "depth") and r.head.attempt:
            r.hook = None
            manual(r, 4)

    r.hook = race
    r.trace.clear()
    r.primary.tick()
    assert r.working[0].quantity == 6
    calls = [a for phase, a in r.trace if phase == "before" and a != "create_text"]
    assert calls[calls.index("submit_order") - 1] == "stock_positions"


@pytest.mark.parametrize("field", ["issued", "expires"])
def test_offset_required(field):
    r = Rig()
    r.at(10, 0, 10)
    permit = r.primary.read("permit")
    permit[field] = "2026-03-01" if field == "issued" else "2026-04-01T00:00:00"
    r.objects[r.primary.log.root + "/permit.json"] = json.dumps(permit)
    assert not r.primary.tick()["permit"] and not r.sends


@pytest.mark.parametrize("field,value", [("round_trip", 2.01), ("last_trade", 61), ("window", 61)])
def test_refuse_looser_settings(field, value):
    with pytest.raises(ValueError, match="feed_settings"):
        Rig(**{field: value})


def test_refresh_late_fee_from_detail_only(monkeypatch):
    r = held()
    original = r.today_orders

    def summary():
        return [type(o)(**{k: v for k, v in vars(o).items() if k != "charge_detail"}) for o in original()]

    monkeypatch.setattr(r, "today_orders", summary)
    r.orders["1"].charge_detail.total_amount = Decimal(".01")
    r.cash -= 1
    r.at(10, 11)
    assert not r.primary.tick()["review"]
    assert r.data["orders"]["1"]["fee"] == 1 and r.data["costs"] == [["1", 1.0]]
    r.close()
    r.orders["1"].charge_detail.total_amount = Decimal(".02")
    r.cash -= 1
    r.next_day(3)
    assert not r.data["review"] and r.data["costs"][0] == ["1", 2.0]


def test_late_credit_behind_rolled_order_cutoff():
    r = Rig()
    prior = r.now
    r.next_day(5)
    r.move(750)
    r.flows[-1].business_time = prior
    assert r.primary.tick()["flat"]
    assert r.head.baseline == r.data["peak"] == 10750
    r.next_day(8)
    assert r.head.baseline == r.data["peak"] == 10750


@pytest.mark.parametrize("difference", [900, -1100])
def test_unexplained_cash_resets_only_when_flat_next_day(difference):
    r = Rig()
    r.settings = replace(r.settings, daily_limit=1000)
    r.error = difference
    assert r.primary.tick()["review"] == "cash_mismatch"
    assert r.head.baseline == r.data["peak"] == 10000
    r.now = r.now.replace(minute=20) + timedelta(days=1)
    r.start()
    status = r.primary.tick()
    assert status["flat"] and r.data["notices"]["opening_difference"] == difference
    assert r.head.baseline == r.data["peak"] == 10000 + difference
    assert r.head.locked == (difference < 0)


def test_stale_loss_never_moves_marks_or_blocks_sale():
    r = held()
    r.mark, r.lag = Decimal("6"), 61
    for minute in (1, 3):
        r.at(10, minute)
        status = r.primary.tick()
        assert status["review"] == "missing_mark" and not r.working
        assert r.data["equity"] == r.data["peak"] == 10000 and not r.head.ended
    r.at(15, 58)
    r.primary.tick()
    assert r.working and not r.head.ended


def test_end_needs_two_fresh_breaches_a_minute_apart():
    r = held()
    r.mark = Decimal("6")
    assert not r.primary.tick()["ended"] and r.working
    r.at(10, 0, 59)
    assert not r.exit.tick()["ended"]
    r.at(10, 1, 10)
    r.lag = 61
    assert not r.exit.tick()["ended"]
    r.lag = 0
    assert r.exit.tick()["ended"]


def test_exhausted_sale_with_residual_restarts_next_session():
    r = held()
    r.at(15, 58)
    r.primary.tick()
    for job in (r.exit, r.primary):
        r.fill(2)
        r.working[0].status = sdk.OrderStatus.Expired
        job.tick()
    assert not r.working and r.position == 6
    r.next_day()
    r.at(9, 30)
    r.exit.tick()
    assert r.working[0].quantity == 6
    r.fill()
    assert r.primary.tick()["flat"]


def test_unpersisted_fresh_mark_survives_stale_tick():
    r = held()
    r.at(10, 3)
    r.mark = Decimal("9.80")
    r.primary.tick()
    r.lag = 61
    r.mark = Decimal("6")
    r.primary.tick()
    assert r.data["equity"] == 9800 and r.data["peak"] == 10000


def test_trade_fallback_needs_distinct_observations(monkeypatch):
    r = held()
    monkeypatch.setattr(r, "depth", lambda symbol: None)
    r.mark = Decimal("6")
    assert not r.primary.tick()["ended"]
    r.at(10, 1, 10)
    r.lag = 60
    assert not r.exit.tick()["ended"]
    r.lag = 0
    assert r.exit.tick()["ended"]


def test_wide_history_read_is_rate_limited_across_jobs(monkeypatch):
    r = Rig()
    r.next_day(5)
    starts = []
    original = r.cash_flow

    def read(**kwargs):
        starts.append(kwargs["start_at"])
        return original(**kwargs)

    monkeypatch.setattr(r, "cash_flow", read)
    r.error = 500
    for minute in (26, 27, 35, 36):
        r.at(9, minute)
        for job in (r.primary, r.exit):
            assert job.tick()["review"] == "cash_mismatch"
        assert sum(t.date() < r.now.date() - timedelta(days=1) for t in starts) == (2 if minute == 36 else 1)


def test_history_outage_does_not_block_position_checked_sale(monkeypatch):
    r = held()
    r.at(15, 58)

    def unavailable(**kwargs):
        raise TimeoutError()

    with monkeypatch.context() as patch:
        patch.setattr(r, "history_orders", unavailable)
        r.primary.tick()
        assert r.working and r.working[0].quantity == r.position
        r.fill()
    assert r.exit.tick()["flat"]


def test_opening_shortfall_counts_toward_total_loss():
    r = Rig()
    r.error = -3500
    assert r.primary.tick()["review"] == "cash_mismatch"
    r.now = r.now.replace(minute=20) + timedelta(days=1)
    r.start()
    assert not r.primary.tick()["ended"] and r.head.locked
    r.at(9, 21)
    assert r.exit.tick()["ended"]


def test_manual_sale_cannot_replenish_same_session_exit_attempts():
    r = held()
    r.at(15, 58)
    r.primary.tick()
    r.fill(2)
    r.working[0].status = sdk.OrderStatus.Expired
    manual(r, 1)
    r.exit.tick()
    assert r.head.intent.number == 2 and r.working[0].quantity == 7
    r.fill(2)
    r.working[0].status = sdk.OrderStatus.Expired
    manual(r, 1)
    assert r.primary.tick()["review"] == "sale_exhausted" and not r.working
    manual(r, 1)
    assert r.exit.tick()["review"] == "sale_exhausted" and not r.working
    r.next_day()
    r.at(9, 30)
    r.exit.tick()
    assert r.working[0].quantity == 3


def test_stalled_creator_never_sends_after_its_right_is_old():
    r = Rig()
    r.at(10, 0, 10)
    room, send = r.primary.trade.room, r.primary._send

    def stall(*args):
        def paced(count, priority=False):
            r.now += timedelta(seconds=95)
            room(count, priority)

        r.primary.trade.room = paced
        try:
            return send(*args)
        finally:
            r.primary.trade.room, r.primary._send = room, send

    r.primary._send = stall
    r.primary.tick()
    first = next(iter(r.data["attempts"].values()))
    assert first["retired"] and not r.sends and not r.head.attempt


def test_position_is_read_after_every_slow_check():
    r = held()
    r.at(15, 58)
    exists, send, slow = r.exists, r.primary._send, []

    def check(key):
        if slow:
            slow.clear()
            r.now += timedelta(seconds=2)
            manual(r, 4)
        return exists(key)

    def sending(*args):
        if not any("retired" in a for a in r.data["attempts"].values()):
            slow.append(1)
        return send(*args)

    r.exists, r.primary._send = check, sending
    r.primary.tick()
    r.primary.tick()
    assert len(r.sends) == 2 and r.working[0].quantity == r.position == 6


def test_retirement_survives_a_peer_append():
    r = held()
    r.at(15, 58)
    append, raced = r.primary.log.append, []

    def race(j, data, now=None):
        if any("retired" in a for a in data["attempts"].values()) and not raced:
            raced.append(1)
            head, current = r.exit.log.head()
            assert r.exit.log.append(head, current, r.now)
        return append(j, data, now)

    def sale(phase, action):
        if (phase, action) == ("after", "create_text") and r.head.attempt:
            r.hook = None
            manual(r, 4)

    r.primary.log.append, r.hook = race, sale
    r.primary.tick()
    r.primary.tick()
    assert raced and r.working and r.working[0].quantity == r.position == 6


@pytest.mark.parametrize("amount", [900, -900])
def test_record_after_the_opening_reset_is_booked_once(amount):
    r = Rig()
    r.settings = replace(r.settings, daily_limit=1000)
    first = r.now
    r.error = amount
    r.primary.tick()
    r.next_day()
    assert r.head.baseline == r.data["peak"] == 10000 + amount
    r.error = 0
    r.move(amount)
    r.flows[-1].business_time = first
    r.at(9, 45)
    r.primary.tick()
    r.next_day()
    assert r.data["peak"] == 10000 + amount and not r.data["assumed"]
    assert not r.data["review"] and not r.data.get("debit") and not r.head.ended and not r.head.locked
    r.next_day()
    assert not r.data["review"] and r.head.baseline == 10000 + amount
