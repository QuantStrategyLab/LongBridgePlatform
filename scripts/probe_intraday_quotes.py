"""Observe one New York session using only PAPER quotes. Keep market data in memory."""

import argparse
import json
import os
import sys
import time
from collections import Counter, deque
from datetime import datetime, time as clock_time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from longport.openapi import AdjustType, Config, Market, Period, QuoteContext, SubType, TradeSession, TradeSessions, TradeStatus

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.intraday_quote_summary import CHECKS, book_metrics, measurements, verdicts

NY = ZoneInfo("America/New_York")
QQQ, MIN, RAW, RTH = "QQQ.US", Period.Min_1, AdjustType.NoAdjust, TradeSessions.Intraday
FUNDS = ["TQQQ.US", "SQQQ.US"]


def now():
    return datetime.now(NY)


def paper(out):
    from scripts.refresh_longport_access_token import APP_KEY_SECRETS, APP_SECRET_SECRETS, TARGET_SECRETS, _access_secret_latest

    values = []
    out["credentials_read"] = 0
    for names in (APP_KEY_SECRETS, APP_SECRET_SECRETS, TARGET_SECRETS):
        value = _access_secret_latest(os.environ["GCP_PROJECT_ID"], names["paper"])
        if not value or not value.isprintable():
            raise ValueError
        if os.getenv("GITHUB_ACTIONS"):
            print("::add-mask::" + value.replace("%", "%25"), flush=True)
        values.append(value)
        out["credentials_read"] += 1
    return Config(*values, enable_print_quote_packages=False)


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
    same = [abs(float(a.close) / float(b.close) - 1) < 0.05 for a, b in zip(actual, adjusted)]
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


def books(q, call, depth, check):
    quotes = {s.symbol: s for s in call(q.quote, FUNDS) or []}
    public, valid = {}, {}
    for fund in FUNDS:
        start, clock = now(), time.monotonic()
        book = call(q.depth, fund)
        rtt, trade = time.monotonic() - clock, quotes.get(fund)
        info = public[fund] = dict(fresh=False, rtt_s=round(rtt, 4), offset_s=round((start - check).total_seconds(), 3))
        if not trade or not book or not book.bids or not book.asks:
            continue
        age = (now() - trade.timestamp.astimezone(NY)).total_seconds()
        book_metrics(info, book, depth.get(fund), trade.trade_status == TradeStatus.Normal, age, rtt)
        if info["fresh"]:
            valid[fund[:-3]] = (start, int(book.bids[0].price * 100), int(book.asks[0].price * 100))
    return public, valid


def regular_session(q, call, day, out):
    level, packages = call(q.quote_level), call(q.quote_package_details)
    labels = ["".join(c for c in (p.key + " " + p.name).upper() if c.isalnum()) for p in packages or []]
    out.update(level_known=bool(level), packages=len(labels),
               us_lv1=any("USLV1" in label or "USLEVEL1" in label for label in [*labels, level or ""]) or None)
    calendar = call(q.trading_days, Market.US, day, day)
    if not calendar or day in calendar.half_trading_days or day not in calendar.trading_days:
        reason = "short_session" if calendar and day in calendar.half_trading_days else "holiday"
        out["missing"].append(reason if calendar else "calendar")
        return False
    return True


def record_check(event, public, quotes, feeds, target, out):
    n, s = event
    sample = out["checks"][f"{n}+{s}"] = dict(books=public)
    for path, rows in feeds.items():
        through = next((i for i in range(n) if i not in rows), n)
        signal = target(rows, n, quotes)
        reason = out["missing"][0] if out["missing"] else "minute_gap" if through < n else None
        if signal not in ("flat", "unknown") and signal not in quotes:
            reason = "no_fresh_book"
        sample[path] = dict(through=through, target=signal, eligible=reason is None, skip=reason)


def start_feeds(history, opening, shift, first, out):
    seed = {minute(b, opening) - shift: row(b) for b in history(opening.date())} if first else {}
    feeds = {k: {i: b for i, b in seed.items() if 0 <= i < first and (b["v"] or 0) > 0} for k in ("poll", "stream")}
    lags, counts = {k: {} for k in feeds}, {k: Counter() for k in feeds}

    def receive(path, bar, at, requested):
        i = minute(bar, opening) - shift
        lag = (at - opening).total_seconds() - 60 * (i + 1)
        if not first <= i < 390 or lag < 0 or (requested and lag < (at - requested).total_seconds()):
            return
        if (bar.volume or 0) <= 0:
            counts[path]["no_volume"] += 1
            return
        data = row(bar)
        if i in feeds[path]:
            counts[path]["duplicates" if data == feeds[path][i] else "revisions"] += 1
        if path == "stream" and out.get("reconnected") and "recovery_s" not in out:
            out["recovery_s"] = round((at - opening).total_seconds() - 105 * 60 - 25, 3)
        lags[path].setdefault(i, round(lag, 3))
        feeds[path][i] = data

    return feeds, lags, counts, receive


def subscribe(q, call, out):
    queue, depth = deque(), {}
    q.set_on_candlestick(lambda s, e: queue.append((now(), [e.candlestick], None)) if e.is_confirmed else None)
    q.set_on_depth(lambda s, e: depth.update({s: e}))
    out["initial"] += len(call(q.subscribe_candlesticks, QQQ, MIN, RTH) or [])
    call(q.subscribe, FUNDS, [SubType.Depth])
    return queue, depth


