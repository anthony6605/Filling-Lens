"""filinglens.lineage (event checks, graph, DOT) and the API's lineage endpoints."""

import copy
import json
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import app.api as api
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from filinglens import lineage
from filinglens.config import Settings

FIXTURE = Path(__file__).parents[1] / "fixtures/openlineage/task_complete.json"


@pytest.fixture
def event() -> dict:
    """A COMPLETE event as Airflow's OpenLineage provider 2.21.2 sent it (a probe task)."""
    return json.loads(FIXTURE.read_text())


def test_parse_a_real_provider_event(event):
    ev = lineage.parse_event(event)
    assert ev.event_type == "COMPLETE"
    assert ev.job_namespace == "filinglens"
    assert ev.job_name == "lineage_probe.work"
    assert ev.parent_job_name == "lineage_probe"
    assert ev.inputs == [
        {"namespace": "postgres://postgres:5432", "name": "filinglens.silver.companies"}
    ]
    assert ev.outputs == [{"namespace": "s3://filinglens", "name": "bronze/probe"}]
    assert ev.event_time.tzinfo is not None


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda e: e.update(eventType="DONE"), "eventType"),
        (lambda e: e.update(eventTime="yesterday"), "eventTime"),
        (lambda e: e.update(eventTime="2026-12-27T10:00:00"), "time zone"),
        (lambda e: e["run"].update(runId="not-a-uuid"), "UUID"),
        (lambda e: e["job"].update(name=""), "job.name"),
        (lambda e: e.update(inputs={"namespace": "x"}), "inputs"),
        (lambda e: e.update(outputs=[{"namespace": "x"}]), "outputs.name"),
        (lambda e: e.update(outputs=[{"namespace": "x", "name": "y"}] * 201), "at most 200"),
    ],
)
def test_parse_rejects_malformed_events(event, change, message):
    bad = copy.deepcopy(event)
    change(bad)
    with pytest.raises(ValueError, match=message):
        lineage.parse_event(bad)


def test_parse_rejects_non_objects():
    with pytest.raises(ValueError):
        lineage.parse_event(["not", "an", "event"])


def _job(name, inputs, outputs, state="COMPLETE"):
    t = datetime(2026, 12, 27, tzinfo=UTC)
    return lineage.Job(name, name.split(".")[0], state, t, t, 1, inputs, outputs)


PG = "postgres://postgres:5432/filinglens."


@pytest.fixture
def graph() -> lineage.Graph:
    jobs = [
        _job("poll.list", ["https://data.sec.gov/submissions"], [PG + "bronze.filing_manifest"]),
        _job("process.stage", [PG + "bronze.filing_manifest"], [PG + "audit.chunks"]),
        _job("process.publish", [PG + "audit.chunks"], [PG + "silver.chunks"], state="FAIL"),
        _job("xbrl.load", ["https://data.sec.gov/companyfacts"], [PG + "silver.facts"]),
    ]
    g = lineage.Graph(jobs={j.name: j for j in jobs})
    for j in jobs:
        for d in j.inputs + j.outputs:
            scheme, rest = d.split("://", 1)
            host, name = rest.split("/", 1)
            g.datasets[d] = {"namespace": f"{scheme}://{host}", "name": name}
    return g


def test_around_follows_both_directions_and_leaves_the_rest(graph):
    sub = graph.around(PG + "audit.chunks")
    assert set(sub.jobs) == {"poll.list", "process.stage", "process.publish"}
    assert PG + "silver.facts" not in sub.datasets
    assert ("process.stage", PG + "audit.chunks") in sub.edges()
    assert set(graph.around(PG + "silver.facts").jobs) == {"xbrl.load"}


def test_dot_colors_failed_tasks_and_highlights(graph):
    dot = lineage.to_dot(graph, highlight=PG + "silver.chunks")
    assert dot.startswith("digraph lineage {") and dot.endswith("}")
    assert '"process.publish" [shape=box, style="rounded,filled", fillcolor="#f8d7da"]' in dot
    assert "penwidth=2.5" in dot
    assert f'"{PG}audit.chunks" -> "process.publish";' in dot


