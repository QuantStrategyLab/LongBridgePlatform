"""QQQ regular minutes shared with the PAPER quote probe."""

from collections import deque
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from longport.openapi import AdjustType, Market, Period, TradeSession, TradeSessions

NY = ZoneInfo("America/New_York")
QQQ, MIN, RAW, RTH = "QQQ.US", Period.Min_1, AdjustType.NoAdjust, TradeSessions.Intraday


def minute(bar, opening):
    # astimezone uses the host zone for naive values. Verify both session edges below.
    at = bar.timestamp.astimezone(NY)
    if at.date() == opening.date() and bar.trade_session == TradeSession.Intraday and not at.second:
        return int((at - opening).total_seconds() // 60)
    return -1


def row(bar):
    return dict(o=float(bar.open), h=float(bar.high), l=float(bar.low), c=float(bar.close), v=bar.volume)


def infer_bar_shift(history, days, opening, out):
    out.update(bar_label="unknown", sdk_naive=None, host_offset_s=opening.astimezone().utcoffset().total_seconds())
    cache = {}
    for day in days:
        start = datetime.combine(day, opening.time(), NY)
        raw = cache[day] = {minute(b, start): b for b in history(day)}
        if raw:
            out["sdk_naive"] = next(iter(raw.values())).timestamp.tzinfo is None
        raw.pop(-1, None)
        if len(raw) == 390 and min(raw) in (0, 1) and max(raw) - min(raw) == 389:
            shift = min(raw)
            out["bar_label"] = ("start", "end")[shift]
            return shift, cache
    out["missing"].append("timestamp_basis")
    return None, cache


def check_split_basis(history, day, days, out):
    # Raw prices are on a split-only basis unless a split falls into the lookback. A dividend moves
    # the forward-adjusted close by far less than 5%, a split by far more.
    actual, adjusted = (history(day, adj, Period.Day, days[0]) for adj in (RAW, AdjustType.ForwardAdjust))
    same = [abs(float(a.close) / float(b.close) - 1) < 0.05 for a, b in zip(actual, adjusted, strict=False)]
    if len(actual) != days.index(day) + 1 or len(adjusted) != len(actual) or not all(same):
        out["missing"].append("split_only_basis")


def historical_sessions(history, days, opening, shift, cache):
    for day in days:
        start = datetime.combine(day, opening.time(), NY)
        raw = cache[day] if day in cache else {minute(b, start): b for b in history(day)}
        yield day, {i - shift: row(b) for i, b in raw.items() if shift <= i < 390 + shift}


def eligible_session(day, half, bars):
    return day not in half and len(bars) >= 360 and 389 in bars and min(bars) <= 4


def warmup(engine, history, prior, opening, out):
    half = set(prior.half_trading_days) if prior else set()
    days = sorted(set(prior.trading_days) | half, reverse=True) if prior else []
    shift, cache = infer_bar_shift(history, days, opening, out)
    if shift is None:
        return None, None, ()
    sessions, previous = [], None
    for day, bars in historical_sessions(history, days, opening, shift, cache):
        if not bars and day not in half:
            out["missing"].append("historical_minutes")
            break
        if day == days[0]:
            previous = bars.get(209 if day in half else 389, {}).get("c")
        if not eligible_session(day, half, bars):
            continue
        if any((b["v"] or 0) <= 0 for b in bars.values()):
            out["missing"].append("historical_volume")
            break
        sessions.append(engine.session(bars))
        if len(sessions) == 14:
            check_split_basis(history, day, days, out)
            break
    if not previous:
        out["missing"].append("previous_close")
    if len(sessions) != 14:
        out["missing"].append("14_eligible_sessions")
    out["warmup_sessions"] = len(sessions)
    return shift, previous, tuple(reversed(sessions))


class Feed:
    def __init__(self, quotes):
        self.q, self.opening = quotes, None
        self.queue, self.bars = deque(), {}

    def _history(self, day, adjustment=RAW, period=MIN, last=None):
        return self.q.history_candlesticks_by_date(QQQ, period, adjustment, day, last or day, RTH)

    def _start(self, engine, source, now):
        opening = now.replace(hour=9, minute=30, second=0, microsecond=0)
        day, out = now.date(), {"missing": []}
        prior = self.q.trading_days(Market.US, day - timedelta(days=28), day - timedelta(days=1))
        self.shift, self.previous, self.sessions = warmup(engine, self._history, prior, opening, out)
        if out["missing"]:
            raise ValueError("warmup")
        if source == "stream":
            self.q.set_on_candlestick(lambda s, e: self.queue.append(e.candlestick)
                                      if s == QQQ and e.is_confirmed else None)
            self.q.subscribe_candlesticks(QQQ, MIN, RTH)
            if now > opening:
                self.queue.extend(self._history(day))
        self.opening = opening

    def __call__(self, source, now):
        from us_equity_snapshot_pipelines.research import intraday_engine as engine

        if not self.opening:
            self._start(engine, source, now)
        stop = min(390, max(0, int((now - self.opening).total_seconds() // 60)))
        if source == "poll" and stop:
            self.queue.extend(self.q.candlesticks(QQQ, MIN, 390, RAW, RTH))
            self.bars.clear()
        while self.queue:
            bar = self.queue.popleft()
            i = minute(bar, self.opening) - self.shift
            if 0 <= i < stop and (bar.volume or 0) > 0:
                self.bars[i] = row(bar)
        end = next((i for i in range(stop) if i not in self.bars), stop)
        through = self.opening + timedelta(minutes=end)
        return engine.Market(now, time(16), self.bars.copy(), through, self.previous, self.sessions, {})
