"""Postgres connection helpers (psycopg 3)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row

from filinglens.config import get_settings


@contextmanager
def connect(
    database_url: str | None = None, *, autocommit: bool = False
) -> Iterator[psycopg.Connection]:
    """Open a connection; commits on success, rolls back on error."""
    url = database_url or get_settings().database_url
    with psycopg.connect(url, autocommit=autocommit, row_factory=dict_row) as conn:
        yield conn
