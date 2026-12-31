"""Replay both five-second schedulers against one exchange and one virtual clock."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, time, timedelta
from queue import Queue
from threading import current_thread

import pytest
from longport import openapi as sdk

from longbridge_platform.application.intraday_calls import Calls
from longbridge_platform.application.intraday_feed import Feed
from longbridge_platform.entrypoints.intraday import Job, stamp
from scripts.deploy_intraday import completed
from test_intraday_budget import advance, jobs, peak
from test_intraday_paper import START, Crash, Rig, held
from test_intraday_start import Quotes


@pytest.fixture(params=[.05, .4])
def delay(request):
    return request.param


def replay(r, delay, start, end, fault=None):
    # Only one job runs at a time. Hand over at each simulated I/O or scheduler sleep.
    waiting, wake = Queue(), [Queue(), Queue()]
    due = [start, start if start > START else START + timedelta(minutes=2)]
    calls, results = [], {}
    roles = [r.primary, r.exit]
    r.now = start

    def pause(seconds):
        if seconds > 0:
            i = current_thread().index
            waiting.put(r.now + timedelta(seconds=seconds))
            wake[i].get(timeout=10)

    r.sleep = pause
    detail = r.order_detail

    def read_detail(key):
        order = detail(key)
        if order.status == sdk.OrderStatus.Filled:
            results.setdefault(key, r.now)
        return order

    def event(phase, action):
        if phase == "before":
            if action not in ("depth", "quote", "write_text", "create_text", "trading_days"):
                calls.append(r.now.timestamp())
            if fault:
                fault(phase, action)
            pause(delay)
        elif fault:
            fault(phase, action)
        if phase == "after" and action == "submit_order" and r.working and not r.working[0].executed_quantity:
            r.fill()

    def run(i):
        current_thread().index = i
        wake[i].get(timeout=10)
        job = roles[i]
        kwargs = dict(clock=lambda: r.now.timestamp(), pause=pause)
        job.trade = Calls(r, **kwargs)
        job.next_read = 0
        q = Calls(r, quotes=True, **kwargs)
        feed = job.binding.feed

        def poll(source, at):
            pause(delay)
            return feed(source, at)

        job.binding = replace(job.binding, quotes=q, feed=poll)
        try:
            while r.now < end:
                try:
                    job.tick()
                except Crash:
                    job = roles[i] = r.job(bool(i))
                    setattr(r, job.role, job)
                    job.trade = Calls(r, **kwargs)
                    job.binding = replace(job.binding, quotes=q, feed=poll)
                pause(5 - (r.now.timestamp() - 2.5 * i) % 5)
        finally:
            job.binding = replace(job.binding, feed=feed)
            waiting.put(None)

    r.hook, r.order_detail = event, read_detail
    with ThreadPoolExecutor(2) as workers:
        tasks = [workers.submit(run, i) for i in range(2)]
        while any(due):
            i = min((i for i in (1, 0) if due[i]), key=due.__getitem__)
            r.now = due[i]
            wake[i].put(True)
            due[i] = waiting.get(timeout=10)
        for task in tasks:
            task.result()
    r.hook, r.order_detail = None, detail
    r.peak_calls = peak(calls)
    assert r.peak_calls <= 30
    return results


def at(hour, minute, second=0):
    return START.replace(hour=hour, minute=minute, second=second)


def session(shadow=False, cash=10000):
    r = Rig()
    r.settings = replace(r.settings, shadow=shadow)
    r.cash = r.settled = cash
    jobs(r)
    return r


def full_day(r, delay, mode, fault=None):
    ages, locks = [], []
    peer_age = Job._peer_age

    def measure(job, peer, now):
        if peer.get("broker_at") and now >= at(9, 25):
            ages.append((now - datetime.fromisoformat(peer["broker_at"])).total_seconds())
        return peer_age(job, peer, now)

    def observe(phase, action):
        if (phase, action) == ("after", "create_text") and r.now < at(15, 58) and r.head.locked:
            locks.append(r.now)
        if fault:
            fault(phase, action)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Job, "_peer_age", measure)
        results = replay(r, delay, START, at(16, 10), observe)
    print(mode, delay, "max broker age", max(ages), "peak", r.peak_calls, flush=True)
    assert not locks and max(ages) <= 120
    assert not r.position and not r.working and not r.head.attempt
    for job in (r.primary, r.exit):
        assert job.status["flat"] and not job.status["lost_supervision"]
    return results


@pytest.mark.parametrize("shadow", [True, False])
def test_full_session(delay, shadow):
    # Leave room for a reversal without spending unsettled sale proceeds.
    r = session(shadow, cash=20000)
    q = Quotes()
    bars = [q.bar(i, close=104 if i == 29 else 96 if i % 30 == 29 else 100) for i in range(390)]
    q.candlesticks = lambda *args: bars
    for job in (r.primary, r.exit):
        job.binding = replace(job.binding, feed=Feed(q))
    results = full_day(r, delay, "shadow" if shadow else "reversal")
    if shadow:
        assert not r.sends
        for role in ("primary", "exit"):
            row = r.primary.read(role)
            assert completed(row, role, "v1", r.now) == START.date()
            assert row["samples"] == r.data["samples"][role]
        assert r.data["samples"]["primary"]["1000+10"]["action"] == "buy"
        assert r.data["samples"]["primary"]["1030+10"]["target"] == "SQQQ"
        assert r.data["samples"]["exit"]["1000+10"]["reason"] == "entry_closed"
    else:
        assert [(o.symbol, o.side) for o in r.orders.values()] == [
            (fund + ".US", side) for fund in ("TQQQ", "SQQQ") for side in (sdk.OrderSide.Buy, sdk.OrderSide.Sell)]
        assert at(15, 58) <= r.orders["4"].submitted_at < at(15, 58, 15)
        assert not r.position and r.primary.read("primary")["flat"]
        assert all(results[k] - o.submitted_at <= timedelta(seconds=10) for k, o in r.orders.items())


@pytest.mark.parametrize("late", [0, 15])
def test_normal_fill(delay, late):
    r = session()
    q = Quotes()
    bars = [q.bar(i, close=104 if i == 29 else 100) for i in range(31)]
    q.candlesticks = lambda *args: bars if r.now >= at(10, 0, late) else bars[:29]
    for job in (r.primary, r.exit):
        job.binding = replace(job.binding, feed=Feed(q))
    results = replay(r, delay, START, at(10, 1, 20))
    assert len(r.sends) == 1 and r.position == r.head.final == 10 and not r.head.locked
    assert results["1"] - r.orders["1"].submitted_at <= timedelta(seconds=10)


@pytest.mark.parametrize("fault", ["crash", "429", "lost"])
def test_retry_cancel(delay, fault):
    r = Rig()
    r.at(9, 59)
    attempts = []

    def partial(phase, action):
        if (phase, action) == ("after", "submit_order") and len(r.orders) == 1:
            r.fill(4)
        if (phase, action) == ("before", "cancel_order"):
            attempts.append((r.head.sequence, getattr(r.head, "cancel_at", r.head.since)))
            if len(attempts) == 1:
                raise {"crash": Crash(), "429": RuntimeError("429"), "lost": TimeoutError()}[fault]
        if (phase, action) == ("after", "cancel_order"):
            r.working[0].status = sdk.OrderStatus.Canceled

    replay(r, delay, r.now, at(10, 2), partial)
    assert len(attempts) == 2 and attempts[0][0] < attempts[1][0]
    assert attempts[1][1] - attempts[0][1] >= timedelta(seconds=10)
    assert not r.working and not r.head.attempt
    if r.position:
        r.at(15, 57)
        replay(r, delay, r.now, at(16, 0))
    assert not r.position and len(r.sends) == 2


@pytest.mark.parametrize("delivered", [False, True])
def test_close_timeout(delay, delivered):
    r = held()
    r.at(15, 57)
    calls = []

    def lose(phase, action):
        if (phase, action) == ("before", "submit_order"):
            calls.append(r.now)
            if len(calls) == 1 and not delivered:
                raise TimeoutError()
        if (phase, action) == ("after", "submit_order") and delivered:
            r.fill()
            raise TimeoutError()

    replay(r, delay, r.now, at(16, 0), lose)
    assert not r.position and len(r.orders) == 2 and len(calls) == 2 - delivered
    if not delivered:
        first = list(r.data["attempts"].values())[1]
        assert datetime.fromisoformat(first["close_absent_at"]) + timedelta(seconds=10) <= calls[1] < at(16, 0)


@pytest.mark.parametrize("method", ["today_orders", "today_executions"])
@pytest.mark.parametrize("fails", [False, True])
def test_today_read_reduce_only(delay, method, fails):
    r = held()
    r.at(15, 57)

    def slow(phase, action):
        if phase == "before" and action == method and r.now >= at(15, 57, 55):
            r.sleep(6)
            if fails:
                raise TimeoutError()

    replay(r, delay, r.now, at(15, 59, 55), slow)
    assert not r.position and len(r.sends) == 2
    r = Rig()
    r.at(10, 0, 10)
    r.sleep = lambda n: advance(r, n)
    setattr(r, method, lambda: r.sleep(6) or [])
    assert r.primary.tick()["review"] and not r.sends


@pytest.mark.parametrize("backup", [False, True])
def test_single_bad_poll(delay, backup):
    r = held()
    r.at(10, 1)
    job = r.exit if backup else r.primary
    failed = []

    def feed(source, start):
        if start >= at(10, 2, 5) and not failed:
            failed.append(start)
            raise TimeoutError()
        return r.feed(source, start)

    job.binding = replace(job.binding, feed=feed)
    replay(r, delay, r.now, at(10, 2, 30))
    assert failed and r.position == 10 and not r.working and not r.head.closing


@pytest.mark.parametrize("backup", [False, True])
def test_restart(delay, backup):
    r = held()
    r.at(11, 59)
    job = r.exit if backup else r.primary

    def restart(phase, action):
        if ((phase, action) == ("after", "write_text") and r.now >= at(11, 59, 55)
                and current_thread().index == backup and getattr(r, job.role) is job):
            raise Crash()

    replay(r, delay, r.now, at(12, 0, 45), restart)
    restarted = getattr(r, job.role)
    assert restarted is not job and restarted.ready == job.ready
    assert restarted.status["state"] == "held" and not r.head.locked
    r.settings = replace(r.settings, revision="other")
    assert not r.job(backup).ready


@pytest.mark.parametrize("expires", [True, False])
def test_last_permit_check_and_send_time(delay, expires):
    r = Rig()
    r.at(9, 59)
    send, exists = r.primary._send, r.exists
    starts = []

    def slow(*args):
        def last_read(key):
            r.exists = exists
            r.sleep(delay)
            return exists(key)
        r.exists = last_read
        r.primary._send = send
        if expires:
            permit = dict(r.primary.read("permit"), expires=stamp(r.now + timedelta(seconds=delay / 2)))
            r.objects[r.primary.log.root + "/permit.json"] = json.dumps(permit)
        return send(*args)

    def record(phase, action):
        if (phase, action) == ("before", "submit_order"):
            starts.append(stamp(r.now))

    r.primary._send = slow
    replay(r, delay, r.now, at(10, 1, 10), record)
    attempt = next(iter(r.data["attempts"].values()))
    if expires:
        assert not r.sends and "retired" in attempt
    else:
        assert starts == [attempt["submit"]["sent"]]


def test_last_check(delay):
    r = Rig()
    r.at(15, 29)
    replay(r, delay, r.now, at(15, 31, 10))
    assert at(15, 30, 10) <= r.orders["1"].submitted_at <= at(15, 31)
    assert r.head.final == 10


@pytest.mark.parametrize("backup_first", [True, False])
def test_shadow_roles_and_corrected_bars(delay, backup_first):
    r = session(True)
    r.ready()
    q = Quotes()
    q.candlesticks = lambda *args: [q.bar(i, close=104 if i == 29 and r.now < at(10, 0, 10) else 100)
                                   for i in range(31)]
    roles = (r.exit, r.primary) if backup_first else (r.primary, r.exit)
    for job in roles:
        job.binding = replace(job.binding, feed=Feed(q))
    for second in (0, 2, 5, *range(10, 60, 5)):
        r.at(10, 0, second)
        for job in roles:
            status = job.tick()
            assert status["reason"] != "buy"
            advance(r, delay)
    assert r.data["samples"]["primary"]["1000+10"]["target"] is None
    for job in roles:
        job.binding = r.binding
    for second in range(10, 60, 5):
        r.at(10, 30, second)
        for job in roles:
            job.tick()
    sample = r.data["samples"]["primary"]["1030+10"]
    assert sample["target"] == "TQQQ" and sample["action"] == "buy"
    assert r.data["samples"]["exit"]["1030+10"]["action"] == "wait"


def test_missing_session_and_sticky_supervision():
    r = session(True)
    r.ready()
    r.now = at(16, 8)
    for job in (r.primary, r.exit):
        job.tick()
    advance(r, 5)
    status = r.job(False).tick()
    with pytest.raises((KeyError, ValueError)):
        completed(status, "primary", "v1", r.now)
    assert status["lost_supervision"]


@pytest.mark.parametrize("backup", [False, True])
def test_poll_start_and_immediate_risk_exit(delay, backup):
    r = held()
    job = r.exit if backup else r.primary
    original = job.binding.feed

    def reversing(source, start):
        advance(r, delay)
        market = original(source, start)
        market.bars[59] = dict(market.bars[59], c=95, l=95)
        return market

    job.binding = replace(job.binding, feed=reversing)
    r.at(10, 30, 10)
    advance(r, -delay / 2)
    assert job.tick()["state"] == "held" and not r.working
    assert job.tick()["closing"] and r.working
    r = held()
    r.at(10, 30, 2)
    r.permit(False)
    assert (r.exit if backup else r.primary).tick()["closing"] and r.working


def test_cached_bars_cannot_open():
    r = Rig()
    r.at(10, 0, 10)
    r.lag = 61
    assert r.primary.tick()["flat"]
    r.stale, r.lag = True, 0
    r.at(10, 0, 15)
    assert r.primary.tick()["flat"] and not r.sends


def test_first_confirmation_after_window_is_too_late():
    r = held()
    r.stale = True
    for second in range(0, 60, 5):
        r.at(10, 30, second)
        for job in (r.primary, r.exit):
            assert job.tick()["state"] == "held"
    r.at(10, 31, 1)
    r.stale = False
    assert r.exit.tick()["closing"] and r.working


def test_no_accelerated_proof_with_reserved_shares():
    r = held()
    r.at(15, 58)

    def lose(phase, action):
        if (phase, action) == ("before", "submit_order"):
            raise TimeoutError()

    r.hook = lose
    r.primary.tick()
    r.hook = None
    original = r.stock_positions

    def frozen():
        positions = original()
        positions.channels[0].positions[0].available_quantity = 9
        return positions

    r.stock_positions = frozen
    for second in (10, 20):
        r.at(15, 58, second)
        r.exit.tick()
    r.stock_positions = original
    r.at(15, 58, 30)
    r.primary.tick()
    assert not r.working
    r.at(15, 58, 40)
    r.exit.tick()
    assert r.working and r.working[0].quantity == r.position
