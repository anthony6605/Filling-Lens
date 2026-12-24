"""One shared rate limiter for every request to sec.gov and data.sec.gov.

The SEC allows 10 requests/second; we stay at 5 or less (`SEC_HARD_MAX_RATE`). Requests are
spaced evenly: each `acquire()` reserves the next free slot, `1/rate` seconds after the
previous one, and sleeps until it. Even spacing means no bursts. Allowing for sleep jitter,
a 1-second window holds at most rate + 1 requests, so 6 at rate 5: well under 10.

Backends:
- `PostgresRateLimiter` (default): slots live in `ops.rate_limits`, so all processes share
  one limit (parallel Airflow tasks, the CLI, other containers). Slot times come from the
  database clock, so client clocks don't matter.
- `MemoryRateLimiter`: one process only. Used in tests and when no database is wanted.

Use `get_sec_limiter()`: it returns one limiter per process. The EDGAR client calls it for
every request, retries included.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import timedelta
from typing import Protocol

import psycopg

SEC_HARD_MAX_RATE = 5.0


class RateLimiter(Protocol):
    def acquire(self) -> float:
        """Block until the caller may send one request. Returns seconds waited."""
        ...


def _check_rate(rate: float) -> float:
    if not 0 < rate <= SEC_HARD_MAX_RATE:
        raise ValueError(f"SEC rate must be in (0, {SEC_HARD_MAX_RATE}] requests/second")
    return rate


class MemoryRateLimiter:
    def __init__(
        self,
        rate: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.interval = 1.0 / _check_rate(rate)
        self._clock = clock
        self._sleep = sleep
        self._next_slot: float | None = None
        self._lock = threading.Lock()

    def acquire(self) -> float:
        with self._lock:
            now = self._clock()
            slot = now if self._next_slot is None else max(self._next_slot, now)
            self._next_slot = slot + self.interval
        wait = slot - now
        if wait > 0:
            self._sleep(wait)
        return max(wait, 0.0)


_RESERVE_SQL = """
INSERT INTO ops.rate_limits AS r (name, next_slot)
VALUES (%(name)s, clock_timestamp() + %(interval)s)
ON CONFLICT (name) DO UPDATE
    SET next_slot = greatest(r.next_slot, clock_timestamp()) + %(interval)s
RETURNING extract(epoch FROM (r.next_slot - %(interval)s - clock_timestamp()))::float8 AS wait
"""


class PostgresRateLimiter:
    def __init__(
        self,
        rate: float,
        database_url: str,
        *,
        name: str = "sec",
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.interval = 1.0 / _check_rate(rate)
        self.name = name
        self._database_url = database_url
        self._sleep = sleep
        self._conn: psycopg.Connection | None = None
        self._lock = threading.Lock()

    def _reserve(self) -> float:
        if self._conn is None or self._conn.closed:
            self._conn = psycopg.connect(self._database_url, autocommit=True)
        params = {"name": self.name, "interval": timedelta(seconds=self.interval)}
        row = self._conn.execute(_RESERVE_SQL, params).fetchone()
        return float(row[0]) if row else 0.0

    def acquire(self) -> float:
        with self._lock:  # one connection per limiter; the DB row lock orders processes
            try:
                wait = self._reserve()
            except psycopg.OperationalError:
                self._conn = None  # reconnect once, then let errors surface
                wait = self._reserve()
        if wait > 0:
            self._sleep(wait)
        return max(wait, 0.0)

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


_limiter: RateLimiter | None = None
_limiter_lock = threading.Lock()


def get_sec_limiter() -> RateLimiter:
    """The process-wide SEC limiter, built from settings on first use."""
    global _limiter
    with _limiter_lock:
        if _limiter is None:
            from filinglens.config import get_settings

            s = get_settings()
            if s.sec_rate_limit_backend == "postgres":
                _limiter = PostgresRateLimiter(s.sec_max_requests_per_second, s.database_url)
            else:
                _limiter = MemoryRateLimiter(s.sec_max_requests_per_second)
        return _limiter
