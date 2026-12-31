"""Reproduce slow reads, restart boundaries and the final sale on the shared clock."""

import json
from dataclasses import replace
from datetime import datetime, time, timedelta
from itertools import count
from random import Random
from threading import current_thread
from types import SimpleNamespace

import pytest
from longport import openapi as sdk
from quant_research.research.intraday_engine import Market

from longbridge_platform.application.intraday_calls import Calls, Deferred
from longbridge_platform.entrypoints import intraday
from scripts import deploy_intraday as deploy
from test_intraday_audit import at, full_day, replay, session
from test_intraday_budget import advance, peak
from test_intraday_deploy import ROOT, Blob, Cloud, NOW
from test_intraday_paper import BASE, HISTORY, Crash, Rig, held

NON_TRADE = {"depth", "quote", "write_text", "create_text", "trading_days"}


@pytest.mark.parametrize("mode,seconds", [
    ("uniform", 0), ("timeouts", 0), ("rounds", .05), ("rounds", .4),
])
def test_paper_day(monkeypatch, mode, seconds):
    r = session(cash=50000)
    rng = Random(188)
    second_error = Deferred if mode == "uniform" else TimeoutError
    failures = [
        (0, at(10, 12), "today_executions", TimeoutError),
        (1, at(11, 39), "today_orders", second_error),
        (0, at(13, 5), "today_orders", TimeoutError),
        (1, at(14, 25), "today_executions", second_error),
    ] if mode != "rounds" else []
    refreshed = set()

    def latency():
        if mode != "rounds":
            r.sleep(rng.uniform(.05, 3))

    bars = dict.fromkeys(range(390), BASE)
    if mode == "rounds":
        for k in (29, 89, 149):
            bars[k] = dict(BASE, c=104, h=104)

    def feed(source, start):
        latency()
        return Market(start, time(16), bars, start, 100, HISTORY, {})

    def observe(phase, action):
        i = current_thread().index
        if phase == "before":
            for failure in failures:
                job, when, method, error = failure
                if i == job and action == method and r.now >= when:
                    failures.remove(failure)
                    latency()
                    raise error()
            latency()
        if (phase, action) == ("after", "write_text") and len(r.orders) == 6:
            job = (r.primary, r.exit)[i]
            if job.history and at(12, 40) < job.history < at(15, 50) and not job.trade.pages:
                refreshed.add(job.role)

    for job in (r.primary, r.exit):
        job.binding = replace(job.binding, feed=feed)
    monkeypatch.setattr(intraday, "monotonic", lambda: r.now.timestamp())
    full_day(r, seconds, mode, observe)
    assert not failures
    if mode != "rounds":
        assert not r.sends
    else:
        assert refreshed == {"primary", "exit"}
        assert [o.submitted_at.strftime("%H%M") for o in r.orders.values()] == [
            "1000", "1030", "1100", "1130", "1200", "1230"]


def reverse(r):
    def feed(source, start):
        market = r.feed(source, start)
        for k in range(59, 390, 30):
            market.bars[k] = dict(BASE, c=96, l=96)
        return market

    for job in (r.primary, r.exit):
        job.binding = replace(job.binding, feed=feed)


@pytest.mark.parametrize("delay", [.05, .4])
def test_crash_after_reversal_before_status(delay):
    r = held()
    r.at(10, 29)
    r.cash += 10000
    r.settled += 10000
    j, data = r.primary.log.head()
    data["opening"] += 10000
    r.primary.log.append(replace(j, baseline=j.baseline + 10000), data)
    reverse(r)
    for job in (r.primary, r.exit):
        job.cached, job.complete = None, r.now
    crashed, calls, beats = [], [], []

    def crash(phase, action):
        if current_thread().index:
            return
        if crashed:
            if phase == "before" and action not in NON_TRADE:
                calls.append(r.now)
            if (phase, action) == ("after", "write_text"):
                beats.append(r.now)
        elif (phase, action) == ("after", "create_text") and len(r.orders) == 3 and not r.head.attempt:
            crashed.append(r.now)
            raise Crash()

    replay(r, delay, r.now, at(10, 32), crash)
    assert crashed and calls and beats[0] - crashed[0] < timedelta(seconds=10)
    assert calls[0] - crashed[0] >= timedelta(seconds=30)
    assert r.position == 10 and not r.head.locked and len(r.orders) == 3
    assert "call_starts" not in r.primary.status


def timed(r, job):
    options = dict(clock=lambda: r.now.timestamp(), pause=lambda n: advance(r, n))
    job.trade = Calls(r, **options)
    job.binding = replace(job.binding, quotes=Calls(r, quotes=True, **options))
    job.cached, job.next_read = None, 0
    return job


@pytest.mark.parametrize("delay", [.05, .4])
def test_restart_exit_during_reservation(delay):
    r = Rig()
    r.at(9, 59, 50)
    start = r.now
    for job in (r.primary, r.exit):
        timed(r, job)
        job.complete = job.history = start
    calls, restarts = [], []

    def restart(phase, action):
        if phase == "before":
            if action not in NON_TRADE:
                calls.append(r.now.timestamp())
            advance(r, delay)
        if (phase, action) == ("after", "submit_order"):
            r.fill()
        if (phase, action) == ("after", "create_text") and not restarts and r.head.attempt == "submit":
            restarts.append(r.now)
            r.exit = timed(r, r.job(True))
            r.exit.tick()

    r.hook = restart
    for t in range(0, 85, 5):
        r.now = max(r.now, start + timedelta(seconds=t))
        r.primary.tick()
        if not restarts or r.now - restarts[0] >= timedelta(seconds=4):
            r.exit.tick()
    assert restarts and peak(calls) <= 30
    assert len(r.sends) == 1 and r.position == 10 and not r.head.locked
    assert not r.primary.status["lost_supervision"]


@pytest.mark.parametrize("delay", [.05, .4])
def test_forced_sale_after_three_orders(delay):
    r = session(cash=30000)
    for job in (r.primary, r.exit):
        job.trade = Calls(r, clock=count(0, 31).__next__)
    r.ready()
    reverse(r)
    for when in [(10, 0, 10), (10, 30, 10), (10, 30, 20)]:
        r.at(*when)
        r.primary.tick()
        r.fill()
        r.exit.tick()
    assert r.position == 10 and len(r.orders) == 3
    r.at(15, 57, 55)
    for job in (r.primary, r.exit):
        job.cached, job.complete = None, r.now
        job.history = r.now - timedelta(seconds=601)
    history = []

    def observe(phase, action):
        if (phase, action) == ("before", "history_orders"):
            history.append(r.now)

    results = replay(r, delay, r.now, at(15, 59, 40), observe)
    sent = r.orders["4"].submitted_at
    assert at(15, 58) <= sent < at(15, 58, 10)
    assert results["4"] - sent <= timedelta(seconds=10)
    assert not history and not r.position


@pytest.mark.parametrize("delay", [.05, .4])
def test_sale_still_in_transit(delay):
    r = held()
    r.at(15, 57)
    submit = r.submit_order
    requests = []

    def slow(symbol, kind, side, qty, *args, **kwargs):
        requests.append((r.now, kwargs["remark"]))
        if len(requests) == 1:
            r.sleep(55)
        if r.position < qty or r.working:
            raise RuntimeError("insufficient free shares")
        return submit(symbol, kind, side, qty, *args, **kwargs)

    r.submit_order = slow
    replay(r, delay, r.now, at(15, 59, 58))
    assert len(requests) == 1 and not r.position
    assert "close_absent_at" not in r.data["attempts"][requests[0][1]]


@pytest.mark.parametrize("confirmed", [True, False])
def test_restart_at_window_end(confirmed):
    r = held()
    r.at(10, 29, 30)
    start = r.now
    failed = []

    def feed(source, now):
        advance(r, .05)
        if (confirmed and now >= at(10, 31) and not failed) or (not confirmed and at(10, 30) <= now < at(10, 31)):
            failed.append(now)
            raise TimeoutError
        return r.feed(source, now)

    def setup(job):
        job.binding = replace(job.binding, feed=feed)
        return timed(r, job)

    r.hook = lambda phase, action: advance(r, .05) if phase == "before" else None
    for job in (r.primary, r.exit):
        setup(job)
        job.complete = job.history = start
    for t in range(0, 156, 5):
        r.now = max(r.now, start + timedelta(seconds=t))
        if t == 90:
            r.primary = setup(r.job(False))
            if confirmed:
                r.exit.binding = replace(r.exit.binding, feed=r.feed)
            else:
                r.exit = setup(r.job(True))
        r.primary.tick()
        r.exit.tick()
        if r.working:
            break
    assert failed and bool(r.working) == (not confirmed)
    key = "confirmed" if confirmed else "missing"
    assert datetime.fromisoformat(r.primary.read("primary")[key]) == at(10, 30)
    assert not r.head.locked
    if confirmed:
        assert r.position == 10 and not r.head.closing
    else:
        assert r.working[0].side == sdk.OrderSide.Sell


@pytest.mark.parametrize("role", deploy.ROLES)
def test_watch_copy_before_supervision_loss(role):
    cloud = Cloud()
    cloud.proof()
    rows = {key: cloud.objects[f"{ROOT}/shadow/sim/{key}.json"][1] for key in deploy.ROLES}
    revision = rows[role]["revision"]
    cloud.objects[f"{ROOT}/watch/sim/{revision}.json"] = 1, json.loads(json.dumps(rows))
    rows[role]["lost_supervision"] = True

    def blob(uri):
        return Blob(cloud, uri)

    with pytest.raises(ValueError, match="supervision"):
        deploy.shadow_proof(blob, ROOT, "sim", revision, NOW)
    rows[role]["at"] = (NOW + timedelta(days=1)).isoformat()
    deploy.shadow_proof(blob, ROOT, "sim", revision, NOW + timedelta(days=1))


