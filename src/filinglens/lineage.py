"""Data lineage from OpenLineage events (phase 6, D-054).

Airflow's OpenLineage provider sends a START and a COMPLETE (or FAIL) event for every task and
DAG run to `POST /api/v1/lineage` (app/api.py). Each task declares the tables, bucket prefixes
and SEC endpoints it reads and writes (dags/lineage_datasets.py), so the events carry real
datasets. This module checks an event, stores it in ops.lineage_events, and turns the stored
events into a graph: datasets -> task -> datasets, with each task's latest state.

Dataset names follow the OpenLineage naming spec: a Postgres table is namespace
`postgres://postgres:5432`, name `filinglens.<schema>.<table>`; objects are namespace
`s3://<bucket>`, name `<prefix>`.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import psycopg

EVENT_TYPES = {"START", "RUNNING", "COMPLETE", "ABORT", "FAIL", "OTHER"}
MAX_DATASETS = 200  # per side of one event; more means a malformed or hostile event


@dataclass(frozen=True)
class LineageEvent:
    run_id: str
    event_type: str
    event_time: datetime
    job_namespace: str
    job_name: str
    parent_job_name: str | None
    inputs: list[dict[str, str]]
    outputs: list[dict[str, str]]
    payload: dict[str, Any]


def _text(v: Any, what: str, limit: int = 500) -> str:
    if not isinstance(v, str) or not v.strip() or len(v) > limit:
        raise ValueError(f"{what} must be a non-empty string of at most {limit} characters")
    return v


def _datasets(v: Any, side: str) -> list[dict[str, str]]:
    if v is None:
        return []
    if not isinstance(v, list) or len(v) > MAX_DATASETS:
        raise ValueError(f"{side} must be a list of at most {MAX_DATASETS} datasets")
    out = []
    for d in v:
        if not isinstance(d, dict):
            raise ValueError(f"each of {side} must be an object")
        out.append({"namespace": _text(d.get("namespace"), f"{side}.namespace"),
                    "name": _text(d.get("name"), f"{side}.name")})  # fmt: skip
    return out


def parse_event(payload: Any) -> LineageEvent:
    """Check an OpenLineage RunEvent (the fields we use) or raise ValueError."""
    if not isinstance(payload, dict):
        raise ValueError("an OpenLineage event is a JSON object")
    event_type = payload.get("eventType")
    if event_type not in EVENT_TYPES:
        raise ValueError(f"eventType must be one of {sorted(EVENT_TYPES)}")
    try:
        event_time = datetime.fromisoformat(_text(payload.get("eventTime"), "eventTime", 64))
    except ValueError as e:
        raise ValueError(f"eventTime is not an ISO 8601 time: {e}") from None
    if event_time.tzinfo is None:
        raise ValueError("eventTime needs a time zone")
    run = payload.get("run")
    job = payload.get("job")
    if not isinstance(run, dict) or not isinstance(job, dict):
        raise ValueError("run and job must be objects")
    try:
        run_id = str(uuid.UUID(_text(run.get("runId"), "run.runId", 64)))
    except ValueError:
        raise ValueError("run.runId must be a UUID") from None
    parent = ((run.get("facets") or {}).get("parent") or {}).get("job") or {}
    parent_name = parent.get("name") if isinstance(parent.get("name"), str) else None
    return LineageEvent(
        run_id=run_id,
        event_type=event_type,
        event_time=event_time,
        job_namespace=_text(job.get("namespace"), "job.namespace"),
        job_name=_text(job.get("name"), "job.name"),
        parent_job_name=parent_name,
        inputs=_datasets(payload.get("inputs"), "inputs"),
        outputs=_datasets(payload.get("outputs"), "outputs"),
        payload=payload,
    )


_INSERT = """
INSERT INTO ops.lineage_events (run_id, event_type, event_time, job_namespace, job_name,
                                parent_job_name, inputs, outputs, payload)
VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb)
ON CONFLICT (run_id, job_name, event_type, event_time) DO NOTHING
RETURNING event_id
"""


def save_event(conn: psycopg.Connection, ev: LineageEvent) -> bool:
    """Store an event; a resent copy of the same event is ignored. True if it was new."""
    row = conn.execute(
        _INSERT,
        (ev.run_id, ev.event_type, ev.event_time, ev.job_namespace, ev.job_name,
         ev.parent_job_name, json.dumps(ev.inputs), json.dumps(ev.outputs),
         json.dumps(ev.payload)),
    ).fetchone()  # fmt: skip
    return row is not None


def prune(conn: psycopg.Connection, keep_days: int) -> int:
    """Delete events older than keep_days. Returns the number deleted."""
    cur = conn.execute(
        "DELETE FROM ops.lineage_events WHERE event_time < now() - make_interval(days => %s)",
        (keep_days,),
    )
    return cur.rowcount


# ------------------------------------------------------------------------------------ graph


@dataclass
class Job:
    name: str
    dag: str | None
    state: str  # latest event: START (running), COMPLETE, FAIL, ABORT
    last_event_at: datetime
    last_success_at: datetime | None
    runs: int
    inputs: list[str] = field(default_factory=list)  # dataset ids
    outputs: list[str] = field(default_factory=list)


@dataclass
class Graph:
    jobs: dict[str, Job] = field(default_factory=dict)
    datasets: dict[str, dict[str, str]] = field(default_factory=dict)  # id -> namespace, name

    def edges(self) -> list[tuple[str, str]]:
        """(from, to) pairs: dataset id -> job name for inputs, job name -> dataset id."""
        out = []
        for j in self.jobs.values():
            out += [(d, j.name) for d in j.inputs]
            out += [(j.name, d) for d in j.outputs]
        return out

    def around(self, dataset_id: str) -> Graph:
        """The part of the graph upstream and downstream of one dataset."""
        keep_jobs: set[str] = set()
        for upstream in (True, False):
            visited: set[str] = set()
            frontier, seen = {dataset_id}, {dataset_id}
            while frontier:
                nxt: set[str] = set()
                for j in self.jobs.values():
                    # upstream: the tasks that write the frontier, then what they read
                    feeds, follows = (j.outputs, j.inputs) if upstream else (j.inputs, j.outputs)
                    if j.name not in visited and frontier & set(feeds):
                        visited.add(j.name)
                        nxt |= set(follows) - seen
                seen |= nxt
                frontier = nxt
            keep_jobs |= visited
        sub = Graph(jobs={n: self.jobs[n] for n in sorted(keep_jobs)})
        ids = {dataset_id} | {d for j in sub.jobs.values() for d in j.inputs + j.outputs}
        sub.datasets = {i: self.datasets[i] for i in sorted(ids) if i in self.datasets}
        return sub


def dataset_id(d: dict[str, str]) -> str:
    return f"{d['namespace']}/{d['name']}"


_LATEST = """
SELECT DISTINCT ON (job_name)
       job_name, parent_job_name, event_type, event_time
FROM ops.lineage_events
WHERE event_time >= now() - make_interval(days => %(days)s)
  AND parent_job_name IS NOT NULL            -- task runs; DAG runs are their parents
ORDER BY job_name, event_time DESC, event_id DESC
"""

# The datasets of each task's latest event that declared any (START and COMPLETE carry the
# same ones), so a task that is running or failed still shows what it reads and writes.
_IO = """
SELECT DISTINCT ON (job_name) job_name, inputs, outputs
FROM ops.lineage_events
WHERE event_time >= now() - make_interval(days => %(days)s)
  AND parent_job_name IS NOT NULL
  AND (jsonb_array_length(inputs) > 0 OR jsonb_array_length(outputs) > 0)
ORDER BY job_name, event_time DESC, event_id DESC
"""

_STATS = """
SELECT job_name,
       count(DISTINCT run_id) AS runs,
       max(event_time) FILTER (WHERE event_type = 'COMPLETE') AS last_success_at
