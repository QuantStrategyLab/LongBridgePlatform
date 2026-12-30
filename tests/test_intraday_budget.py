"""Wall-clock replay of both jobs, including SDK invocation starts."""

import json
from collections import Counter, deque
from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest
from longport import openapi as sdk

from longbridge_platform.application.intraday_calls import Calls
from longbridge_platform.application.intraday_journal import Journal
from longbridge_platform.entrypoints.intraday import stamp
from test_intraday_paper import START, Rig, held


def advance(r, seconds):
    r.now += timedelta(seconds=seconds)


def jobs(r):
    r.now = START
    r.objects = {}
    r.start()
    for job in (r.primary, r.exit):
        job.trade = Calls(r, clock=lambda: r.now.timestamp(), pause=lambda n: advance(r, n))
    r.primary.log.seed(START, r.cash)
    r.permit()


def peak(times):
    window = deque()
    limit = 0
    for at in times:
        while window and at - window[0] >= 30:
            window.popleft()
        window.append(at)
        limit = max(limit, len(window))
    return limit


def exchange(r):
    if not r.working:
        return
    order, = r.working
    if order.side == sdk.OrderSide.Sell:
        r.fill()
    elif order.order_id in r.cancels:
        order.status = sdk.OrderStatus.Canceled
    elif not order.executed_quantity:
        r.fill(4)


def schedule(r):
    # Preserve every heartbeat around starts, trades, deadlines and receipts.
    # Sample quiet periods with a healthy peer and empty rolling call windows.
    for t in range(0, 410 * 60, 5):
        at = START + timedelta(seconds=t)
        busy = at.time() < time(9, 26) or at.time() >= time(15, 54)
        busy |= time(9, 58) <= at.time() < time(10, 4) or time(11, 3) <= at.time() < time(11, 9)
        busy |= time(11, 28) <= at.time() < time(11, 34)
        if busy or t % 600 == 0 or t % 1800 == 610 or r.working or r.head.attempt:
            yield t, at


