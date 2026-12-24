import threading
import time

import pytest

from filinglens.edgar import ratelimit
from filinglens.edgar.ratelimit import MemoryRateLimiter, PostgresRateLimiter


class FakeTime:
    def __init__(self):
        self.now = 100.0
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, s):
        self.sleeps.append(s)


def max_in_window(times, window=1.0):
    times = sorted(times)
    return max(sum(1 for u in times if t <= u < t + window) for t in times)


def test_requests_are_evenly_spaced():
    ft = FakeTime()
    lim = MemoryRateLimiter(5, clock=ft.clock, sleep=ft.sleep)
    waits = [lim.acquire() for _ in range(6)]  # all requested at the same instant
    assert waits == pytest.approx([0, 0.2, 0.4, 0.6, 0.8, 1.0])


def test_idle_time_is_not_banked_as_a_burst():
    ft = FakeTime()
    lim = MemoryRateLimiter(5, clock=ft.clock, sleep=ft.sleep)
    lim.acquire()
    ft.now += 60  # a long pause must not allow a burst afterwards
    assert [lim.acquire() for _ in range(3)] == pytest.approx([0, 0.2, 0.4])


@pytest.mark.parametrize("rate", [0, -1, 5.5, 10])
def test_rate_above_five_or_non_positive_rejected(rate):
    with pytest.raises(ValueError):
        MemoryRateLimiter(rate)
    with pytest.raises(ValueError):
        PostgresRateLimiter(rate, "postgresql://unused")


def test_threads_share_one_limit_in_real_time():
    lim = MemoryRateLimiter(5)
    stamps, lock = [], threading.Lock()

    def worker():
        for _ in range(2):
            lim.acquire()
            with lock:
                stamps.append(time.monotonic())

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(stamps) == 8
    assert max(stamps) - min(stamps) >= 7 * 0.2 - 0.05
    assert max_in_window(stamps) <= 6  # rate + 1 at most: well under the SEC's 10


def test_get_sec_limiter_is_one_shared_instance(monkeypatch):
    from filinglens import config

    monkeypatch.setattr(ratelimit, "_limiter", None)
    monkeypatch.setenv("SEC_RATE_LIMIT_BACKEND", "memory")
    config.get_settings.cache_clear()
    try:
        a = ratelimit.get_sec_limiter()
        b = ratelimit.get_sec_limiter()
        assert a is b
        assert isinstance(a, MemoryRateLimiter)
    finally:
        config.get_settings.cache_clear()
        monkeypatch.setattr(ratelimit, "_limiter", None)
