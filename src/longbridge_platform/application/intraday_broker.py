"""LongPort PAPER Day orders and overlapping USD account evidence."""

from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
from math import ceil
from zoneinfo import ZoneInfo

from longport import openapi as sdk
from quant_research.research import intraday_orders as policy

from . import broker_reconciliation as recon
from .intraday_calls import Deferred, Throttled

NY = ZoneInfo("America/New_York")
FUNDS = ("TQQQ.US", "SQQQ.US")
TERMINAL = {"FILLED": "filled", "CANCELED": "cancelled", "EXPIRED": "expired",
            "REJECTED": "rejected", "PARTIALWITHDRAWAL": "cancelled"}


class EvidenceError(ValueError):
    """Only fixed, public reason codes may cross the status boundary."""


def require(ok, cause):
    if not ok:
        raise EvidenceError(cause)


def whole(value):
    number = Decimal(str(value))
    require(number == int(number), "fractional_amount")
    return int(number)


def cents(value):
    return whole(Decimal(str(value)) * 100)


def stamp(at):
    return at.astimezone(NY).isoformat()


def tag(intent, attempts=(), *, new=False):
    base = f"id{intent.check:%Y%m%d%H%M%S}{intent.side}{intent.number}"
    # A recovered reservation or a new session can reuse a policy leg, never a broker tag.
    count = sum(key.startswith(base) for key in attempts)
    index = count if new else count - 1
    return f"{base}-{index}" if index > 0 else base


def _terms(intent):
    return [intent.symbol + ".US", intent.side, intent.shares,
            "LO" if intent.side == "buy" else "MO", intent.limit, "Day", "RTHOnly"]


def _name(value):
    return str(value).split(".")[-1]


def _detail(order, trades, fee=None):
    row = recon._normalize_order(order)
    state = row["status"]
    require(state in TERMINAL or state in recon._WORKING_ORDER_STATUSES, "order_status")
    side = _name(order.side).lower()
    require(side in ("buy", "sell") and order.currency == "USD", "order_side")
    quantity = whole(order.quantity)
    kind = _name(order.order_type)
    # A market order has no limit: the broker reports its execution price there, with fractions of a cent.
    price = cents(order.price) if order.price and kind != "MO" else None
    terms = [order.symbol, side, quantity, kind, price,
             _name(order.time_in_force), _name(order.outside_rth)]
    charge = getattr(order, "charge_detail", None)
    if charge and charge.currency == "USD" and charge.total_amount is not None:
        fee = round(Decimal(str(charge.total_amount)) * 100)
    cumulative = whole(order.executed_quantity)
    require(0 <= cumulative <= quantity and quantity > 0, "order_quantity")
    require(state != "FILLED" or quantity == cumulative, "order_quantity")
    require(all(t["symbol"] == order.symbol for t in trades), "trade_symbol")
    shares = sum(whole(t["quantity"]) for t in trades)
    require(shares == cumulative, "await_fills")
    value = sum(Decimal(t["price"]) * whole(t["quantity"]) for t in trades)
    if shares:
        require(abs(value / shares - order.executed_price) <= Decimal("0.0001"), "fill_price")
    return dict(terms=terms, status=TERMINAL.get(state, "working"), filled=shares, fee=fee,
                value=round(value * 100), at=stamp(order.submitted_at), remark=order.remark,
                trades=sorted(trades, key=lambda t: t["trade_id"]))


def _page(trade, method, **kwargs):
    try:
        rows = trade.page(method, **kwargs)
    except (Deferred, Throttled):
        raise
    except Exception as exc:
        raise EvidenceError("history_unavailable") from exc
    require(isinstance(rows, (list, tuple)), "invalid_history")
    return tuple(rows)


def _history(trade, since, now, ids, data, refresh, orders, executions):
    previous = data["orders"]
    result = {}
    if refresh:
        interval = dict(start_at=since, end_at=trade.as_of)
        orders = _page(trade, "history_orders", **interval) + orders
        executions += _page(trade, "history_executions", **interval)
    else:
        result = {k: r for k, r in previous.items() if r["at"][:10] < str(now.date())}
    rows = {o.order_id: o for o in orders if o.symbol in FUNDS and o.submitted_at.astimezone(NY) >= since}
    grouped = _executions(executions, since)
    keys = rows.keys() | (set(ids) - result.keys())
    require(grouped.keys() <= keys, "orphan_trade")
    for key in sorted(keys):
        old, order = previous.get(key), rows.get(key)
        if _needs_detail(old, refresh, now, data):
            order = _order_detail(trade, order, key)
        require(order and key == order.order_id and order.symbol in FUNDS, "order_identity")
        result[key] = _detail(order, grouped[key], old and old["fee"])
    return result


