"""Message Batches: results are priced at the batch rate, logged, and cached for the step."""

from decimal import Decimal

import psycopg
import pytest

from filinglens.config import REPO_ROOT, Settings
from filinglens.db.migrate import migrate
from filinglens.llm import batch
from filinglens.llm.budget import BudgetExceededError
from filinglens.llm.client import LlmClient
from filinglens.llm.pricing import load_llm_config
from tests.fakes import FakeBatchSdk

pytestmark = pytest.mark.integration
CFG = load_llm_config(REPO_ROOT / "config")


@pytest.fixture
def db(pg_url):
    migrate(pg_url)
    with psycopg.connect(pg_url, autocommit=True) as conn:
        conn.execute("TRUNCATE ops.llm_calls, ops.llm_cache, ops.llm_batches CASCADE")
    return pg_url


def client(db, sdk, budget=10.0):
    s = Settings(_env_file=None, database_url=db, llm_monthly_budget_usd=budget)
    return LlmClient(s, CFG, sdk=sdk, database_url=db)


def reqs(llm, n):
    return [
        llm.prepare("extract_risks", messages=[{"role": "user", "content": f"filing {i}"}],
                    system="sys", accession_no=f"acc-{i}")
        for i in range(n)
    ]  # fmt: skip


def test_batch_results_are_cached_and_priced_at_half(db):
    sdk = FakeBatchSdk([f"reply {i}" for i in range(3)], input_tokens=20_000, output_tokens=2_000)
    llm = client(db, sdk)
    requests = reqs(llm, 3)
    out = batch.run_batch(llm, requests + requests[:1], poll_seconds=0, sleep=lambda s: None)
    one = (Decimal(20_000) * Decimal("0.10") + Decimal(2_000) * Decimal("0.50")) / 1_000_000
    assert (out.submitted, out.succeeded, out.failed) == (3, 3, 0)  # duplicate sent once
    assert out.cost_usd == one * 3 / 2
    with psycopg.connect(db) as conn:
        logged = conn.execute(
            "SELECT accession_no, cost_usd, status, batch_id FROM ops.llm_calls ORDER BY 1"
        ).fetchall()
        b = conn.execute("SELECT status, succeeded, cost_usd FROM ops.llm_batches").fetchone()
    assert [r[0] for r in logged] == ["acc-0", "acc-1", "acc-2"]
    assert {(r[1], r[2], r[3]) for r in logged} == {(one / 2, "ok", "msgbatch_001")}
    assert b == ("collected", 3, one * 3 / 2)

    # the ordinary call now finds the reply in the cache: no API call, no cost
    r = llm.complete("extract_risks", messages=requests[1].messages, system="sys")
    assert r.cache_hit and r.text == "reply 1" and r.cost_usd == 0
    # and a second batch run sends nothing
    again = batch.run_batch(llm, requests, poll_seconds=0, sleep=lambda s: None)
    assert (again.submitted, again.cached) == (0, 3) and len(sdk.batches) == 1


def test_failed_and_cut_off_results_are_not_cached(db):
    sdk = FakeBatchSdk(["ok 0", "cut 2"], fail=[1], stop_reasons={2: "max_tokens"})
    llm = client(db, sdk)
    requests = reqs(llm, 3)
    out = batch.run_batch(llm, requests, poll_seconds=0, sleep=lambda s: None)
    assert (out.succeeded, out.failed) == (1, 2)
    assert out.errors == {"errored": 1, "truncated": 1}
    with psycopg.connect(db) as conn:
        cached = conn.execute("SELECT response_text FROM ops.llm_cache").fetchall()
        statuses = conn.execute("SELECT status FROM ops.llm_calls ORDER BY call_id").fetchall()
    assert cached == [("ok 0",)]
    assert [s[0] for s in statuses] == ["ok", "error", "truncated"]


def test_chunks_and_budget(db):
    sdk = FakeBatchSdk([f"r{i}" for i in range(5)])
    llm = client(db, sdk)
    out = batch.run_batch(llm, reqs(llm, 5), chunk_size=2, poll_seconds=0, sleep=lambda s: None)
    assert out.batch_ids == ["msgbatch_001", "msgbatch_002", "msgbatch_003"]
    assert out.succeeded == 5
    poor = client(db, FakeBatchSdk([]), budget=0.0001)
    with pytest.raises(BudgetExceededError):
        batch.run_batch(poor, reqs(poor, 50)[5:], poll_seconds=0, sleep=lambda s: None)


def test_collect_after_restart_uses_custom_ids(db):
    sdk = FakeBatchSdk(["late reply"])
    llm = client(db, sdk)
    req = reqs(llm, 1)[0]
    bid = batch.submit(llm, [req])
    batch.wait(llm, bid, poll_seconds=0, sleep=lambda s: None)
    out = batch.collect(llm, bid)  # no request map, as after a restart
    assert out.succeeded == 1
    assert llm.complete("extract_risks", messages=req.messages, system="sys").cache_hit
    with psycopg.connect(db) as conn:
        logged = conn.execute(
            "SELECT task, accession_no FROM ops.llm_calls WHERE batch_id = %s", (bid,)
        ).fetchall()
    assert logged == [("extract_risks", "acc-0")]  # haiku serves 3 tasks: no guessing
