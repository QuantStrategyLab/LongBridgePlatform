"""Single-threaded SDK call budgets. Never retry a write."""

from collections import deque
from time import monotonic, sleep


class Deferred(Exception):
    """Leave time for the next heartbeat instead of waiting for quota."""


class Throttled(Exception):
    pass


class Calls:
    def __init__(self, context, *, quotes=False, clock=monotonic, pause=sleep):
        self.context, self.clock, self.pause = context, clock, pause
        self.times = deque()
        # Split both quotas between the two independent synchronous jobs.
        self.period, self.spacing = (1, .201) if quotes else (30, .021)
        self.priority = False
        self.pages = {}
        self.as_of = None

    def room(self, count, priority=False):
        # A sale can follow eight reads and needs two calls to send and five to reconcile.
        limit = {False: 8, "backlog": 12, True: 14, "sale": 15}[priority]
        now = self.clock()
        while self.times and now - self.times[0] >= self.period:
            self.times.popleft()
        if len(self.times) + count > limit:
            wait = self.times[count - limit - 1] + self.period - now
            if wait > .5:
                raise Deferred
            self.pause(wait + .001)
            self.room(count, priority)

    def page(self, method, *args, **kwargs):
        # Only closed history and terminal detail survive quota deferral.
        key = method, args, tuple(kwargs.items())
        if key not in self.pages:
            self.pages[key] = getattr(self, method)(*args, **kwargs)
        return self.pages[key]

    def __getattr__(self, name):
        method = getattr(self.context, name)

        def call(*args, **kwargs):
            if self.times:
                self.pause(max(0, self.times[-1] + self.spacing - self.clock()))
            self.room(1, self.priority)
            self.times.append(self.clock())
            try:
                return method(*args, **kwargs)
            except Exception as exc:
                msg = str(exc).lower()
                if getattr(exc, "code", None) == 429 or any(
                    s in msg for s in ("429", "throttl", "too many", "rate limit", "frequency")
                ):
                    raise Throttled from None
                raise
        return call