@pytest.mark.parametrize("backup", [False, True])
def test_stopped_peer_forces_sale(backup):
    r = held()
    r.at(11, 0, 10)
    job = timed(r, r.exit if backup else r.primary)
    for offset in range(0, 65, 5):
        r.now = at(11, 0, 10) + timedelta(seconds=offset)
        job.tick()
        if offset < 60:
            assert not r.head.locked and not r.working
    assert r.head.locked and len(r.working) == 1
    r.fill()
    advance(r, 5)
    assert job.tick()["lost_supervision"] and not r.position


@pytest.mark.parametrize("age", [120, 121])
def test_completed_account_age(age):
    cloud = Cloud()
    cloud.proof()
    row = cloud.objects[f"{ROOT}/shadow/sim/primary.json"][1]
    row["broker_at"] = (datetime.fromisoformat(row["at"]) - timedelta(seconds=age)).isoformat()
    if age == 120:
        assert deploy.completed(row, "primary", row["revision"], NOW) == NOW.date()
    else:
        with pytest.raises(ValueError, match="broker"):
            deploy.completed(row, "primary", row["revision"], NOW)


@pytest.mark.parametrize("account", ["own", "peer"])
def test_purchase_rechecks_account_age_before_sending(account):
    r = Rig()
    r.at(10, 0, 10)
    send = r.primary._send

    def expire(*args):
        old = r.now - timedelta(seconds=46)
        if account == "own":
            r.primary.complete = old
        else:
            row = dict(r.primary.read("exit"), broker_at=old.isoformat())
            r.objects[r.primary.log.root + "/exit.json"] = json.dumps(row)
        return send(*args)

    r.primary._send = expire
    r.primary.tick()
    assert "retired" in next(iter(r.data["attempts"].values()))
    assert not r.sends and not r.head.locked


def test_no_order_number_allows_fast_proof():
    r = held()
    r.at(15, 58)
    submit = r.submit_order

    def no_id(*args, **kwargs):
        r.submit_order = submit
        return SimpleNamespace(order_id="")

    r.submit_order = no_id
    r.primary.tick()
    for offset in (10, 20):
        r.at(15, 58, offset)
        r.exit.tick()
    assert len(r.working) == 1 and r.working[0].quantity == r.position


def test_crashed_sale_requires_long_proof():
    r = held()
    r.at(15, 55)
    r.permit(False)

    def crash(phase, action):
        if (phase, action) == ("before", "submit_order"):
            raise Crash()

    r.hook = crash
    with pytest.raises(Crash):
        r.primary.tick()
    r.hook = None
    for offset in (10, 20, 60, 65, 124):
        r.now = at(15, 55) + timedelta(seconds=offset)
        r.at(r.now.hour, r.now.minute, r.now.second)
        r.exit.tick()
        assert not r.working
    r.at(15, 57, 5)
    r.exit.tick()
    assert r.working and r.working[0].quantity == r.position


def test_backlog_keeps_pages_across_three_windows():
    r = Rig()
    r.at(10, 3)
    job = timed(r, r.primary)
    start, pages = r.now, []

    def flow(start_at, end_at, page, size):
        assert end_at == start
        pages.append(page)
        return [SimpleNamespace(currency="EUR")] * size if page < 18 else []

    r.cash_flow = flow
    r.trace.clear()
    for offset in range(0, 100, 5):
        r.now = start + timedelta(seconds=offset)
        r.at(r.now.hour, r.now.minute, r.now.second)
        job.tick()
        if job.history >= start:
            break
    assert pages == list(range(1, 19)) and not job.trade.pages
    assert start < job.history == job.complete <= r.now
    assert r.trace.count(("before", "history_orders")) == 1
    assert r.trace.count(("before", "today_orders")) >= 3


def test_own_account_ages_during_decision():
    r = Rig()
    r.at(10, 0, 10)

    def slow(source, now):
        advance(r, 46)
        r.at(10, 0, 56)
        return r.feed(source, now)

    r.primary.binding = replace(r.binding, feed=slow)
    r.primary.tick()
    assert not r.data["attempts"] and not r.head.locked


def test_restarted_confirmation_cannot_buy():
    r = Rig()
    r.at(10, 0, 10)
    r.lag = 61
    r.primary.tick()
    job = r.job(False)
    r.at(10, 0, 40)
    r.stale, r.lag = True, 0
    assert job.tick()["flat"] and not r.sends
    assert job.confirmed == at(10, 0) and not job.market
    r.settings = replace(r.settings, revision="other")
    assert not r.job(False).confirmed


def test_the_two_jobs_never_start_in_the_same_instant():
    r = Rig()
    starts = {}
    for job in (r.primary, r.exit):
        r.at(15, 59, 40)
        seen = starts[job.role] = []
        job.tick = lambda seen=seen: seen.append(r.now.timestamp() % 5)
        job.clock = lambda: r.now
        job.run(pause=lambda n: advance(r, n))
    # The first start depends on the scheduler, every later one on the clock.
    assert set(starts["primary"][1:]) == {0} and set(starts["exit"][1:]) == {2.5}