def schedule(opening, begin, end):
    events = {i * 60 + s: None for i in range(1, 391) for s in (1, 4, 15, 40, 55)}
    events.update({n * 60 + s: (n, s) for n in CHECKS for s in (5, 60)})
    events[105 * 60 + 25] = "reconnect"
    events[int((end - opening).total_seconds())] = "end"
    for offset, event in sorted(events.items()):
        due = opening + timedelta(seconds=offset)
        if begin <= due <= end:
            yield due, event


def drain(pending, queue, due, receive):
    # Late replies remain available to later samples, never to a past deadline.
    for path, batches in (("poll", pending), ("stream", queue)):
        while batches and batches[0][0] <= due:
            at, bars, requested = batches.popleft()
            for bar in bars:
                receive(path, bar, at, requested)


def replay(q, call, bars, opening, shift, target, out):
    final = {minute(b, opening) - shift: row(b) for b in bars}
    final = {i: b for i, b in final.items() if 0 <= i < 390 and b["v"] and b["v"] > 0}
    if now() >= opening + timedelta(minutes=390):
        out["replay"] = {str(n): target(final, n, {}) for n in CHECKS}
        quote = call(q.quote, [QQQ])
        if quote and quote[0].volume:
            out["volume_ratio"] = sum(b["v"] for b in final.values()) / quote[0].volume
    return final


def probe(engine, connect, begin, end, out):
    opening = begin.replace(hour=9, minute=30)
    day, calls = opening.date(), Counter()
    errors = out["errors"] = Counter()
    out.update(day=str(day), missing=[], checks={}, replay={}, throttles=0, initial=0)

    def call(fn, *args):
        calls[int(time.time() // 60)] += 1
        try:
            return fn(*args)
        except Exception as exc:
            code = getattr(exc, "code", None)
            errors[f"{type(exc).__name__}:{code if isinstance(code, int) else 0}"] += 1
            if code == 429 or any(t in str(exc).lower() for t in ("rate limit", "too many", "throttl", "frequency")):
                out["throttles"] += 1
                time.sleep(2)

    q = call(connect)
    if not q:
        return out["missing"].append("connection")
    if not regular_session(q, call, day, out):
        return

    def history(d, adjustment=RAW, period=MIN, last=None):
        return call(q.history_candlesticks_by_date, QQQ, period, adjustment, d, last or d, RTH) or []

    prior = call(q.trading_days, Market.US, day - timedelta(days=28), day - timedelta(days=1))
    shift, previous, sessions = warmup(engine, history, prior, opening, out)
    if shift is None:
        return

    def target(rows, n, quotes):
        check = opening + timedelta(minutes=n)
        prefix = {i: b for i, b in rows.items() if i < n}
        if out["missing"] or len(prefix) != n:
            return "unknown"
        market = engine.Market(now(), clock_time(16), prefix, check,
                               previous, sessions, {k: engine.Quote(*v) for k, v in quotes.items()})
        return engine.signal(market, check) or "flat"

    first = max(0, int((begin - opening).total_seconds() // 60))
    feeds, lags, counts, receive = start_feeds(history, opening, shift, first, out)
    pending = deque()
    queue, depth = subscribe(q, call, out)
    for due, event in schedule(opening, begin, end):
        time.sleep(max(0, (due - now()).total_seconds()))
        drain(pending, queue, due, receive)
        if event == "end" or (now() - due).total_seconds() > 2:
            continue
        if event == "reconnect":
            replacement = call(connect)
            out["reconnected"] = bool(replacement)
            if replacement:
                q = replacement
                queue, depth = subscribe(q, call, out)
        elif event:
            n, _ = event
            public, quotes = books(q, call, depth, opening + timedelta(minutes=n))
            record_check(event, public, quotes, feeds, target, out)
        else:
            requested = now()
            bars = call(q.candlesticks, QQQ, MIN, 390, RAW, RTH) or []
            pending.append((now(), bars, requested))

    final = replay(q, call, history(day), opening, shift, target, out)
    out.update(peak_calls_per_minute=max(calls.values()), history_minutes=len(final),
               streamed_books=len(depth), throttle_backoff_s=2 * out["throttles"])
    stop = min(390, int(((end - opening).total_seconds() - 1) // 60))
    measurements(out, feeds, lags, counts, final, first, stop)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from", dest="start", required=True)
    parser.add_argument("--until", required=True)
    parser.add_argument("--checkout", type=Path, required=True)
    args = parser.parse_args()
    sys.path.insert(0, str(args.checkout / "src/us_equity_snapshot_pipelines/research"))
    import intraday_engine as engine

    begin, end = (datetime.combine(now().date(), datetime.strptime(t, "%H:%M").time(), NY)
                  for t in (args.start, args.until))
    out = {}
    try:
        if now() >= end or begin >= end:
            out["missing"] = ["outside_window"]
        else:
            time.sleep(max(0, (begin - now()).total_seconds()))
            config = paper(out)
            probe(engine, lambda: QuoteContext(config), begin, end, out)
    except Exception as exc:
        out["missing"] = [type(exc).__name__]
    data = json.dumps({**out, **verdicts(out)}, separators=(",", ":"))
    Path("intraday-summary.json").write_text(data + "\n")
    print(data)


if __name__ == "__main__":
    main()
