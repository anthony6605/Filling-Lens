"""dags/lineage_datasets.py: every task declares its datasets, and every declared table exists.

The DAG files need Airflow, which isn't in this environment, so they are read with `ast`."""

import ast
import importlib.util
import re

import pytest
import yaml

from filinglens.config import REPO_ROOT

DAGS = REPO_ROOT / "dags"
TRANSFORM = REPO_ROOT / "transform"


@pytest.fixture(scope="module")
def ld():
    spec = importlib.util.spec_from_file_location("lineage_datasets", DAGS / "lineage_datasets.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _tasks_in_dag_files() -> dict[str, ast.Call | None]:
    """'<dag>.<task>' -> the task's @task.external_python(...) call."""
    out: dict[str, ast.Call | None] = {}
    for f in sorted(DAGS.glob("filinglens_*.py")):
        tree = ast.parse(f.read_text())
        for dag_fn in [n for n in tree.body if isinstance(n, ast.FunctionDef)]:
            if not any("dag" in ast.unparse(d) for d in dag_fn.decorator_list):
                continue
            for fn in [n for n in dag_fn.body if isinstance(n, ast.FunctionDef)]:
                for d in fn.decorator_list:
                    if "task.external_python" in ast.unparse(d):
                        out[f"{dag_fn.name}.{fn.name}"] = d if isinstance(d, ast.Call) else None
    return out


def test_every_task_declares_its_own_datasets(ld):
    tasks = _tasks_in_dag_files()
    assert len(tasks) >= 12
    for key, call in tasks.items():
        if key in ld.NO_DATASETS:
            continue
        assert key in ld.TASKS, f"{key}: add it to TASKS or NO_DATASETS"
        spread = [k.value for k in call.keywords if k.arg is None]  # **io(...)
        assert len(spread) == 1, f"{key}: use **io({key!r}, ...)"
        io_call = spread[0]
        assert ast.unparse(io_call.func) == "io"
        assert ast.literal_eval(io_call.args[0]) == key, f"{key} passes another task's key"
        named = {k.arg for k in call.keywords}
        assert not named & {"inlets", "outlets"}, f"{key}: put Assets in io(), not outlets="
    assert set(ld.TASKS) | ld.NO_DATASETS == set(tasks), "TASKS names a task that doesn't exist"


def _migration_tables() -> set[str]:
    migrations = REPO_ROOT / "src/filinglens/db/migrations"
    sql = "\n".join(p.read_text() for p in migrations.glob("*.sql"))
    return set(re.findall(r"CREATE TABLE (?:IF NOT EXISTS )?([a-z]+\.[a-z_]+)", sql, re.I))


def test_every_table_exists(ld):
    known = _migration_tables() | set(ld.DBT_RELATIONS)
    for key, (inputs, outputs) in ld.TASKS.items():
        for ns, name in inputs + outputs:
            if ns.startswith("postgres://"):
                assert ns == ld.PG_NAMESPACE
                db, qualified = name.split(".", 1)
                assert db == "filinglens"
                assert qualified in known, f"{key}: no table {qualified}"
            elif ns.startswith("s3://"):
                assert name in {"bronze/filings", "bronze/xbrl", "cache/sec"}, (key, name)
            else:
                assert ns in {"https://data.sec.gov", "https://www.sec.gov"}, (key, ns)


def test_dbt_lists_match_the_dbt_project(ld):
    sources = yaml.safe_load((TRANSFORM / "models/sources.yml").read_text())["sources"]
    assert sorted(ld.DBT_SOURCES) == sorted(
        f"{s.get('schema', s['name'])}.{t['name']}" for s in sources for t in s["tables"]
    )
    models = {f"gold.{p.stem}" for p in (TRANSFORM / "models/marts").glob("*.sql")}
    models |= {f"ref.{p.stem}" for p in (TRANSFORM / "models/ref").glob("*.sql")}
    models |= {f"ref.{p.stem}" for p in (TRANSFORM / "seeds").glob("*.csv")}
    for f in (TRANSFORM / "snapshots").glob("*.yml"):
        models |= {f"ref.{s['name']}" for s in yaml.safe_load(f.read_text())["snapshots"]}
    # staging models are ephemeral: never a relation
    assert sorted(ld.DBT_RELATIONS) == sorted(models)


def test_io_puts_assets_first_and_keeps_names(ld, monkeypatch):
    monkeypatch.setattr(ld, "_dataset", lambda ref: ref)  # openlineage isn't installed here
    asset = object()
    got = ld.io("filings_process.audit_publish", asset)
    assert got["outlets"][0] is asset
    assert ("postgres://postgres:5432", "filinglens.silver.chunks") in got["outlets"]
    assert ("postgres://postgres:5432", "filinglens.audit.chunks") in got["inlets"]


def test_bucket_follows_s3_bucket(ld, monkeypatch):
    monkeypatch.setenv("S3_BUCKET", "filinglens-123-us-east-1")
    assert ld.objects("bronze/xbrl") == ("s3://filinglens-123-us-east-1", "bronze/xbrl")


def test_helper_module_is_not_parsed_as_a_dag_file():
    assert "lineage_datasets.py" in (DAGS / ".airflowignore").read_text().split()