def test_labels_and_kinds():
    t = {"namespace": "postgres://postgres:5432", "name": "filinglens.silver.chunks"}
    o = {"namespace": "s3://filinglens", "name": "bronze/filings"}
    a = {"namespace": "https://data.sec.gov", "name": "submissions"}
    assert [lineage.dataset_label(d) for d in (t, o, a)] == [
        "silver.chunks", "filinglens/bronze/filings", "data.sec.gov/submissions"
    ]  # fmt: skip
    assert [lineage.dataset_kind(d) for d in (t, o, a)] == ["table", "objects", "api"]


def test_dot_escapes_quotes():
    g = lineage.Graph(jobs={'a"b': _job('a"b', [], [])})
    assert '"a\\"b"' in lineage.to_dot(g)


# ------------------------------------------------------------------------------- API


@pytest.fixture
def receiver(monkeypatch):
    saved = []

    @contextmanager
    def fake_connect(**_):
        yield object()

    monkeypatch.setattr(api, "connect", fake_connect)
    monkeypatch.setattr(api.lineage, "save_event", lambda _c, ev: saved.append(ev) or True)
    monkeypatch.setattr(api.lineage, "prune", lambda _c, _d: 0)
    monkeypatch.setattr(
        api, "get_settings", lambda: Settings(_env_file=None, lineage_api_key=SecretStr("k3y"))
    )
    return TestClient(api.app), saved


def test_receiver_stores_an_event_with_the_key(receiver, event):
    client, saved = receiver
    r = client.post("/api/v1/lineage", json=event, headers={"Authorization": "Bearer k3y"})
    assert r.status_code == 201
    assert r.json() == {"stored": True, "job": "lineage_probe.work", "eventType": "COMPLETE"}
    assert saved[0].outputs[0]["name"] == "bronze/probe"


@pytest.mark.parametrize("auth", [None, "Bearer wrong", "k3y", "Basic k3y"])
def test_receiver_rejects_a_missing_or_wrong_key(receiver, event, auth):
    client, saved = receiver
    headers = {"Authorization": auth} if auth else {}
    assert client.post("/api/v1/lineage", json=event, headers=headers).status_code == 401
    assert saved == []


def test_receiver_is_off_without_a_configured_key(receiver, event, monkeypatch):
    client, _ = receiver
    monkeypatch.setattr(api, "get_settings", lambda: Settings(_env_file=None))
    r = client.post("/api/v1/lineage", json=event, headers={"Authorization": "Bearer "})
    assert r.status_code == 503


def test_receiver_rejects_bad_and_huge_bodies(receiver, event):
    client, saved = receiver
    h = {"Authorization": "Bearer k3y", "Content-Type": "application/json"}
    assert client.post("/api/v1/lineage", content=b"{not json", headers=h).status_code == 400
    bad = {**event, "eventType": "DONE"}
    assert client.post("/api/v1/lineage", json=bad, headers=h).status_code == 400
    huge = b'{"x": "' + b"a" * 1_000_001 + b'"}'
    assert client.post("/api/v1/lineage", content=huge, headers=h).status_code == 413
    assert saved == []


def test_lineage_graph_endpoint(monkeypatch, graph):
    @contextmanager
    def fake_connect(**_):
        yield object()

    monkeypatch.setattr(api, "connect", fake_connect)
    monkeypatch.setattr(api.lineage, "load_graph", lambda _c, _d: graph)
    client = TestClient(api.app)
    full = client.get("/lineage").json()
    assert len(full["jobs"]) == 4 and len(full["edges"]) == 8
    sub = client.get("/lineage", params={"dataset": PG + "silver.facts"}).json()
    assert [j["name"] for j in sub["jobs"]] == ["xbrl.load"]
    dot = client.get("/lineage", params={"format": "dot"}).json()["dot"]
    assert dot.startswith("digraph")
    assert client.get("/lineage", params={"dataset": "nope"}).status_code == 404
