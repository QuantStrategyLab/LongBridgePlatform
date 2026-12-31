"""One immutable sequence per physical simulator. Status is never a lock."""

import json
from dataclasses import replace
from datetime import date, datetime, time, timedelta

from quant_platform_kit.cloud.ports import ObjectStore
from quant_research.research import intraday_orders as policy

from .intraday_broker import NY, _fills, require, stamp


def _encode(value):
    if isinstance(value, frozenset):
        return sorted(value)
    return value.isoformat()


def _at(value):
    if not value:
        return None
    at = datetime.fromisoformat(value)
    require(at.utcoffset() is not None, "missing_offset")
    return at.astimezone(NY)


def _timed(cls, fields):
    return cls(_at(fields[0]), *fields[1:])


def _fills_from_json(rows):
    return frozenset(policy.Fill(key, _at(check), *terms) for key, check, *terms in rows)


def _decode(row):
    row["day"] = date.fromisoformat(row["day"])
    row["cancel_at"] = _at(row.get("cancel_at"))
    for key in ("since", "last_check"):
        row[key] = _at(row[key])
    for key, cls in (("intent", policy.DayIntent), ("entry", policy.Order)):
        if row[key]:
            row[key] = _timed(cls, row[key])
    if row["last_exit"]:
        check, symbol = row["last_exit"]
        row["last_exit"] = _at(check), symbol
    row["skipped"] = frozenset(map(_at, row["skipped"]))
    row["fills"] = _fills_from_json(row["fills"])
    if row["reconciled"]:
        report, fills = row["reconciled"]
        proof = policy.Report(_timed(policy.DayIntent, report[0]), *report[1:])
        row["reconciled"] = proof, _fills_from_json(fills)
    return policy.DayJournal(**row)


class Journal:
    def __init__(self, store: ObjectStore, root: str):
        self.store, self.root = store, root
        self.prefix = root + "/journal/"
        self.sequence = None
        self.marked = (None, None)
        self.peak, self.flow = None, 0

    def path(self, n):
        return f"{self.prefix}{n:012d}.json"

    def seed(self, since, cash):
        """Provision once, using the attested flat USD opening balance."""
        require(not self.store.exists(self.path(0)), "already_seeded")
        data = dict(since=stamp(since), opening=cash, peak=cash, equity=cash,
                    orders={}, attempts={}, flows=[], notices={}, costs=[], review="")
        return self.append(policy.DayJournal(since.date(), cash, sequence=-1), data)

    def _start(self):
        # Full snapshots every sequence. Locate the last thousand-key prefix
        # by its immutable boundary, even with no recent status or activity.
        low, high = 0, 1
        while self.store.exists(self.path(high * 1000)):
            low, high = high, high * 2
        while high - low > 1:
            mid = (low + high) // 2
            if self.store.exists(self.path(mid * 1000)):
                low = mid
            else:
                high = mid
        first = low * 1000
        keys = sorted(self.store.list(f"{self.prefix}{low:09d}"))
        require(keys == [self.path(first + i) for i in range(len(keys))], "journal_gap")
        require(not first or self.store.exists(self.path(first - 1)), "journal_gap")
        return first + len(keys) - 1

    def head(self):
        n = self._start() if self.sequence is None else self.sequence
        while self.store.exists(self.path(n + 1)):
            n += 1
        require(n >= 0 and self.store.exists(self.path(n)), "journal_gap")
        if self.store.exists(self.path(n + 2)):
            require(self.store.exists(self.path(n + 1)), "journal_gap")
            return self.head()
        self.sequence = n
        j, data = self.load(n)
        if self.marked[0] == n:
            data["equity"] = self.marked[1]
        return j, data

    def load(self, n):
        data = json.loads(self.store.read_text(self.path(n)))
        j = _decode(data.pop("journal"))
        require(j.sequence == n and data.pop("prior") == n - 1, "journal_gap")
        return j, data

    def remember(self, data):
        flow = data.get("net_flow", 0)
        if self.peak is not None:
            data["peak"] = max(data["peak"], self.peak + flow - self.flow)
        self.peak = data["peak"]
        self.flow = flow

    def changed(self, before, data, now):
        self.remember(data)
        self.marked = self.sequence, data["equity"]
        peak = before["peak"]
        before.update(equity=data["equity"], peak=data["peak"])
        if before != data:
            return True
        last = _at(data.get("peak_at"))
        return data["peak"] > peak and (not last or now - last >= timedelta(minutes=1))

    def append(self, j, data, now=None):
        if now:
            data["peak_at"] = stamp(now)
        row = replace(j, sequence=j.sequence + 1)
        value = json.dumps(dict(data, prior=j.sequence, journal=vars(row)), default=_encode)
        if self.store.create_text(self.path(row.sequence), value, "application/json") is True:
            return row
        return None


def adopt(j, data, snapshot, now):
    """Rebase to the remaining lots of actual purchases after a manual fill."""
    symbol = snapshot.symbol
    if not symbol:
        return policy.DayJournal(j.day, j.baseline, j.locked, j.ended, sequence=j.sequence,
                                 last_check=j.entry.check if j.entry else j.last_check,
                                 last_exit=(policy.latest_check(now), j.entry.symbol) if j.entry else j.last_exit)
    buys = sorted((r for r in data["orders"].values() if r["terms"][:2] == [symbol + ".US", "buy"]),
                  key=lambda r: r["at"], reverse=True)
    check = j.entry.check if j.entry and j.entry.symbol == symbol else _at(buys[0]["at"])
    left, lots = snapshot.position, []
    for row in buys:
        for fill in _fills(row, check):
            if left:
                lots.append(fill._replace(quantity=min(left, fill.quantity)))
                left -= lots[-1].quantity
    require(left == 0, "missing_lots")
    entry = policy.Order(check, symbol, snapshot.position)
    intent = policy.DayIntent(check, symbol, "buy", snapshot.position, "limit", None)
    return replace(j, day=check.date(), entry=entry, intent=intent, final=snapshot.position,
                   since=now, fills=frozenset(lots), broker_id=None, reconciled=None)


