"""Request-local timings; never retain query documents, credentials, or resource IDs."""

import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from pymongo import monitoring

current = ContextVar("request_performance", default=None)


@dataclass
class Profile:
    seconds: dict = field(default_factory=lambda: defaultdict(float))
    counts: Counter = field(default_factory=Counter)


def record(name, seconds=None, count=1):
    profile = current.get()
    if profile is not None:
        if seconds is not None:
            profile.seconds[name] += seconds
        profile.counts[name] += count


@contextmanager
def section(name):
    started = time.perf_counter()
    try:
        yield
    finally:
        record(name, time.perf_counter() - started)


class DatabaseTimings(monitoring.CommandListener, monitoring.ConnectionPoolListener):
    def started(self, event):
        pass

    def succeeded(self, event):
        record("db", event.duration_micros / 1_000_000)

    def failed(self, event):
        record("db", event.duration_micros / 1_000_000)
        record("db_failures")

    def connection_checked_out(self, event):
        record("pool", event.duration or 0)

    def connection_check_out_failed(self, event):
        record("pool", event.duration or 0)
        record("pool_failures")

    def pool_created(self, event):
        pass

    def pool_ready(self, event):
        pass

    def pool_cleared(self, event):
        pass

    def pool_closed(self, event):
        pass

    def connection_created(self, event):
        pass

    def connection_ready(self, event):
        pass

    def connection_closed(self, event):
        pass

    def connection_check_out_started(self, event):
        pass

    def connection_checked_in(self, event):
        pass
