"""No SDK connection, cloud service, or real credential is used."""

import base64
import json
import sys
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from types import SimpleNamespace as Row

import pytest
from longport import openapi as sdk

from longbridge_platform.application.intraday_calls import Calls
from longbridge_platform.application.intraday_feed import Feed
from longbridge_platform.entrypoints import intraday
from scripts import start_intraday as launch
from test_intraday_paper import START, Rig

OPEN = START.replace(minute=30)


class Quotes:
    shift = 0
    split = False
    missing = None

    def trading_days(self, market, start, end):
        if start == end:
            return Row(trading_days=[start], half_trading_days=[])
        return Row(trading_days=[end - timedelta(days=i) for i in range(1, 15)], half_trading_days=[end])

    def history_candlesticks_by_date(self, symbol, period, adj, start, end, session):
        if period == sdk.Period.Day:
            price = 50 if self.split and adj == sdk.AdjustType.ForwardAdjust else 100
            return [Row(close=price) for _ in range((end - start).days + 1)]
        half = start == OPEN.date() - timedelta(days=1)
        return [self.bar(i, start, 101 if half else 100) for i in range(210 if half else 390)]

    def bar(self, i, day=OPEN.date(), close=100):
        at = datetime.combine(day, OPEN.time(), OPEN.tzinfo) + timedelta(minutes=i + self.shift)
        return Row(timestamp=at, trade_session=sdk.TradeSession.Intraday, open=100, high=close, low=100,
                   close=close, volume=int(i != self.missing))

    def candlesticks(self, *args):
        return [self.bar(i, close=104 if i == 29 else 100) for i in range(31)]

    def set_on_candlestick(self, callback):
        self.push = callback

    def subscribe_candlesticks(self, *args):
        return [self.bar(0)]


@pytest.mark.parametrize("shift", [0, 1])
def test_completed_poll_prefix_and_half_day_close(shift):
    q = Quotes()
    q.shift = shift
    feed = Feed(q)
    check = OPEN + timedelta(minutes=30)
    m = feed("poll", check)
    assert m.through == check and len(m.history) == 14 and m.previous == 101
    assert set(m.bars) == set(range(30))
    q.missing = 7
    assert feed("poll", check).through == OPEN + timedelta(minutes=7)


def test_stream_requires_confirmation_and_basis():
    q = Quotes()
    q.split = True
    with pytest.raises(ValueError, match="warmup"):
        Feed(q)("poll", OPEN)
    q.split = False
    feed = Feed(q)
    feed("stream", OPEN)
    for i in range(3):
        q.push("QQQ.US", Row(candlestick=q.bar(i), is_confirmed=i != 1))
    now = OPEN + timedelta(minutes=3)
    assert feed("stream", now).through == OPEN + timedelta(minutes=1)
    q.push("QQQ.US", Row(candlestick=q.bar(1), is_confirmed=True))
    assert feed("stream", now).through == now


def test_quote_budget_is_split():
    times = []
    class Clock:
        now = 0

        def pause(self, seconds):
            self.now += seconds

    clock = Clock()
    q = Calls(Row(read=lambda: times.append(clock.now)), quotes=True, clock=lambda: clock.now, pause=clock.pause)
    for _ in range(30):
        q.read()
    assert all(times[i] - times[i - 5] >= 1 for i in range(5, 30))


@pytest.fixture
def protected(monkeypatch):
    r, q = Rig(), Quotes()
    r.now = START
    r.settings = replace(r.settings, credential=launch.TARGET_SECRETS["paper"], shadow=True)
    r.start()
    r.permit()
    r.expiry = START + timedelta(days=1)
    q.quote, q.depth = r.quote, r.depth

    def secret(self, ref, *, project_id):
        payload = json.dumps({"exp": r.expiry.timestamp()}).encode()
        value = "example." + base64.urlsafe_b64encode(payload).decode() + ".synthetic"
        return Row(version_name=f"projects/{project_id}/secrets/{ref}/versions/1", value=value)

    for name, value in dict(GCP_PROJECT_ID="synthetic", LONGBRIDGE_PHYSICAL_ACCOUNT_ID="test",
                            INTRADAY_SCOPE="PAPER", INTRADAY_SETTINGS=json.dumps(asdict(r.settings))).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(launch, "now_et", lambda: r.now)
    monkeypatch.setattr(launch.GcpSecretStore, "get_secret_with_metadata", secret)
    monkeypatch.setattr(launch, "GcpObjectStore", lambda project: r)
    monkeypatch.setattr(sdk, "Config", lambda *args, **kwargs: None)
    monkeypatch.setattr(sdk, "TradeContext", lambda config: r)
    monkeypatch.setattr(sdk, "QuoteContext", lambda config: q)
    monkeypatch.setattr(intraday, "now_et", lambda: r.now)
    return r


def run(monkeypatch, role):
    monkeypatch.setattr(sys, "argv", ["start_intraday", role])
    launch.main()


def test_launcher_shadow_both_roles_and_seed_once(protected, monkeypatch):
    r = protected
    run(monkeypatch, "provision")
    with pytest.raises(SystemExit):
        run(monkeypatch, "provision")
    jobs = []

    def capture(job):
        jobs.append(job)
        job.binding.quotes.times.clear()
        job.binding.quotes.clock = iter(range(1000)).__next__
        job.trade.clock = iter(range(0, 10000, 31)).__next__
        job.tick()

    monkeypatch.setattr(intraday.Job, "run", capture)
    run(monkeypatch, "primary")
    run(monkeypatch, "exit_only")
    assert [job.role for job in jobs] == ["primary", "exit"]
    r.at(10, 0, 5)
    assert jobs[0].tick()["reason"] == "buy"
    r.at(16, 5)
    assert jobs[1].tick()["flat"]
    assert not r.sends and not r.cancels


@pytest.mark.parametrize("error", ["scope", "reference", "expiry", "account", "role", "held", "working", "sdk"])
def test_start_refusals(protected, monkeypatch, error, capsys):
    r = protected
    if error == "scope":
        monkeypatch.setenv("INTRADAY_SCOPE", "LIVE")
    if error == "reference":
        monkeypatch.setenv("INTRADAY_SETTINGS", json.dumps(asdict(replace(r.settings, credential="unbound"))))
    if error == "expiry":
        r.expiry = START.replace(hour=15)
    if error == "account":
        monkeypatch.setenv("LONGBRIDGE_PHYSICAL_ACCOUNT_ID", "other")
    if error == "held":
        r.position = 1
    if error == "working":
        r.order(sdk.OrderSide.Buy, 1)
    if error == "sdk":
        def fail(*args, **kwargs):
            raise ValueError("sensitive")
        monkeypatch.setattr(sdk, "Config", fail)
    with pytest.raises(SystemExit, match="^Intraday PAPER start failed$"):
        run(monkeypatch, "live" if error == "role" else "provision")
    assert not r.list(r.primary.log.prefix)
    assert capsys.readouterr() == ("", "")
