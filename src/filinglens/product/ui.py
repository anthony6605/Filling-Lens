"""Dashboard helpers: the API client and text formatting. No Streamlit imports, so they can
be unit tested; in the package because `streamlit run` doesn't put the repo root on sys.path.
"""

from __future__ import annotations

import os
import re
from typing import Any

import httpx

DEFAULT_API_URL = "http://localhost:8020"

# Citation refs in answers and reports: [c:123], [f:MSFT:operating_margin:FY2026],
# [r:3, p:5], [s:1].
_GROUP_RE = re.compile(r"\[((?:[a-z]:[\w.:-]+)(?:\s*,\s*[a-z]:[\w.:-]+)*)\]")


class ApiError(RuntimeError):
    def __init__(self, status: int, detail: str):
        super().__init__(f"API {status}: {detail}")
        self.status = status
        self.detail = detail


class Api:
    """Thin client for the FilingLens API; the dashboard never reads the database itself."""

    def __init__(self, base_url: str | None = None, transport: httpx.BaseTransport | None = None):
        self.base_url = (base_url or os.environ.get("API_URL") or DEFAULT_API_URL).rstrip("/")
        self._client = httpx.Client(base_url=self.base_url, timeout=120, transport=transport)

    def _send(self, method: str, path: str, **kw) -> Any:
        r = self._client.request(method, path, **kw)
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail", r.text)
            except ValueError:
                detail = r.text
            raise ApiError(r.status_code, str(detail))
        return r.json()

    def get(self, path: str, **params) -> Any:
        return self._send("GET", path, params={k: v for k, v in params.items() if v is not None})

    def post(self, path: str, body: dict[str, Any]) -> Any:
        return self._send("POST", path, json=body)


def linkify(text: str, urls: dict[str, str | None]) -> str:
    """Turn citation refs into Markdown links: "[r:3, p:5]" -> "\\[[r:3](url), [p:5](url)\\]".
    Refs without a URL stay as plain text."""

    def one(ref: str) -> str:
        url = urls.get(ref)
        return f"[{ref}]({url})" if url else ref

    def group(m: re.Match) -> str:
        refs = [r.strip() for r in m.group(1).split(",")]
        return "\\[" + ", ".join(one(r) for r in refs) + "\\]"

    return _GROUP_RE.sub(group, text)


def usd(v: float | None) -> str:
    if v is None:
        return "n/a"
    a = abs(v)
    for div, suffix in ((1e12, "T"), (1e9, "B"), (1e6, "M")):
        if a >= div:
            return f"{'-' if v < 0 else ''}${a / div:,.1f}{suffix}"
    return f"${v:,.0f}"


def pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v:.1f}%"


def pp(v: float | None) -> str | None:
    return None if v is None else f"{v:+.1f} pp"


def growth(v: float | None) -> str | None:
    return None if v is None else f"{v:+.1f}%"


def cut(text: str | None, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"