def replay(dead):
    r = Rig()
    jobs(r)
    calls = []
    times = []
    def record(phase, action):
        if phase == "before" and action not in ("write_text", "create_text", "quote", "depth"):
            calls.append((r.now.timestamp(), job.role, action))
    r.hook = record
    for t, at in schedule(r):
        if at - r.now > timedelta(seconds=30):
            r.now = at
            r.at(at.hour, at.minute)
        r.now = at
        if r.now.time() == time(11, 5):
            r.order(sdk.OrderSide.Sell, r.position)
            r.fill()
        if r.position:
            r.mark = Decimal(1000 + t // 5 % 10) / 100
        for job in (r.primary, r.exit):
            if job.backup and t < 120:
                continue
            if job.role == dead and r.now.time() >= time(15, 57, 35):
                continue
            status = job.tick()
            if status.get("broker_at"):
                times.append(r.now.timestamp() - datetime.fromisoformat(status["broker_at"]).timestamp())
            exchange(r)
    assert max(times) <= 45
    print("calls", Counter(x[2] for x in calls), "oldest", max(times), "objects", r.head.sequence + 1)
    print("dispatch", [(time_from(at), role, op) for at, role, op in calls if op in ("submit_order", "cancel_order")])
    return r, calls


def time_from(at):
    return START.fromtimestamp(at, START.tzinfo).time()


@pytest.mark.parametrize("dead", ["primary", "exit"])
def test_day(dead):
    r, calls = replay(dead)
    combined = peak([at for at, _, _ in calls])
    print("combined", combined)
    assert combined <= 28
    for role in ("primary", "exit"):
        starts = [at for at, job, _ in calls if job == role]
        assert peak(starts) <= 15
        assert peak([at for at in starts if time_from(at) < time(15, 58)]) <= 14
        assert min(b - a for a, b in zip(starts, starts[1:], strict=False)) >= .02
    assert len(r.sends) == 3 and len(r.cancels) == 2
    sent = [at for at, _, op in calls if op == "submit_order"][-1]
    # The exit job alone closes 15 seconds after the primary would.
    late = 16 if dead == "primary" else 10
    assert 0 <= sent - START.replace(hour=15, minute=58).timestamp() <= late
    assert r.head.sequence < 500 and r.position == 0


def test_bounded_start_stale_listing_forward_probe_and_gap():
    r = Rig()
    log = Journal(r, r.primary.log.root)
    sample = json.loads(r.read_text(log.path(0)))
    r.objects.update(dict.fromkeys((log.path(n) for n in range(99999)), "{}"))
    for n in range(99999, 100005):
        sample["journal"]["sequence"], sample["prior"] = n, n - 1
        r.objects[log.path(n)] = json.dumps(sample)
    prefixes = []

    def stale(prefix):
        prefixes.append(prefix)
        return Rig.list(r, prefix)[:-2]

    r.list = stale
    j, data = log.head()
    assert j.sequence == 100004 and len(prefixes) == 1
    assert len(Rig.list(r, prefixes[0])) == 5
    other = Journal(r, log.root)
    assert other.append(j, data)
    assert not log.append(j, data)
    assert log.head()[0].sequence == 100005 and len(prefixes) == 1
    r.objects[log.path(100007)] = "{}"
    with pytest.raises(ValueError, match="journal_gap"):
        log.head()


def test_peak_coalesces_and_survives_a_lower_mark():
    r = Rig()
    r.buy()
    n = r.head.sequence
    for i in range(1, 12):
        r.at(10, 2, i * 5)
        r.mark = Decimal(1000 + i) / 100
        r.primary.tick()
    assert r.head.sequence == n + 1
    r.at(10, 3, 5)
    r.mark = Decimal("10")
    r.primary.tick()
    assert r.head.sequence == n + 2 and r.data["peak"] == 10110
    r.mark = Decimal("10.15")
    r.primary.tick()
    assert r.head.sequence == n + 2
    r.permit(False)
    r.primary.tick()
    assert r.working and r.data["peak"] == 10150


@pytest.mark.parametrize("method", ["today_orders", "account_balance", "cash_flow", "submit_order", "cancel_order"])
def test_throttle_is_failed_read_not_unknown(monkeypatch, method):
    r = Rig()
    r.at(10, 0, 10)
    calls = []

    def throttle(*args, **kwargs):
        calls.append(1)
        raise RuntimeError("429 too many requests")

    r.primary.history = None
    monkeypatch.setattr(r, method, throttle)
    status = r.primary.tick()
    assert status["review"] == "throttled" and not status["flat"]
    assert "unknown" not in json.dumps(r.data["attempts"])
    assert calls == [1]


@pytest.mark.parametrize("age", [45, 46, 120, 121])
def test_peer_read_age_is_independent_of_progress(age):
    r = Rig()
    r.at(10, 0, 10)
    peer = r.primary.read("exit")
    peer["broker_at"] = stamp(r.now - timedelta(seconds=age))
    r.objects[r.primary.log.root + "/exit.json"] = json.dumps(peer)
    status = r.primary.tick()
    assert status["lost_supervision"] == r.head.locked == (age > 120)
    assert bool(r.data["attempts"]) == bool(r.sends) == (age <= 45)


@pytest.mark.parametrize("age", [46, 120, 121])
def test_slow_account_read_with_live_heartbeat(age):
    r = held()
    r.at(10, 2)
    peer = dict(r.exit.read("primary"), broker_at=stamp(r.now - timedelta(seconds=age)))
    r.objects[r.exit.log.root + "/primary.json"] = json.dumps(peer)
    r.exit.tick()
    assert r.head.locked == bool(r.working) == (age > 120)


def test_idle_reads_and_close_history():
    r = Rig()
    jobs(r)
    r.primary.tick()
    r.at(9, 21)
    r.primary.tick()
    r.trace.clear()
    r.at(9, 21, 15)
    r.primary.tick()
    assert not any(m == "today_orders" for _, m in r.trace)
    r.at(9, 21, 20)
    r.primary.tick()
    idle = [m for phase, m in r.trace if phase == "before" and m not in ("write_text", "quote", "depth", "create_text")]
    assert idle == ["today_orders", "today_executions", "account_balance", "stock_positions"]
    r.at(15, 59)
    r.primary.tick()
    r.at(16, 0)
    r.primary.tick()
    assert r.trace.count(("before", "history_orders")) == 1
