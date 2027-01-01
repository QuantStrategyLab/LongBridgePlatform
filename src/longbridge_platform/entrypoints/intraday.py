"""Independent PAPER jobs. The protected launcher supplies verified SDK sessions."""

import json
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from time import monotonic, sleep

from longport import openapi as sdk
from quant_research.research import intraday_orders as policy
from quant_research.research.intraday_engine import Market, Quote

from longbridge_platform.application.intraday_broker import (
    FUNDS, NY, EvidenceError, PaperBroker, _positions, _terms, cents, require, stamp, tag,
)
from longbridge_platform.application.intraday_calls import Calls, Deferred, Throttled
from longbridge_platform.application.intraday_evidence import _absent, _evidence, _flat, _plan, _residual
from longbridge_platform.application.intraday_journal import Journal, _at, adopt, risk, summary


@dataclass(frozen=True)
class Settings:
    root: str
    account: str
    credential: str
    revision: str
    cap: int
    daily_limit: int
    reserve: int
    shadow: bool = True
    round_trip: float = 2
    last_trade: int = 60
    window: int = 60
    source: str = "poll"
    # A close that the broker ends without a full fill is sent once more for the rest.
    transient: tuple = ("cancelled", "expired")
    permit_uri: str = ""

    def __post_init__(self):
        require(0 < self.round_trip <= 2 and 0 < self.last_trade <= 60 and 0 < self.window <= 60,
                "feed_settings")


@dataclass(frozen=True)
class Binding:
    scope: str
    account: str
    credential: str
    refreshed_until: datetime
    trade: object
    quotes: object
    feed: object  # (source, now) -> certified UESP Market, including previous close and warm-up


def now_et():
    return datetime.now(NY)


def _books(q, trades, clock):
    books = {}
    try:
        for symbol in FUNDS:
            start, tick = clock(), monotonic()
            depth = q.depth(symbol)
            elapsed = monotonic() - tick
            bid, ask, trade = depth.bids[0], depth.asks[0], trades[symbol]
            books[symbol[:-3]] = dict(at=stamp(start), rtt=elapsed, last=stamp(trade.timestamp),
                normal=trade.trade_status == sdk.TradeStatus.Normal, bid=cents(bid.price),
                ask=cents(ask.price), bids=bid.volume, asks=ask.volume)
    except Exception:
        pass  # Missing evidence never vetoes a required market exit.
    return books


def _quotes(books, now, settings):
    result = {}
    for symbol, b in books.items():
        age = (now - _at(b["last"])).total_seconds()
        if (b["normal"] and now - timedelta(seconds=60) <= _at(b["at"]) <= now
                and 0 <= b["rtt"] <= settings.round_trip and 0 <= age <= settings.last_trade
                and min(b["bids"], b["asks"]) > 0 and 0 < b["bid"] <= b["ask"]):
            result[symbol] = Quote(_at(b["at"]), b["bid"], b["ask"])
    return result


def _calendar(q, day):
    try:
        days = q.trading_days(sdk.Market.US, day, day)
        if day in days.half_trading_days:
            return time(13)
        return time(16) if day in days.trading_days else None
    except Exception:
        return None


