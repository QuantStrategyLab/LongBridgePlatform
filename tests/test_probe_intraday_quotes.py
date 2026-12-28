"""Synthetic regular sessions. No SDK context, credentials or wall-clock sleeps."""

import json
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace as Item

import pytest

from scripts import probe_intraday_quotes as probe

OPEN = datetime(2026, 12, 29, 9, 30, tzinfo=probe.NY)
SECRET = "sensitive-synthetic-value"


class Engine:
    Market = staticmethod(lambda *args: args)
    Quote = staticmethod(lambda *args: args)

    @staticmethod
    def session(bars):
        assert min(bars) <= 4 and 389 in bars and len(bars) >= 360
        return bars[0]["o"]

    @staticmethod
    def signal(market, check):
        now, close, bars, through, previous, history, quotes = market
        stop = int((check - OPEN).total_seconds() // 60)
        assert through == check <= now and close.hour == 16 and set(bars) == set(range(stop))
        assert len(history) == 14 and previous == 123.45 and bars[0]["v"] == 10
        assert set(bars[0]) == set("ohlcv")
        return "TQQQ" if bars[stop - 1]["c"] > previous and stop != 388 else None


class Quotes:
    def __init__(self):
        self.at = OPEN - timedelta(minutes=10)
        self.days = [(OPEN - timedelta(days=i)).date() for i in range(1, 17)]
        self.bars = [self.bar(OPEN, i) for i in range(390)]
        self.bars[29].close = 125.67
        self.mode = ""
        self.sent = set()
        self.connections = 0
        self.shift = 0

    def bar(self, start, i):
        stamp = (start + timedelta(minutes=i)).astimezone().replace(tzinfo=None)
        return Item(timestamp=stamp, trade_session=probe.TradeSession.Intraday,
                    open=123.45, high=125.67, low=123.45, close=123.45, volume=10)

    def connect(self):
        self.connections += 1
        if self.mode == "disconnect" and self.connections > 1:
            raise ConnectionError(SECRET)
        return self

    def quote_level(self):
        return SECRET

    def quote_package_details(self):
        return [Item(key="US_LV1", name=SECRET)]

    def trading_days(self, market, first, last):
        if first == last:
            return Item(trading_days=[] if self.mode == "holiday" else [first],
                        half_trading_days=[first] if self.mode == "short" else [])
        return Item(trading_days=self.days, half_trading_days=[self.days[0]])

    def history_candlesticks_by_date(self, symbol, period, adj, first, last, session):
        if period == probe.Period.Day:
            rows = [self.bar(datetime.combine(d, OPEN.timetz()), 0) for d in self.days if first <= d <= last]
            if self.mode in ("split", "dividend") and adj == probe.AdjustType.ForwardAdjust:
                rows[0].close *= 0.5 if self.mode == "split" else 0.998
            return rows
        assert session == probe.RTH and symbol == probe.QQQ and first == last
        if first == OPEN.date():
            return self.bars[:max(0, int((self.at - OPEN).total_seconds() // 60))]
        count = 210 if first == self.days[0] else 390
        bars = [self.bar(datetime.combine(first, OPEN.timetz()), i+self.shift) for i in range(count)]
        if self.mode == "previous" and count == 210:
            bars.pop()
        if self.mode == "basis" and count == 390:
            bars.pop()
        return bars

    def set_on_candlestick(self, fn):
        self.callback = fn

    def set_on_depth(self, fn):
        self.push_depth = fn

    def subscribe_candlesticks(self, *args):
        self.callback(probe.QQQ, Item(is_confirmed=False, candlestick=self.bars[29]))
        return self.bars

    def subscribe(self, funds, types):
        for fund in funds:
            self.push_depth(fund, self.depth(fund))

    def candlesticks(self, symbol, period, count, adj, rth):
        assert (symbol, period, count, adj, rth) == (probe.QQQ, probe.MIN, 390, probe.RAW, probe.RTH)
        elapsed = (self.at - OPEN).total_seconds()
        if self.mode == "throttle" and elapsed == 61:
            exc = RuntimeError(SECRET)
            exc.code = 429
            raise exc
        # Repeated polls, plus one forming bar that must be ignored.
        n = int(elapsed // 60)
        result = []
        for i in range(max(0, n-4), min(n+1, 390)):
            if i == 29 and (self.mode == "missing" or (self.mode == "late" and elapsed < 1861)
                            or (self.mode == "slow" and elapsed < 1810)):
                continue
            bar = self.bars[i]
            if i == 29 and self.mode in ("revised", "volume"):
                bar = Item(**vars(bar))
                if self.mode == "revised":
                    bar.close, bar.volume = 123.45, 8
                else:
                    bar.volume = 0
            if i < n and i not in self.sent:
                self.sent.add(i)
                self.callback(symbol, Item(is_confirmed=True, candlestick=bar))
            result.append(bar)
        return result

    def quote(self, funds):
        age = 61 if self.mode == "stale" else 1
        return [Item(symbol=s, timestamp=self.at-timedelta(seconds=age), trade_status=probe.TradeStatus.Normal,
                     volume=3900) for s in funds]

    def depth(self, fund):
        return Item(bids=[Item(price=Decimal("71.91"), volume=1)],
                    asks=[Item(price=Decimal("71.92"), volume=2)])


@pytest.fixture
def run(monkeypatch):
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    def simulate(mode="", start=-10, end=405, engine=Engine):
        q = Quotes()
        q.at, q.mode = OPEN + timedelta(minutes=start), mode
        if mode == "end":
            q.shift = 1
            for b in q.bars:
                b.timestamp += timedelta(minutes=1)
        monkeypatch.setattr(probe, "now", lambda: q.at)
        monkeypatch.setattr(probe, "time", Item(time=lambda: q.at.timestamp(), monotonic=lambda: q.at.timestamp(),
                                                sleep=lambda s: setattr(q, "at", q.at+timedelta(seconds=s))))
        out = {}
        probe.probe(engine, q.connect, q.at, OPEN + timedelta(minutes=end), out)
        return {**out, **probe.verdicts(out)}
    return simulate


def test_two_windows_replay_all_targets_and_reconnect(run, monkeypatch, tmp_path):
    def observe(label, **kwargs):
        output = tmp_path / label
        monkeypatch.setenv("GITHUB_OUTPUT", str(output))
        result = run(**kwargs)
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
        return result, outputs

    am, observed = observe("am", end=200)
    pm, final = observe("pm", start=195)
    matches = {p: observed[p + "_counts"] == final["history_counts"] for p in ("poll", "stream")}
    assert all(matches.values()) and len(json.loads(final["history_counts"])) == 195
    assert am["reconnected"] and am["recovery_s"] == 36
    assert am["checks"]["30+5"]["poll"]["target"] == pm["replay"]["30"] == "TQQQ"
    assert pm["replay"]["388"] == "flat" and len(pm["replay"]) == 13
    assert am["usable_poll"]["value"] is None and not am["replay"]
    assert all(v["value"] for v in probe.verdicts(am, pm, volume_matches=matches).values())
    matches["stream"] = False
    assert not probe.verdicts(am, pm, volume_matches=matches)["usable_stream"]["value"]
    assert pm["volume_ratio"] == 1 and pm["us_lv1"] and pm["sdk_naive"]
    assert len(am["checks"]) + len(pm["checks"]) == 26


@pytest.mark.parametrize("mode", ["missing", "late", "volume"])
def test_gap_blocks_prefix_at_deadline(run, mode):
    data = run(mode)
    for path in ("poll", "stream"):
        assert data["checks"]["30+60"][path] == {
            "through": 29, "target": "unknown", "eligible": False, "skip": "minute_gap",
        }
        assert data["usable_" + path]["value"] is False
    if mode == "late":
        assert data["stream"]["lag_s"]["max"] == 61
    if mode == "volume":
        assert data["poll"]["no_volume"] > 0


def test_plus_five_miss_can_recover(run):
    data = run("slow")
    assert data["usable_stream"]["misses_5s"] == 1 and data["usable_stream"]["value"]


def test_revision_compared_after_close(run):
    data = run("revised")
    assert data["usable_stream"]["reason"] == "target_changed"
    assert data["poll"]["volume_changes"] == data["poll"]["changed"] == 1


@pytest.mark.parametrize("mode", ["throttle", "disconnect"])
def test_recoverable_errors_and_public_output(run, mode):
    data = run(mode)
    assert data["errors"] and data["throttles"] == int(mode == "throttle")
    assert all(s not in json.dumps(data) for s in (SECRET, "123.45", "71.91", "125.67"))
    if mode == "disconnect":
        assert not data["reconnected"]


@pytest.mark.parametrize("mode", ["holiday", "short", "basis"])
def test_no_guessed_inputs(run, mode):
    data = run(mode)
    assert data["missing"] and not data["checks"] and data["usable_poll"]["value"] is None


def test_stale_trade_cannot_be_rescued_by_depth_stream(run):
    data = run("stale")
    assert not data["books_fresh"]["value"]
    assert data["checks"]["30+5"]["stream"]["skip"] == "no_fresh_book"
    assert data["checks"]["30+5"]["books"][probe.FUNDS[0]]["stream_matches"]


def test_end_label_is_inferred_and_forming_candles_excluded(run):
    data = run("end")
    assert data["bar_label"] == "end" and data["usable_poll"]["value"]
    assert data["stream"]["minutes"] == 390 and data["stream"]["lag_s"]["max"] == 1


@pytest.mark.parametrize(("mode", "missing"), [("previous", "previous_close"), ("split", "split_only_basis")])
def test_only_verified_history_can_drive_signal(run, mode, missing):
    data = run(mode, end=32)
    assert data["usable_poll"]["reason"] == missing
    assert data["checks"]["30+60"]["poll"]["target"] == "unknown"


def test_dividend_in_the_lookback_does_not_block(run):
    data = run("dividend", end=32)
    assert not data["missing"] and data["checks"]["30+60"]["poll"]["target"] == "TQQQ"


def test_only_request_response_books_are_eligible(monkeypatch):
    q = Quotes()
    check = OPEN + timedelta(minutes=30)
    q.at = check + timedelta(seconds=5)
    depth = {fund: q.depth(fund) for fund in probe.FUNDS}
    monkeypatch.setattr(probe, "now", lambda: q.at)
    ticks = iter([0, 2.001, 3, 5])
    monkeypatch.setattr(probe, "time", Item(monotonic=lambda: next(ticks)))
    books, quotes = probe.books(q, lambda fn, arg: fn(arg), depth, check)
    assert not books["TQQQ.US"]["fresh"] and quotes == {"SQQQ": (q.at, 7191, 7192)}