def _costs(data, now):
    month = now.strftime("%Y-%m")
    if data.get("month") != month:
        data.update(month=month, costs=[], expensive=False)
    for attempt in data["attempts"].values():
        row = data["orders"].get(attempt.get("id"))
        if not row or any((row["status"] == "working", not row["filled"], row["fee"] is None)):
            continue
        if not row["at"].startswith(month):
            continue
        if not attempt["reference"]:
            attempt["bps"] = None
            continue
        reference = attempt["reference"] * row["filled"]
        sign = 1 if row["terms"][1] == "buy" else -1
        cost = 10000 * (sign * (row["value"] - reference) + row["fee"]) / reference
        if "bps" not in attempt:
            data["costs"] = (data["costs"] + [[attempt["id"], cost]])[-20:]
        elif attempt["bps"] != cost:
            for record in data["costs"]:
                if record[0] == attempt["id"]:
                    record[1] = cost
        attempt.update(bps=cost, vwap=row["value"] / row["filled"])
        if len(data["costs"]) == 20 and sum(value for _, value in data["costs"]) > 100:
            data["expensive"] = True


def _roll(data, now):
    """Retain overlapping history. Advance only at a proven flat boundary."""
    cutoff = stamp(datetime.combine(now.date() - timedelta(days=1), time(), NY))
    old = {k: r for k, r in data["orders"].items() if r["at"] < cutoff}
    net = sum(r["filled"] * (1 if r["terms"][1] == "buy" else -1) for r in old.values())
    if net or data["since"] >= cutoff:
        return
    for key, row in old.items():
        data["opening"] += (1 if row["terms"][1] == "sell" else -1) * row["value"] - (row["fee"] or 0)
        del data["orders"][key]
    data["attempts"] = {n: a for n, a in data["attempts"].items()
                        if a.get("id") not in old and a.get("retired", cutoff) >= cutoff}
    data.setdefault("cash_since", data["since"])
    data["since"] = cutoff
    cutoff = max(data["cash_since"],
                 stamp(now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=10)))
    data["opening"] += sum(v for at, v in data["flows"] if at < cutoff)
    data["flows"] = [[at, v] for at, v in data["flows"] if at >= cutoff]
    data["cash_since"] = cutoff


def risk(j, data, b, now, settings, permit, session, observed=None):
    _costs(data, now)
    old_flow = data.get("flow", 0)
    flow = sum(v for _, v in data["flows"])
    if not data["review"]:
        adjustment = data.pop("adjustment", 0)
        # The late record explains an earlier adjustment, so it moves the marks only once.
        matched = data.pop("matched", 0)
        if matched > 0:
            data["debit"] = max(0, data.get("debit", 0) - matched)
        change = flow - old_flow + adjustment + matched
        if adjustment < 0:
            data["debit"] = data.get("debit", 0) - adjustment
            data["daily_debit"] = [str(now.date()), -adjustment]
        peak = max(b.equity, data["peak"] + change)
        data.update(peak=peak, equity=b.equity, flow=flow, net_flow=data.get("net_flow", 0) + change)
        j = replace(j, baseline=j.baseline + change)
        if j.day < now.date() and not j.entry:
            j = policy.DayJournal(now.date(), b.equity, ended=j.ended, sequence=j.sequence)
            _roll(data, now)
            data["flow"] = sum(v for _, v in data["flows"])
    deposits = sum(v for at, v in data["flows"] if at[:10] == str(now.date()) and v > 0)
    eligible = max(0, min(settings.cap, b.equity - deposits))
    settled = max(0, min(eligible, b.settled - deposits - settings.reserve))
    b = replace(b, settled=settled, equity=data["equity"])
    j, loss, budget = _loss(j, data, settings, now, observed or now)
    day, debit = data.get("daily_debit", ("", 0))
    limit = settings.daily_limit - (debit if day == str(now.date()) else 0)
    # The dedicated account is itself the sleeve. Convert to UESP portfolio units.
    portfolio = eligible * 100 // policy.Controls.sleeve_pct
    controls = policy.Controls(portfolio, settled, b.equity, limit, loss, budget,
                               permit, True, session, not (data["review"] or data["expensive"]))
    return j, b, controls


def _loss(j, data, settings, now, observed):
    peak = data["peak"]
    budget = max(1, min(settings.cap, peak) * 35)
    loss = (peak - data["equity"] + data.get("debit", 0)) * 100
    if data["review"]:
        return j, 0, budget
    if loss < budget:
        data.pop("loss_at", None)
    elif observed - _at(data.setdefault("loss_at", stamp(now))) < timedelta(seconds=60):
        # Close on the first breach. Only the second observation can end the sleeve.
        return replace(j, locked=True), 0, budget
    return j, loss, budget


def summary(j, data, b, now):
    trades = (dict(at=t["trade_done_at"], symbol=t["symbol"], side=row["terms"][1],
                   quantity=t["quantity"], price=t["price"])
              for row in data["orders"].values() for t in row["trades"])
    good = not data["review"]
    return dict(attempt_since=stamp(j.since) if j.attempt else None,
                position_value=b.equity - data["account"]["cash"] if good else None,
                today=b.equity - j.baseline if good and j.day == now.date() else None,
                adjusted_equity=b.equity - data.get("net_flow", 0) if good else None,
                last_trade=max(trades, key=lambda t: (t["at"], t["side"]), default=None))