def _needs_detail(old, refresh, now, data):
    if not old or old["status"] == "working" or old["fee"] is None:
        return True
    return refresh and (old["at"][:10] == str(now.date()) or data.get("detail_day") != str(now.date()))


def _order_detail(trade, order, key):
    if order and recon._normalize_order(order)["status"] in TERMINAL:
        return trade.page("order_detail", key)
    return trade.order_detail(key)


def _executions(executions, since):
    seen, grouped = {}, defaultdict(list)
    for item in executions:
        if item.symbol not in FUNDS or item.trade_done_at.astimezone(NY) < since:
            continue
        t = recon._normalize_execution(item)
        t["trade_done_at"] = stamp(item.trade_done_at)
        require(whole(t["quantity"]) > 0 and Decimal(t["price"]) > 0, "trade_terms")
        require(seen.setdefault(t["trade_id"], t) == t, "duplicate_trade")
    for t in seen.values():
        grouped[t["order_id"]].append(t)
    return grouped


def _flows(trade, since):
    flows = []
    for page in range(1, 1001):
        rows = _page(trade, "cash_flow", start_at=since, end_at=trade.as_of, page=page, size=100)
        for row in rows:
            if row.currency == "USD" and _name(row.business_type) == "Cash":
                sign = {"In": 1, "Out": -1}[_name(row.direction)]
                flows.append([stamp(row.business_time), sign * abs(cents(row.balance))])
        if len(rows) < 100:
            return sorted(flows)
    raise ValueError("cash_flow_incomplete")


def _cash(trade, notices, *, scope):
    balance, = trade.account_balance(currency="USD")
    infos = recon._normalize_cash(balance)["cash_infos"]
    usd, = [info for info in infos if info["currency"] == "USD"]
    native, = [info for info in balance.cash_infos if info.currency == "USD"]
    if len(infos) > 1:
        notices["other_currency"] = True
    available, frozen, settling = (cents(usd[key + "_cash"]) for key in ("available", "frozen", "settling"))
    # PAPER has no spendable proof until the fills have been reconciled.
    paper = scope == "PAPER"
    settled = 0 if paper else min(cents(native.withdraw_cash), available - max(0, settling))
    return dict(cash=available + frozen, frozen=frozen, settling=settling, settled=settled,
                settlement="paper_t1" if paper else "broker")


def _sale_proceeds(row, day):
    trades = [t for t in row["trades"] if t["trade_done_at"][:10] == day]
    if len(trades) == len(row["trades"]):
        return max(0, row["value"] - (row["fee"] or 0))
    # An order-level fee cannot be attributed to one day of a multi-day sale.
    return round(sum(Decimal(t["price"]) * whole(t["quantity"]) for t in trades) * 100)


def _positions(trade, notices):
    positions = defaultdict(lambda: [0, 0])
    for channel in trade.stock_positions().channels:
        for item in channel.positions:
            if item.symbol not in FUNDS:
                if item.quantity:
                    notices["other_fund"] = True
                continue
            row = recon._normalize_position(item, account_channel=channel.account_channel)
            qty, free = whole(row["quantity"]), whole(item.available_quantity)
            require(row["currency"] == "USD" and 0 <= free <= qty, "position")
            if qty:
                positions[item.symbol][0] += qty
                positions[item.symbol][1] += free
    require(len(positions) <= 1, "multiple_funds")
    return dict(positions)


def _match(key, order, attempts):
    matches = [name for name, a in attempts.items() if a.get("id") == key or name == order["remark"]]
    if not matches:
        require(not (order["remark"] or "").startswith("id") and order["status"] != "working", "foreign_order")
        return None
    require(len(matches) == 1, "ambiguous_order")
    name, = matches
    a = attempts[name]
    require(a.setdefault("id", key) == key and a["terms"] == order["terms"], "order_mismatch")
    return name


