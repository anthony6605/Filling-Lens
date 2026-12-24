import threading
import time
from decimal import Decimal

import psycopg
import pytest

from filinglens.config import REPO_ROOT
from filinglens.db.migrate import migrate
from filinglens.edgar.ratelimit import PostgresRateLimiter
from filinglens.llm.budget import BudgetExceededError, ensure_within_budget, month_to_date_spend
from filinglens.llm.pricing import load_llm_config

pytestmark = pytest.mark.integration
CFG = load_llm_config(REPO_ROOT / "config")


def _log_call(conn, cost, *, last_month=False):
    conn.execute(
        "INSERT INTO ops.llm_calls (ts, task, model, prompt_version, cost_usd, status,"
        " request_hash) VALUES (CASE WHEN %s THEN date_trunc('month', now()) - interval '1 day'"
        " ELSE now() END, 'route', 'claude-haiku-5-5', 'route_v1', %s, 'ok', repeat('0', 64))",
        (last_month, cost),
    )


def test_budget_uses_this_months_calls_only(pg_url):
    migrate(pg_url)
    with psycopg.connect(pg_url) as conn:
        conn.execute("DELETE FROM ops.llm_calls")
        _log_call(conn, Decimal("0.60"))
        _log_call(conn, Decimal("0.30"))
        _log_call(conn, Decimal("5.00"), last_month=True)
        assert month_to_date_spend(conn) == Decimal("0.90")

        # Haiku, 100k prompt (standard tier): $0.015 fits in the $0.10 left.
        left = ensure_within_budget(
            conn,
            model="claude-haiku-5-5",
            prompt_tokens=100_000,
            max_output_tokens=10_000,
            budget_usd=1.0,
            config=CFG,
        )
        assert left == Decimal("0.085")

        # Haiku, 200k prompt (long-context tier): $0.125 does not.
        with pytest.raises(BudgetExceededError):
            ensure_within_budget(
                conn,
                model="claude-haiku-5-5",
                prompt_tokens=200_000,
                max_output_tokens=10_000,
                budget_usd=1.0,
                config=CFG,
            )


def test_separate_limiter_instances_share_one_postgres_limit(pg_url):
    """Three limiter objects stand in for three processes: together they stay at 5/s."""
    migrate(pg_url)
    limiters = [PostgresRateLimiter(5, pg_url, name="sec-test") for _ in range(3)]
    stamps, lock = [], threading.Lock()

    def worker(lim):
        for _ in range(4):
            lim.acquire()
            with lock:
                stamps.append(time.monotonic())

    threads = [threading.Thread(target=worker, args=(lim,)) for lim in limiters]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for lim in limiters:
        lim.close()

    stamps.sort()
    assert len(stamps) == 12
    assert stamps[-1] - stamps[0] >= 11 * 0.2 - 0.1
    window = max(sum(1 for u in stamps if t <= u < t + 1.0) for t in stamps)
    assert window <= 6
