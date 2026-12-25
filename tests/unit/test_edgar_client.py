from datetime import UTC, datetime, timedelta

import httpx
import pytest

from filinglens.edgar.client import EdgarClient, SecHttpError, cache_key


class FakeStore:
    def __init__(self):
        self.objects: dict[str, tuple[bytes, dict]] = {}

    def head(self, key):
        return self.objects[key][1] if key in self.objects else None

    def get(self, key):
        return self.objects[key][0]

    def put(self, key, data, *, content_type="", metadata=None):
        self.objects[key] = (data, metadata or {})


class CountingLimiter:
    def __init__(self):
        self.calls = 0

    def acquire(self):
        self.calls += 1
        return 0.0


def make_client(settings, handler, **kw):
    limiter, store = CountingLimiter(), FakeStore()
    http = httpx.Client(transport=httpx.MockTransport(handler))
    c = EdgarClient(settings, limiter=limiter, store=store, http=http, **kw)
    return c, limiter, store


URL = "https://www.sec.gov/Archives/edgar/data/320193/000032019326000026/aapl.htm"


def test_sends_sec_user_agent(settings):
    seen = {}

    def handler(req):
        seen["ua"] = req.headers["User-Agent"]
        return httpx.Response(200, content=b"<html/>")

    c, _, _ = make_client(settings, handler)
    c.fetch(URL)
    assert seen["ua"] == "FilingLens Test User test@example.com"


def test_retries_429_and_503_and_every_attempt_takes_a_limiter_slot(settings, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)  # tenacity backoff
    statuses = iter([429, 503, 200])

    def handler(req):
        return httpx.Response(next(statuses), content=b"ok", headers={"Retry-After": "0"})

    c, limiter, _ = make_client(settings, handler)
    assert c.fetch(URL).data == b"ok"
    assert limiter.calls == 3
    assert c.network_requests == 3


def test_gives_up_after_max_attempts(settings, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    c, limiter, _ = make_client(settings, lambda r: httpx.Response(503), max_attempts=3)
    with pytest.raises(SecHttpError):
        c.fetch(URL)
    assert limiter.calls == 3


def test_404_is_not_retried(settings):
    c, limiter, _ = make_client(settings, lambda r: httpx.Response(404))
    with pytest.raises(SecHttpError, match="404"):
        c.fetch(URL)
    assert limiter.calls == 1


def test_archive_documents_are_never_downloaded_twice(settings):
    c, limiter, store = make_client(settings, lambda r: httpx.Response(200, content=b"doc"))
    first = c.fetch(URL)
    second = c.fetch(URL)
    assert (first.from_cache, second.from_cache) == (False, True)
    assert second.data == b"doc"
    assert limiter.calls == 1
    assert cache_key(URL) in store.objects


def test_custom_key_stores_at_bronze_path(settings):
    c, _, store = make_client(settings, lambda r: httpx.Response(200, content=b"doc"))
    c.fetch(URL, key="bronze/filings/x/y/aapl.htm")
    assert "bronze/filings/x/y/aapl.htm" in store.objects


def test_ttl_expiry_refetches(settings):
    url = "https://data.sec.gov/submissions/CIK0000320193.json"
    c, limiter, store = make_client(settings, lambda r: httpx.Response(200, content=b"{}"))
    c.fetch(url, ttl=timedelta(minutes=55))
    c.fetch(url, ttl=timedelta(minutes=55))
    assert limiter.calls == 1
    data, meta = store.objects[cache_key(url)]
    old = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    store.objects[cache_key(url)] = (data, {**meta, "fetched-at": old})
    c.fetch(url, ttl=timedelta(minutes=55))
    assert limiter.calls == 2


def test_refuses_non_sec_hosts(settings):
    c, limiter, _ = make_client(settings, lambda r: httpx.Response(200))
    with pytest.raises(ValueError, match="only talks to the SEC"):
        c.fetch("https://example.com/x")
    assert limiter.calls == 0