class PaperBroker:
    """The ledger is a private working copy of the account head for this read."""

    def __init__(self, trade, quotes, clock, ledger, journal, transient=(), *, scope):
        self.trade, self.clock, self.data, self.j = trade, clock, ledger, journal
        self.scope = scope
        self.quotes, self.transient = quotes, transient
        self.review = ""
        self.manual = False
        self.observed = None

    def snapshot(self, since, ids, refresh=True):
        now = self.clock()
        read = recon._read_collection
        try:
            today = read(self.trade, "today_orders")
            fills = read(self.trade, "today_executions")
        except recon.LongBridgeReconciliationReadError as exc:
            raise EvidenceError("today_unavailable") from (exc.__cause__ or exc)
        require(self.clock() - now <= timedelta(seconds=5), "today_slow")
        self.read_at = self.trade.as_of
        # Fills carry no side. Reserve every fill in other securities: one of them can be a sale.
        self.other = sum(ceil(Decimal(str(f.price)) * Decimal(str(f.quantity)) * 100)
                         for f in fills if f.symbol not in FUNDS)
        try:
            account = _cash(self.trade, self.data["notices"], scope=self.scope)
        except (Deferred, Throttled):
            raise
        except Exception:
            account = dict(cash=None, settled=0)
            self.review = "cash_unavailable"
        account["positions"] = _positions(self.trade, self.data["notices"])
        symbol = next(iter(account["positions"]), None)
        qty, free = account["positions"].get(symbol, (0, 0))
        # Today's lists plus terminal detail cover an outstanding Day order.
        # Re-reading history on every own fill exhausts the shared call budget.
        pending = self.j.attempt and self.j.since.date() == now.date()
        self.refresh = refresh if pending else self._refresh(refresh, account, fills, today)
        if self.refresh and not self.trade.priority:
            self.trade.priority = "backlog"
        orders = _history(self.trade, since, now, ids, self.data, self.refresh, today, fills)
        current = self.reconcile(orders, account, since, now)
        if self.refresh:
            self.data["detail_day"] = str(now.date())
        return self._report(current, symbol, qty, free, account)

    def _refresh(self, refresh, account, fills, today):
        previous = self.data["orders"]
        known = {t["trade_id"] for row in previous.values() for t in row["trades"]}
        prior = self.data.get("account", {})
        if self.scope == "PAPER":
            prior = dict(prior, settled=0)  # Compare broker reads before applying today's sales.
        return (refresh or account != prior
                or any(f.trade_id not in known for f in fills)
                or any(o.order_id not in previous and not (o.remark or "").startswith("id") for o in today))

    def _report(self, current, symbol, qty, free, account):
        report = None
        if current:
            key, row = current
            report = policy.Report(self.j.intent, key, row["status"], row["filled"],
                                   row["status"] in self.transient)
        working = (report,) if report and report.status == "working" else ()
        return policy.DaySnapshot(True, account["settled"], self.data["equity"], free,
                                  symbol and symbol[:-3], qty, working, None if working else report,
                                  tuple(self.fills))

    def still_working(self, key):
        order = self.trade.order_detail(key)
        return order.order_id == key and recon._normalize_order(order)["status"] in recon._WORKING_ORDER_STATUSES

    def prices(self):
        try:
            return {t.symbol: t for t in self.quotes.quote(list(FUNDS))}
        except Exception:
            return {}

    def mark(self, b, bid, trade, now, settings):
        if self.review:
            return self.data["equity"]
        cash = self.data["account"]["cash"]
        if not b.position:
            return cash
        if bid:
            return cash + bid.bid_cents * b.position
        if (trade and trade.last_done and trade.last_done > 0 and
                0 <= (now - trade.timestamp.astimezone(NY)).total_seconds() <= settings.last_trade):
            self.observed = trade.timestamp.astimezone(NY)
            return cash + round(trade.last_done * 100 * b.position)
        self.review = "missing_mark"
        return self.data["equity"]

    def reconcile(self, orders, account, since, now):
        data, j = self.data, self.j
        previous, attempts = data["orders"], data["attempts"]
        require(previous.keys() <= orders.keys(), "missing_order")
        self.fills, self.manual = [], False
        current = None
        for key, row in orders.items():
            old = previous.get(key)
            if old:
                require(all(t in row["trades"] for t in old["trades"]), "missing_fill")
                if old["status"] != "working":
                    require(old["status"] == row["status"] and old["filled"] == row["filled"], "terminal_changed")
            name = _match(key, row, attempts)
            if name and j.intent and name == tag(j.intent, attempts):
                current = key, row
                if not j.final or j.intent.side == "sell":
                    self.fills = _fills(row, j.entry.check)
            else:
                require(row["status"] != "working", "unreserved_order")
        # Match and book the terminal report before rebasing any manual residual.
        expected = sum(f.quantity for f in j.fills.union(self.fills))
        actual = sum(p[0] for p in account["positions"].values())
        self._balance(orders, account, since, now)
        self.manual = expected != actual and (not j.attempt or bool(current and current[1]["status"] != "working"))
        data.update(orders=orders, account=account)
        return current

    def _balance(self, orders, account, since, now):
        data = self.data
        net = defaultdict(int)
        delta = 0
        for row in orders.values():
            symbol, side = row["terms"][:2]
            sign = 1 if side == "buy" else -1
            net[symbol] += sign * row["filled"]
            delta -= sign * row["value"] + (row["fee"] or 0)
            if row["filled"] and row["fee"] is None:
                self.review = "missing_fee"
        actual = {symbol: p[0] for symbol, p in account["positions"].items()}
        require({s: n for s, n in net.items() if n} == actual, "position_mismatch")
        if account["cash"] is None:
            return
        if self.scope == "PAPER":
            day = stamp(now)[:10]
            pending = sum(_sale_proceeds(r, day) for r in orders.values() if r["terms"][1] == "sell")
            account["settled"] = max(0, account["cash"] - account["frozen"] - pending - self.other)
        try:
            self._cash_gap(account, since, now, delta)
        except (Deferred, Throttled):
            raise
        except Exception:
            self.review = "cash_flow_unavailable"

    def _cash_gap(self, account, since, now, delta):
        data = self.data
        if self.refresh:
            retained = [f for f in data["flows"] if f[0] < stamp(since)]
            data["flows"] = retained + _flows(self.trade, since)
        expected = account["cash"] - data["opening"] - delta
        last = data.get("wide_at")
        if expected != sum(v for _, v in data["flows"]) and (
                not last or now - datetime.fromisoformat(last) >= timedelta(minutes=10)):
            start = max(datetime.fromisoformat(data.get("cash_since", data["since"])),
                        now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=10))
            retained = [f for f in data["flows"] if f[0] < stamp(start)]
            data["flows"] = retained + _flows(self.trade, start)
            data["wide_at"] = stamp(now)
        gap = expected - sum(v for _, v in data["flows"])
        gap += self._late_record(gap)
        if not gap:
            data.pop("mismatch_day", None)
        elif (data.setdefault("mismatch_day", str(now.date())) < str(now.date())
              and not account["positions"] and not self.review and self.refresh and not self.j.attempt):
            data["opening"] += gap
            data["adjustment"] = gap
            data["assumed"] = data.get("assumed", 0) + gap
            data["notices"]["opening_difference"] = gap
            data.pop("mismatch_day")
        else:
            self.review = self.review or "cash_mismatch"

    def _late_record(self, gap):
        """A broker record that arrives after its difference was already taken into the opening balance."""
        data = self.data
        assumed, new = data.get("assumed", 0), sum(v for _, v in data["flows"]) - data.get("flow", 0)
        if not (assumed * new > 0 > assumed * gap):
            return 0
        known = min(abs(assumed), abs(new), abs(gap)) * (1 if assumed > 0 else -1)
        data["opening"] -= known
        data["assumed"] -= known
        data["matched"] = data.get("matched", 0) - known
        return known

    def submit(self, intent):
        symbol, side, qty, kind, limit, _, _ = _terms(intent)
        require(symbol in FUNDS and intent.validity == "RTH_DAY", "invalid_intent")
        try:
            result = self.trade.submit_order(symbol, getattr(sdk.OrderType, kind),
                sdk.OrderSide.Buy if side == "buy" else sdk.OrderSide.Sell, Decimal(qty),
                sdk.TimeInForceType.Day, submitted_price=Decimal(limit) / 100 if limit else None,
                outside_rth=sdk.OutsideRTH.RTHOnly, remark=tag(intent, self.data["attempts"]))
            return policy.Outcome("accepted", result.order_id) if result.order_id else policy.Outcome("unknown")
        except (Deferred, Throttled):
            raise
        except Exception:
            return policy.Outcome("unknown")

    def cancel(self, broker_id):
        try:
            self.trade.cancel_order(broker_id)
            return policy.Outcome("accepted", broker_id)
        except (Deferred, Throttled):
            raise
        except Exception:
            return policy.Outcome("unknown")


def _fills(row, check):
    symbol, side = row["terms"][:2]
    sale = side == "sell"
    return [policy.Fill(t["trade_id"], check, symbol[:-3], sale, whole(t["quantity"]) * (-1 if sale else 1))
            for t in row["trades"]]
