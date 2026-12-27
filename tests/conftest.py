from __future__ import annotations

import os
import uuid
from collections.abc import Iterator

import pytest
from dotenv import dotenv_values

from filinglens.config import REPO_ROOT, Settings

# dbt loads the repo's .env into os.environ when it is imported (also while test modules are
# collected) and on every run (dbt/cli/main.py: load_dotenv(find_dotenv(usecwd=True))). Drop
# what it adds around each test, or a developer's FILINGLENS_ENV=full leaks into tests that
# expect the defaults. Variables set before pytest started are kept.
_DOTENV_ONLY = set(dotenv_values(REPO_ROOT / ".env")) - set(os.environ)


def _drop_dotenv_vars() -> None:
    for k in _DOTENV_ONLY:
        os.environ.pop(k, None)


@pytest.fixture(autouse=True)
def _no_dotenv_in_environ() -> Iterator[None]:
    _drop_dotenv_vars()
    yield
    _drop_dotenv_vars()


@pytest.fixture
def settings(tmp_path) -> Settings:
    """Settings that ignore the developer's real .env."""
    return Settings(
        _env_file=None,
        config_dir=REPO_ROOT / "config",
        sec_user_agent_name="Test User",
        sec_user_agent_email="test@example.com",
        anthropic_api_key="sk-ant-test-secret",
        database_url="postgresql://u:supersecret@localhost:5434/db",
    )


@pytest.fixture(scope="session")
def pg_url() -> Iterator[str]:
    """A fresh, empty database for the test session (dropped afterwards).

    Needs TEST_DATABASE_URL pointing at a reachable Postgres with pgvector; the database
    name in that URL is replaced by a random one, so nothing existing is touched.
    """
    base = os.environ.get("TEST_DATABASE_URL") or dotenv_values(REPO_ROOT / ".env").get(
        "TEST_DATABASE_URL"
    )
    if not base:
        pytest.skip("TEST_DATABASE_URL not set")
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    params = conninfo_to_dict(base)
    name = f"filinglens_test_{uuid.uuid4().hex[:8]}"
    admin = make_conninfo(**{**params, "dbname": "postgres"})
    try:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    except psycopg.OperationalError as e:
        pytest.skip(f"Postgres not reachable: {e}")
    try:
        yield make_conninfo(**{**params, "dbname": name})
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )
