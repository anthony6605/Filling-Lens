from decimal import Decimal

import psycopg
import pytest

from filinglens.config import REPO_ROOT, Settings
from filinglens.db.migrate import migrate
from filinglens.llm.budget import BudgetExceededError
from filinglens.llm.client import LlmClient
from filinglens.llm.pricing import load_llm_config
from tests.fakes import FakeSdk

ANSWER_PROMPT = load_llm_config().tasks["answer"].prompt_version

pytestmark = pytest.mark.integration
CFG = load_llm_config(REPO_ROOT / "config")
MSG = [{"role": "user", "content": "hello"}]


@pytest.fixture
def db(pg_url):
    migrate(pg_url)
    with psycopg.connect(pg_url, autocommit=True) as conn:
        conn.execute("TRUNCATE ops.llm_calls, ops.llm_cache")
    return pg_url


def client(db, sdk, budget=10.0):
    s = Settings(_env_file=None, database_url=db, llm_monthly_budget_usd=budget)
    return LlmClient(s, CFG, sdk=sdk, database_url=db)


def rows(db):
    with psycopg.connect(db) as conn:
        return conn.execute(
            "SELECT task, model, prompt_version, input_tokens, output_tokens, cost_usd, status,"
            " cache_hit FROM ops.llm_calls ORDER BY call_id"
        ).fetchall()


def test_call_logs_cost_and_uses_task_config(db):
    sdk = FakeSdk(["hi there"], input_tokens=3000, output_tokens=500)
    r = client(db, sdk).complete("answer", messages=MSG, system="sys")
    assert r.text == "hi there"  # thinking blocks ignored
    req = sdk.requests[0]
    assert req["model"] == "claude-sonnet-5-6"
    assert req["output_config"] == {"effort": "low"}
    assert req["max_tokens"] == 4000
    assert "temperature" not in req
    expected = (Decimal(3000) * 2 + Decimal(500) * 10) / 1_000_000
    assert r.cost_usd == expected
    assert rows(db) == [
        ("answer", "claude-sonnet-5-6", ANSWER_PROMPT, 3000, 500, expected, "ok", False)
    ]


def test_identical_request_is_served_from_cache(db):
    sdk = FakeSdk(["first"])
    c = client(db, sdk)
    c.complete("answer", messages=MSG, system="sys")
    again = c.complete("answer", messages=MSG, system="sys")
    assert again.cache_hit and again.text == "first" and again.cost_usd == 0
    assert len(sdk.requests) == 1
    assert [r[6] for r in rows(db)] == ["ok", "cache_hit"]


def test_over_budget_refuses_without_calling_the_api(db):
    sdk = FakeSdk(["never"])
    with pytest.raises(BudgetExceededError):
        client(db, sdk, budget=0.0).complete("answer", messages=MSG, system="sys")
    assert sdk.requests == []
    assert rows(db)[0][6] == "refused_budget"


def test_refusal_is_logged_and_not_cached(db):
    sdk = FakeSdk(["", ""], stop_reason="refusal")
    c = client(db, sdk)
    assert c.complete("answer", messages=MSG, system="sys").stop_reason == "refusal"
    c.complete("answer", messages=MSG, system="sys")
    assert len(sdk.requests) == 2
    assert [r[6] for r in rows(db)] == ["refused", "refused"]


def test_api_error_is_logged_and_raised(db):
    class Boom(FakeSdk):
        def _create(self, **params):
            raise ConnectionError("down")

    sdk = Boom([])
    sdk.messages.create = sdk._create
    with pytest.raises(ConnectionError):
        client(db, sdk).complete("answer", messages=MSG, system="sys")
    assert rows(db)[0][6] == "error"