FROM ops.lineage_events
WHERE event_time >= now() - make_interval(days => %(days)s) AND parent_job_name IS NOT NULL
GROUP BY job_name
"""


def load_graph(conn: psycopg.Connection, days: int = 30) -> Graph:
    """The lineage graph from task events of the last `days` days."""
    p = {"days": days}
    io = {r["job_name"]: r for r in conn.execute(_IO, p).fetchall()}
    stats = {r["job_name"]: r for r in conn.execute(_STATS, p).fetchall()}
    g = Graph()
    for r in conn.execute(_LATEST, p).fetchall():
        name = r["job_name"]
        ins = io.get(name, {}).get("inputs") or []
        outs = io.get(name, {}).get("outputs") or []
        for d in ins + outs:
            g.datasets.setdefault(dataset_id(d), {"namespace": d["namespace"], "name": d["name"]})
        st = stats.get(name, {})
        g.jobs[name] = Job(
            name=name,
            dag=r["parent_job_name"],
            state=r["event_type"],
            last_event_at=r["event_time"],
            last_success_at=st.get("last_success_at"),
            runs=int(st.get("runs") or 0),
            inputs=sorted({dataset_id(d) for d in ins}),
            outputs=sorted({dataset_id(d) for d in outs}),
        )
    return g


def dataset_label(d: dict[str, str]) -> str:
    """Short label: the schema.table of a Postgres table, the bucket path of objects."""
    ns, name = d["namespace"], d["name"]
    if ns.startswith("postgres://"):
        return name.split(".", 1)[1] if "." in name else name
    if ns.startswith("s3://"):
        return f"{ns.removeprefix('s3://')}/{name}"
    return f"{ns.removeprefix('https://')}/{name}"


def dataset_kind(d: dict[str, str]) -> str:
    ns = d["namespace"]
    if ns.startswith("postgres://"):
        return "table"
    return "objects" if ns.startswith("s3://") else "api"


_STATE_COLORS = {"COMPLETE": "#d9f2e3", "FAIL": "#f8d7da", "ABORT": "#f8d7da", "START": "#fff3cd",
                 "RUNNING": "#fff3cd"}  # fmt: skip
_KIND_SHAPES = {"table": "cylinder", "objects": "folder", "api": "cds"}


def _q(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def to_dot(g: Graph, highlight: str | None = None) -> str:
    """Graphviz DOT, left to right: sources, tasks (colored by their latest state), outputs."""
    lines = [
        "digraph lineage {",
        "  rankdir=LR; nodesep=0.25; ranksep=0.6;",
        '  node [fontname="Helvetica", fontsize=10];',
    ]
    for i, d in g.datasets.items():
        style = ', penwidth=2.5, color="#1f6feb"' if i == highlight else ""
        lines.append(f"  {_q(i)} [label={_q(dataset_label(d))}, "
                     f"shape={_KIND_SHAPES[dataset_kind(d)]}{style}];")  # fmt: skip
    for j in g.jobs.values():
        color = _STATE_COLORS.get(j.state, "#eeeeee")
        lines.append(f'  {_q(j.name)} [shape=box, style="rounded,filled", fillcolor="{color}"];')
    for a, b in g.edges():
        lines.append(f"  {_q(a)} -> {_q(b)};")
    lines.append("}")
    return "\n".join(lines)


def graph_json(g: Graph) -> dict[str, Any]:
    return {
        "jobs": [
            {
                "name": j.name,
                "dag": j.dag,
                "state": j.state,
                "last_event_at": j.last_event_at,
                "last_success_at": j.last_success_at,
                "runs": j.runs,
                "inputs": j.inputs,
                "outputs": j.outputs,
            }
            for j in g.jobs.values()
        ],
        "datasets": [
            {"id": i, **d, "label": dataset_label(d), "kind": dataset_kind(d)}
            for i, d in g.datasets.items()
        ],
        "edges": [{"from": a, "to": b} for a, b in g.edges()],
    }