class Job:
    def __init__(self, settings, binding, store, *, backup, clock=None):
        clock = clock or now_et
        self.s, self.binding, self.clock = settings, binding, clock
        self._verify()
        require(settings.source in ("poll", "stream"), "feed_settings")
        root = settings.root + ("/shadow/" if settings.shadow else "/paper/") + settings.account
        self.log = Journal(store, root)
        self.backup = backup
        self.role, self.peer = ("exit", "primary") if backup else ("primary", "exit")
        self.trade = Calls(binding.trade)
        self.ready = self.complete = self.history = self.cached = None
        self.next_read = 0
        self.status = dict(state="review", flat=False, review="unavailable", alarm="unavailable")
        self.day = clock().date()
        self.close = _calendar(binding.quotes, self.day)
        self.market = self.confirmed = self.missing = None
        self.lost = False
        self.resume_at = None
        prior = self.read(self.role)
        try:
            at = _at(prior["at"])
            if at.date() != self.day or at > clock():
                return
            self.resume_at = clock() + timedelta(seconds=30)
            if prior["role"] != self.role or prior["revision"] != settings.revision:
                return
            self.lost = prior.get("lost_supervision") is True
            self.confirmed, self.missing = _at(prior.get("confirmed")), _at(prior.get("missing"))
            ready = _at(prior["ready"])
            if ready.date() == self.day and ready <= at and ready.time() <= time(9, 25):
                self.ready, self.complete = ready, _at(prior.get("broker_at"))
                self.status = prior
        except (KeyError, ValueError, TypeError, AttributeError):
            pass

    def _verify(self):
        s, b = self.s, self.binding
        require(b.scope == "PAPER" and s.account and s.credential and s.revision
                and (s.account, s.credential) == (b.account, b.credential), "paper_binding")

    def read(self, name):
        try:
            uri = self.s.permit_uri if name == "permit" else ""
            value = json.loads(self.log.store.read_text(uri or self.log.root + "/" + name + ".json"))
            return value if isinstance(value, dict) else {}
        except Exception:
            return {}

    def _peer_age(self, peer, now):
        start = now.replace(hour=9, minute=25, second=0, microsecond=0)
        if not self.ready:
            self.ready = now
        if now < start:
            return timedelta(0)
        try:
            ready = _at(peer["ready"])
            if not timedelta(0) <= now - _at(peer["broker_at"]) <= timedelta(seconds=120):
                return None
            if (ready.date() == self.day and max(self.ready, ready) <= start
                    and peer["role"] == self.peer and peer["revision"] == self.s.revision):
                return now - _at(peer["at"])
        except (KeyError, ValueError, TypeError, AttributeError):
            return None

    def _fresh(self, peer, now):
        try:
            return all(timedelta() <= now - t <= timedelta(seconds=45)
                       for t in (self.complete, _at(peer.get("broker_at"))))
        except (TypeError, ValueError):
            return False

    def _allowed(self, permit, now):
        try:
            return (permit.get("enabled") is True and permit.get("revision") == self.s.revision
                    and permit.get("account") == self.s.account and permit.get("scope") == "PAPER"
                    and _at(permit["issued"]) <= now < _at(permit["expires"])
                    and self.binding.refreshed_until > now.replace(hour=16, minute=10, second=0, microsecond=0))
        except (KeyError, ValueError, TypeError):
            return False

    def _market(self):
        start = self.clock()
        check = policy.latest_check(start)
        try:
            market = self.binding.feed(self.s.source, start)
            if (market.now.date() == self.day and market.through <= start and check
                    and start >= check + timedelta(seconds=10) and market.through >= check
                    and (self.missing != check or self.clock() - check <= timedelta(seconds=self.s.window))):
                self.confirmed = check
                if self.missing == check:
                    self.missing = None
                self.market = market
                return market, start
        except Exception:
            pass
        if check and self.confirmed != check:
            self.missing = check
        empty = Market(start, time(16), {}, start.replace(hour=0, minute=0), 0, (), {})
        return self.market or empty, None

    def _mark(self, broker, b, quotes, trades, now):
        """Value the account and note whether its fund is halted."""
        trade = trades.get(f"{b.symbol}.US")
        halted = trade and trade.trade_status in (sdk.TradeStatus.Halted, sdk.TradeStatus.Suspend, sdk.TradeStatus.Fuse)
        return replace(b, equity=broker.mark(b, quotes.get(b.symbol), trade, now, self.s), halted=bool(halted))

    def _confirm(self, j, controls, market, polled, peer):
        """Allow a purchase only in the window of a check; close when a check was never confirmed."""
        now, check = market.now, policy.latest_check(market.now)
        if not check or market.through < check:
            polled = None
        window = timedelta(seconds=self.s.window)
        fresh = polled is not None and now - check <= window and self._fresh(peer, now)
        controls = replace(controls, live_quotes=controls.live_quotes and fresh, confirmed_check=self.confirmed)
        if check and self.confirmed != check and j.entry and now - check >= window:
            j = replace(j, closing=True)
        return j, controls, polled

    def _decide(self, j, data, right, broker, b):
        if not self.close:
            self.close = _calendar(self.binding.quotes, self.day)
        market, polled = self._market()
        # A locked, flat account needs no ETF prices during close reconciliation.
        trades = {} if j.locked and not j.entry and not b.position else broker.prices()
        books = _books(self.binding.quotes, trades, self.clock) if trades else {}
        j, b = _residual(j, data, b, broker.manual, self.clock())
        peer, permit = self.read(self.peer), self.read("permit")
        require(not self.log.store.exists(self.log.path(j.sequence + 1)), "stale_head")
        self._verify()
        now = self.clock()
        require(now.date() == self.day, "session_changed")
        age, allowed = self._peer_age(peer, now), self._allowed(permit, now)
        quotes = _quotes(books, now, self.s)
        b = self._mark(broker, b, quotes, trades, now)
        data["review"] = broker.review
        j, b, controls = risk(replace(j, review=False), data, b, now, self.s, allowed, bool(self.close), broker.observed)
        self.reconciled = j
        m = replace(market, now=now, close=self.close or time(16), quotes=quotes)
        j, controls, polled = self._confirm(j, controls, m, polled, peer)
        result = _plan(m, controls, j, b, data, backup=self.backup, peer_age=age, just_written=right)
        if broker.review == "history_pending" and result.action == "wait" and not result.journal.closing:
            raise Deferred
        return result, b, books, now, allowed, age, m, polled

    def _stalled(self, j, checked):
        now = self.clock()
        return now - checked > timedelta(seconds=3) or j.attempt == "submit" and now - j.since > timedelta(seconds=30)

    def _sellable(self, j, data, b):
        """Read the shares again; a position that is already smaller is not sold."""
        intent = j.intent
        qty, free = _positions(self.trade, data["notices"]).get(intent.symbol + ".US", (0, 0))
        if qty < intent.shares:
            if not self._retire(j, data, replace(b, position=qty, symbol=b.symbol if qty else None)):
                self._abandon(j)
            return False
        require(free >= intent.shares, "unavailable_shares")
        require(self.clock().date() == self.day and self.clock().time() < self.close, "session_changed")
        return True

    def _buyable(self, intent, peer, permit, now):
        return (self._fresh(peer, now) and self._allowed(permit, now)
                and now - intent.check <= timedelta(seconds=self.s.window))

    def _dispatch(self, j, broker, attempt, books, now):
        self.dispatching = True
        if j.attempt == "cancel":
            return broker.cancel(j.broker_id)
        outcome = broker.submit(j.intent)
        attempt.update(books=books, reference=_reference(j.intent, books, now, self.s))
        return outcome

    def _send(self, j, broker, data, books, b):
        intent = j.intent
        attempt = data["attempts"][tag(intent, data["attempts"])]
        require(not self.backup or intent.side == "sell" or j.attempt == "cancel", "exit_only")
        # Pace first. Nothing may wait between the last facts and the write.
        buy = j.attempt == "submit" and intent.side == "buy"
        self.trade.room(6 if buy else 2 if intent.side == "sell" else 1, True)
        checked = self.clock()
        require(not self.log.store.exists(self.log.path(j.sequence + 1)), "stale_head")
        if intent.side == "sell" and not self._sellable(j, data, b):
            return
        if buy:
            peer, permit = self.read(self.peer), self.read("permit")
        now = self.clock()
        if self._stalled(j, checked) or buy and not self._buyable(intent, peer, permit, now):
            self._abandon(j)
            return
        outcome = self._dispatch(j, broker, attempt, books, now)
        attempt[j.attempt] = dict(sent=stamp(now), ack=stamp(self.clock()), outcome=outcome.status)
        if outcome.broker_id:
            attempt["id"] = outcome.broker_id
            j = replace(j, broker_id=outcome.broker_id)
        written = self.log.append(j, data, now)
        self.status.update(state="closing" if j.closing else "entering", attempt=j.attempt, flat=False,
                           reason=outcome.status, sequence=(written or j).sequence, closing=j.closing)

    def _cached(self, broker, now, close):
        if self.trade.priority or not self.cached or self.cached[0] != broker.j.sequence:
            raise Deferred
        if now - self.complete > timedelta(seconds=45) or now.time() >= close:
            raise Deferred
        return self.cached[1]

    def _snapshot(self, broker, right):
        if self.resume_at and self.clock() < self.resume_at:
            raise Deferred
        j = broker.j
        if right:
            self.trade.priority = True
            if j.intent.side == "sell":
                broker.review = broker.data["review"]
                return replace(self.pending, reports=(), terminal=None)
            if j.attempt == "cancel" and broker.still_working(j.broker_id):
                broker.review = broker.data["review"]
                return self.pending
        try:
            return self._read(broker, right)
        except (Deferred, EvidenceError) as exc:
            if not j.final or j.attempt:
                raise
            # No outstanding order. Plan only a reduction while history catches up.
            broker.review = str(exc) or "history_pending"
            qty = sum(f.quantity for f in j.fills)
            return policy.DaySnapshot(True, 0, broker.data["equity"], qty, j.entry.symbol, qty)

    def _history_due(self, now, close):
        if time(15, 50) <= now.time() < close:
            return False
        if not self.history or self.history.time() < close <= now.time():
            return True
        # A refresh first due inside the signal window can wait until the window ends.
        due = self.history + timedelta(minutes=10)
        check = policy.latest_check(now)
        if check and check <= due and now - check <= timedelta(seconds=self.s.window):
            return False
        return now >= due

    def _prioritize(self, j, now, close):
        """Choose the call allowance and say whether this read refreshes the history."""
        if not j.attempt:
            refresh = self._history_due(now, close)
            self.trade.priority = "backlog" if refresh or self.trade.as_of else False
            return refresh
        self.status.update(attempt=j.attempt, flat=False, closing=j.closing, sequence=j.sequence,
                           attempt_since=stamp(j.since), state="closing" if j.closing else "entering")
        self.trade.priority = "sale" if j.intent.side == "sell" else True
        return j.since.date() < now.date()

    def _read(self, broker, right):
        j, now = broker.j, self.clock()
        close = self.close or time(16)
        refresh = self._prioritize(j, now, close)
        start = self.trade.clock()
        try:
            if not self.trade.priority and start < self.next_read and self.cached and self.cached[0] == j.sequence:
                raise Deferred
            # Four live reads, plus room to advance at least one cached history page or read our detail.
            self.trade.room(5 if self.trade.priority and not right else 4, self.trade.priority)
        except Deferred:
            return self._cached(broker, now, close)
        self.cached = None
        b = self._resume(broker, now, refresh)
        if broker.refresh:
            self.history = self.clock()
        if not broker.review:
            self.complete = self.clock()
            if not broker.manual and not j.attempt:
                self.cached = j.sequence, b
        self.next_read = start + self._interval(j, now)
        return b

    def _interval(self, j, now):
        if time(15, 55) <= now.time() < time(15, 58, 15):
            return 5
        return 20 if not j.entry and not self.s.shadow else 15

    def _resume(self, broker, now, refresh):
        j = broker.j
        ids = (j.broker_id,) if j.broker_id else ()
        self.trade.as_of = self.trade.as_of or now
        try:
            b = broker.snapshot(_at(broker.data["since"]), ids, refresh)
        except Exception as exc:
            if isinstance(exc.__cause__ or exc, Deferred):
                raise Deferred from None
            self.trade.pages.clear()
            self.trade.as_of = None
            raise
        self.trade.pages.clear()
        self.trade.as_of = None
        return b

    def _retire(self, j, data, b=None):
        # Only the successful create returns a right, local to this tick. A peer
        # or restart never reconstructs it, and a later head fences its creator.
        if j.attempt == "cancel":
            j = replace(j, attempt="submit")
        else:
            attempt = data["attempts"][tag(j.intent, data["attempts"])]
            attempt["retired"] = stamp(self.clock())
            if j.intent.side == "buy":
                j = replace(j, entry=None, intent=None, since=None, attempt="", closing=False)
            elif j.intent.number == 2 and "prior" in attempt:
                prior, _ = self.log.load(attempt["prior"])
                j = replace(prior, sequence=j.sequence, baseline=j.baseline, locked=j.locked, ended=j.ended)
            else:
                if b is None:
                    qty = sum(f.quantity for f in j.fills)
                    b = policy.DaySnapshot(True, 0, data["equity"], qty, j.entry.symbol, qty)
                j = adopt(replace(j, attempt=""), data, b, self.clock())
        return self.log.append(j, data, self.clock())

    def _abandon(self, right):
        # The peer may append its own reading meanwhile. Retire the same reservation on the new head.
        for _ in range(3):
            head, data = self.log.head()
            if (head.attempt, head.intent, head.since, head.cancel_at) != (
                    right.attempt, right.intent, right.since, right.cancel_at):
                return
            attempt = data["attempts"][tag(head.intent, data["attempts"])]
            if right.attempt != "cancel" and attempt["prior"] != right.sequence - 1:
                return
            if self._retire(head, data):
                return

    def _cycle(self, right):
        self.dispatching = False
        head, data = self.log.head()
        if right and right != head:
            self._abandon(right)
            return None, None
        before = deepcopy(data)
        self.log.remember(data)
        broker = PaperBroker(self.trade, self.binding.quotes, self.clock, data, head, self.s.transient,
                             scope=self.binding.scope)
        b = self._snapshot(broker, right)
        result, b, books, now, allowed, age, market, polled = self._decide(head, data, right, broker, b)
        j = replace(result.journal, sequence=head.sequence)
        if result.action in ("submit", "cancel"):
            require(right == head and not self.s.shadow, "dispatch_right")
            self._send(head, broker, data, books, b)
            return None, None
        if (right and j.attempt == head.attempt and j.intent == head.intent) or _absent(head, data, b, broker):
            if not self._retire(j, data, b) and right:
                self._abandon(right)
            return None, None
        _evidence(data, broker, result, b, books, market, polled, self.role, self.close)
        j = self._persist(head, j, before, data, result, b, books, now)
        if not j or (result.action == "write_attempt" and not self.s.shadow):
            return j, None
        return None, self._status(result, j, data, b, allowed, age, now)

    def _persist(self, head, j, before, data, result, b, books, now):
        reserve = result.action == "write_attempt"
        if reserve and self.s.shadow:
            j = head
        elif reserve:
            buy = j.intent.side == "buy" and j.attempt == "submit"
            try:
                self.trade.room(10 if buy else 2, True)
            except Deferred:
                # Commit completed evidence so the next read need not refresh it again.
                if self.log.changed(before, data, now):
                    written = self.log.append(self.reconciled, data, now)
                    if written and self.cached:
                        self.cached = written.sequence, self.cached[1]
                raise
            self.pending = b
            if j.attempt == "submit":
                name = tag(j.intent, data["attempts"], new=True)
                data["attempts"][name] = dict(terms=_terms(j.intent), books=books, prior=head.sequence,
                    reference=_reference(j.intent, books, now, self.s), reserved=stamp(now))
        if self.log.changed(before, data, now) or j != head:
            j = self.log.append(j, data, now)
            if self.cached and j:
                self.cached = j.sequence, self.cached[1]
        return j

    def _status(self, result, j, data, b, allowed, age, now):
        flat = _flat(result, b, data)
        alarm = result.alarm or data["review"] or None
        if now.time() >= time(15, 45) and (j.attempt or data["review"]):
            alarm = alarm or "pre_close"
        if self.close and now.time() >= self.close and not flat:
            alarm = "close_incident"
        return dict(sequence=j.sequence, state=result.state, reason=result.reason, review=data["review"],
                    alarm=alarm, flat=flat, position=b.position, symbol=b.symbol, attempt=j.attempt,
                    locked=j.locked, ended=j.ended, expensive=data["expensive"], notices=list(data["notices"]),
                    receipts=data.get("receipts", {}), permit=allowed, peer_seconds=age.total_seconds() if age is not None else None,
                    stopped=flat and (j.locked or not allowed), closing=j.closing, calendar=bool(self.close),
                    session_close=self.close and self.close.isoformat(), samples=data["samples"].get(self.role, {}),
                    **summary(j, data, b, now))

    def tick(self):
        right = None
        for _ in range(12):
            try:
                right, status = self._cycle(right)
                if status:
                    break
            except Exception as exc:
                if right and not self.dispatching:
                    self._abandon(right)
                if isinstance(exc, EvidenceError) and str(exc) == "stale_head":
                    right = None
                    continue
                status = self._failed(exc)
                break
        else:
            status = dict(state="review", review="contention", alarm="contention", flat=False)
        return self._publish(status)

    def _failed(self, exc):
        failure = exc.__cause__ or exc
        if isinstance(failure, Deferred):
            age = self._peer_age(self.read(self.peer), self.clock())
            return dict(self.status, peer_seconds=age.total_seconds() if age is not None else None,
                        permit=self._allowed(self.read("permit"), self.clock()))
        cause = str(exc) if isinstance(exc, EvidenceError) else "unavailable"
        if isinstance(failure, Throttled):
            cause = "throttled"
        return dict(state="review", review=cause, alarm=cause, flat=False)

    def _publish(self, status):
        self.status = status
        self.lost |= status.get("alarm") == "lost_supervision"
        status.update(lost_supervision=self.lost, confirmed=self.confirmed and stamp(self.confirmed),
                      missing=self.missing and stamp(self.missing))
        status.update(at=stamp(self.clock()), ready=self.ready and stamp(self.ready), role=self.role,
                      broker_at=self.complete and stamp(self.complete), shadow=self.s.shadow, revision=self.s.revision,
                      token_expires=stamp(self.binding.refreshed_until))
        self.log.store.write_text(self.log.root + "/" + self.role + ".json", json.dumps(status))
        return status

    def run(self, pause=sleep):
        while self.clock().date() == self.day and self.clock().time() < time(16, 10):
            try:
                self.tick()
            except Exception:
                pass  # Publication failures surface as stale progress to the independent monitor.
            # The broker refuses two calls in the same instant, so the backup works between the primary's ticks.
            pause(5 - (self.clock().timestamp() - 2.5 * self.backup) % 5)


def _reference(intent, books, now, settings):
    quote = _quotes(books, now, settings).get(intent.symbol)
    if quote:
        # The middle price, so that the cost limit sees half the spread of each side.
        return (quote.ask_cents + quote.bid_cents) / 2


def primary(settings, binding, store):
    Job(settings, binding, store, backup=False).run()


def exit_only(settings, binding, store):
    Job(settings, binding, store, backup=True).run()
