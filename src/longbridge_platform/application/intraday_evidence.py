"""Pure rules of the intraday jobs: what a broker reading proves and what is recorded."""

from dataclasses import replace
from datetime import datetime, time, timedelta

from quant_research.research import intraday_orders as policy

from longbridge_platform.application.intraday_broker import NY, stamp, tag
from longbridge_platform.application.intraday_journal import _at, adopt


def _untouched(b, intent):
    return (b.current and not b.reports and b.symbol == intent.symbol
            and b.sellable == b.position == intent.shares)


def _late_sale(intent, sent, now):
    """A closing sale whose answer was lost: there is no time for the usual minute."""
    return bool(intent.side == "sell" and now.time() >= time(15, 55)
                and sent.get("ack") and sent.get("outcome") == "unknown")


def _absent(j, data, b, broker):
    if j.attempt != "submit" or b.orders or b.terminal or j.broker_id:
        return False
    attempt = data["attempts"][tag(j.intent, data["attempts"])]
    fast = _late_sale(j.intent, attempt.get("submit", {}), broker.read_at)
    delay = timedelta(seconds=10 if fast else 60)
    if fast and (broker.review or not _untouched(b, j.intent)):
        return False
    elapsed = broker.read_at - j.since
    if attempt.get("id") or elapsed < delay or (not fast and elapsed == delay):
        return False
    # Measure from completion of the first list to the start of the second.
    first = _at(attempt.setdefault("close_absent_at" if fast else "absent_at", stamp(broker.clock())))
    return broker.read_at - first >= delay


def _residual(j, data, b, manual, now):
    if b.terminal and j.intent.side == "sell" and b.position:
        if j.since.date() == now.date():
            return j, b  # Let the policy consume this sale before reducing any residual.
        manual = True
    if manual:
        j = adopt(replace(j, attempt=""), data, b, now)
    if manual or (j.final and j.intent.side == "buy"):
        b = replace(b, terminal=None, reports=())
    return j, b


def _plan(m, controls, j, b, data, **rights):
    if not b.terminal or j.intent.side != "sell" or b.position == j.intent.shares - b.terminal.cumulative:
        return policy.step(m, controls, j, b, **rights)
    # Replay our proven terminal sale first. A manual sale cannot replenish
    # today's attempts. Only resize a replacement already granted by policy.
    remaining = j.intent.shares - b.terminal.cumulative
    available = remaining if b.sellable == b.position else 0
    prior = replace(b, position=remaining, sellable=available)
    result = policy.step(m, controls, j, prior, **rights)
    if result.action == "write_attempt":
        sale = result.journal.intent._replace(shares=min(b.position, remaining))
        reduced = adopt(result.journal, data, b, m.now)
        return result._replace(journal=replace(reduced, intent=sale))
    return result


def _flat(result, b, data):
    return result.state == "flat" and not (b.position or result.journal.attempt or b.orders or data["review"])


def _sample(samples, result, books, market, polled, check):
    key = f"{check:%H%M}+10"
    if key not in samples and timedelta(seconds=10) <= market.now - check <= timedelta(seconds=60):
        samples[key] = dict(at=stamp(market.now), polled=stamp(polled), through=stamp(market.through),
            books=books, reason=result.reason, target=policy.signal(market, check),
            action=result.reason if result.action == "write_attempt" else result.action)


def _evidence(data, broker, result, b, books, market, polled, role, close):
    now = market.now
    if result.state == "review":
        data["review"] = result.reason
    elif result.reason == "confirmed_flat" or not result.journal.attempt:
        data["review"] = broker.review
    elif result.alarm == "attempt_timeout":
        data["review"] = result.alarm
    day = str(now.date())
    if data.get("day") != day:
        data.update(day=day, receipts={}, samples={}, opening_account=data["account"])
    check = policy.latest_check(now)
    if check and polled and not broker.j.attempt:
        _sample(data["samples"].setdefault(role, {}), result, books, market, polled, check)
    if close and _flat(result, b, data):
        for minutes in (0, 5):
            if now >= datetime.combine(now.date(), close, NY) + timedelta(minutes=minutes):
                data["receipts"].setdefault(f"close+{minutes}", stamp(now))
