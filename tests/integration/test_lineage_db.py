"""Lineage events in Postgres: storing, resends, pruning, and the graph from task runs."""

import copy
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

from filinglens import lineage
from filinglens.db.migrate import migrate

pytestmark = pytest.mark.integration

FIXTURE = Path(__file__).parents[1] / "fixtures/openlineage/task_complete.json"
PG = "postgres://postgres:5432"


@pytest.fixture
def conn(pg_url):
    migrate(pg_url)
    with psycopg.connect(pg_url, autocommit=True, row_factory=dict_row) as c:
        c.execute("TRUNCATE ops.lineage_events")
        yield c


def _event(job, event_type, when, inputs=(), outputs=(), run_id=None, dag="d"):
    e = copy.deepcopy(json.loads(FIXTURE.read_text()))
    e["eventType"] = event_type
    e["eventTime"] = when.isoformat()
    e["job"]["name"] = job
    e["run"]["runId"] = run_id or str(uuid.uuid4())
    e["run"]["facets"]["parent"]["job"]["name"] = dag
    e["inputs"] = [{"namespace": PG, "name": f"filinglens.{t}"} for t in inputs]
    e["outputs"] = [{"namespace": PG, "name": f"filinglens.{t}"} for t in outputs]
    return lineage.parse_event(e)


def test_real_event_round_trip_and_resend(conn):
    ev = lineage.parse_event(json.loads(FIXTURE.read_text()))
    assert lineage.save_event(conn, ev) is True
    assert lineage.save_event(conn, ev) is False  # the transport retried: ignored
    row = conn.execute("SELECT * FROM ops.lineage_events").fetchone()
    assert row["job_name"] == "lineage_probe.work"
    assert row["parent_job_name"] == "lineage_probe"
    assert row["outputs"] == [{"namespace": "s3://filinglens", "name": "bronze/probe"}]
    assert row["payload"]["producer"].startswith("https://github.com/apache/airflow")


def test_prune_keeps_recent_events(conn):
    now = datetime.now(UTC)
    lineage.save_event(conn, _event("d.old", "COMPLETE", now - timedelta(days=40)))
    lineage.save_event(conn, _event("d.new", "COMPLETE", now - timedelta(days=1)))
    assert lineage.prune(conn, 30) == 1
    names = [r["job_name"] for r in conn.execute("SELECT job_name FROM ops.lineage_events")]
    assert names == ["d.new"]


def test_graph_from_task_runs(conn):
    now = datetime.now(UTC) - timedelta(hours=3)
    run1, run2 = str(uuid.uuid4()), str(uuid.uuid4())
    stage_io = {"inputs": ["bronze.filing_manifest"], "outputs": ["audit.chunks"]}
    events = [
        # two runs of stage: the first succeeded, the second is still running
        _event("p.stage", "START", now, run_id=run1, **stage_io),
        _event("p.stage", "COMPLETE", now + timedelta(minutes=5), run_id=run1, **stage_io),
        _event("p.stage", "START", now + timedelta(hours=1), run_id=run2, **stage_io),
        # publish failed; its FAIL event carries no datasets, its START did
        _event("p.publish", "START", now, inputs=["audit.chunks"], outputs=["silver.chunks"]),
        _event("p.publish", "FAIL", now + timedelta(minutes=1)),
        # the DAG-level event (no parent) is not a task
        _event("p", "COMPLETE", now, dag=None),
        # outside the window
        _event("old.task", "COMPLETE", now - timedelta(days=60), outputs=["silver.x"]),
    ]
    for ev in events:
        lineage.save_event(conn, ev)

    g = lineage.load_graph(conn, days=30)
    assert set(g.jobs) == {"p.stage", "p.publish"}
    stage, publish = g.jobs["p.stage"], g.jobs["p.publish"]
    assert (stage.state, stage.runs, stage.dag) == ("START", 2, "d")
    assert stage.last_success_at == now + timedelta(minutes=5)
    assert publish.state == "FAIL" and publish.last_success_at is None
    assert publish.inputs == [f"{PG}/filinglens.audit.chunks"]  # from its START event
    assert set(g.datasets) == {
        f"{PG}/filinglens.bronze.filing_manifest",
        f"{PG}/filinglens.audit.chunks",
        f"{PG}/filinglens.silver.chunks",
    }
    up = g.around(f"{PG}/filinglens.silver.chunks")
    assert set(up.jobs) == {"p.stage", "p.publish"}
