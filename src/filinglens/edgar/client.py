"""The only HTTP client for sec.gov and data.sec.gov.

Every request:
- sends the User-Agent "FilingLens <name> <email>" the SEC requires,
- waits for a slot from the one shared rate limiter (retries included),
- retries 429 / 5xx and connection errors with exponential backoff (honours Retry-After),
- goes through a download cache in object storage, so nothing is downloaded twice.

Cache policy (`cache/sec/<host>/<path>` in the bucket):
- Filing documents under /Archives/ never change: cached forever.
- Submissions JSON changes when a company files: re-fetched after `ttl` (default 55 minutes,
  so hourly polling sees new filings).
- company_tickers.json: 24 hours.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import httpx
from tenacity import (
    RetryCallState,
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

from filinglens.config import Settings, get_settings
from filinglens.edgar.ratelimit import RateLimiter, get_sec_limiter
from filinglens.storage.object_store import ObjectStore

log = logging.getLogger(__name__)

SEC_HOSTS = {"www.sec.gov", "data.sec.gov"}
FOREVER: timedelta | None = None
SUBMISSIONS_TTL = timedelta(minutes=55)
TICKERS_TTL = timedelta(hours=24)
_RETRY_STATUS = {429, 500, 502, 503, 504}


class SecHttpError(RuntimeError):
    def __init__(self, url: str, status: int):
        super().__init__(f"SEC returned HTTP {status} for {url}")
        self.url = url
        self.status = status


class _Retryable(Exception):
    def __init__(self, url: str, status: int | None, retry_after: float | None = None):
        super().__init__(f"retryable response {status} for {url}")
        self.url = url
        self.status = status
        self.retry_after = retry_after


@dataclass(frozen=True)
class Fetched:
    url: str
    data: bytes
    from_cache: bool
    fetched_at: datetime

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()

    def json(self) -> Any:
        return json.loads(self.data)


def _wait(state: RetryCallState) -> float:
    exc = state.outcome.exception() if state.outcome else None
    base = wait_exponential_jitter(initial=1, max=30)(state)
    if isinstance(exc, _Retryable) and exc.retry_after:
        return max(base, min(exc.retry_after, 60.0))
    return base


def _is_retryable(exc: BaseException) -> bool:
    return isinstance(exc, _Retryable | httpx.TransportError)


def cache_key(url: str) -> str:
    u = urlparse(url)
    path = u.path.lstrip("/")
    return f"cache/sec/{u.netloc}/{path}" + (f"?{u.query}" if u.query else "")


class EdgarClient:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        limiter: RateLimiter | None = None,
        store: ObjectStore | None = None,
        http: httpx.Client | None = None,
        max_attempts: int = 6,
    ) -> None:
        self.settings = settings or get_settings()
        self.limiter = limiter or get_sec_limiter()
        self.store = store if store is not None else ObjectStore(self.settings)
        self.http = http or httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0))
        self.http.headers.update(
            {"User-Agent": self.settings.sec_user_agent, "Accept-Encoding": "gzip, deflate"}
        )
        self.network_requests = 0  # attempts that went to the SEC (for tests and logs)
        self._get = retry(
            retry=retry_if_exception(_is_retryable),
            wait=_wait,
            stop=stop_after_attempt(max_attempts),
            reraise=True,
        )(self._get_once)

    def _get_once(self, url: str) -> bytes:
        self.limiter.acquire()  # every attempt, retries included, takes a slot
        self.network_requests += 1
        r = self.http.get(url)
        if r.status_code in _RETRY_STATUS:
            ra = r.headers.get("Retry-After")
            retry_after = float(ra) if ra and ra.isdigit() else None
            log.warning("SEC %s for %s, backing off", r.status_code, url)
            raise _Retryable(url, r.status_code, retry_after)
        if r.status_code != 200:
            raise SecHttpError(url, r.status_code)
        return r.content

    def fetch(
        self, url: str, *, ttl: timedelta | None = FOREVER, key: str | None = None
    ) -> Fetched:
        """GET a SEC URL through the cache. `key` stores the response at a chosen object key
        (e.g. the bronze path of a filing) instead of under cache/sec/."""
        host = urlparse(url).netloc
        if host not in SEC_HOSTS:
            raise ValueError(f"EdgarClient only talks to the SEC, not {host!r}")
        key = key or cache_key(url)
        meta = self.store.head(key)
        if meta is not None and "fetched-at" in meta:
            fetched_at = datetime.fromisoformat(meta["fetched-at"])
            if ttl is None or datetime.now(UTC) - fetched_at < ttl:
                return Fetched(url, self.store.get(key), True, fetched_at)
        t0 = time.monotonic()
        try:
            data = self._get(url)
        except _Retryable as e:
            raise SecHttpError(url, e.status or 0) from e
        now = datetime.now(UTC)
        self.store.put(key, data, metadata={"fetched-at": now.isoformat(), "source-url": url})
        log.info("fetched %s (%d bytes, %.2fs)", url, len(data), time.monotonic() - t0)
        return Fetched(url, data, False, now)

    def close(self) -> None:
        self.http.close()
