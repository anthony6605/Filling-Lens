# Decisions log

Choices that differ from, or fill gaps in, the build plan. Newest at the bottom.

## D-001: Version pins live in `uv.lock`, ranges in `pyproject.toml` (phase 0)
The plan says "pin versions in `pyproject.toml`". Direct dependencies use compatible-release
ranges (`>=X.Y.Z,<next`) and the committed `uv.lock` pins every package exactly; CI and the
Docker images install with `uv sync --frozen`. Exact `==` pins in `pyproject.toml` would make
adding dbt and MetricFlow later much harder to resolve, without making builds more
reproducible than the lock file already does.

## D-002: Airflow runs with LocalExecutor, not Celery (phase 0)
The official Airflow 3.4.1 compose file uses CeleryExecutor plus Redis and Flower. Our load
(about 10–50 companies, hourly polling) fits easily in LocalExecutor, and the laptop also runs
other stacks in 8 GB of Docker memory. Services: `airflow-apiserver`, `airflow-scheduler`,
`airflow-dag-processor`, plus the one-shot `airflow-init`. No triggerer until a DAG needs
deferrable operators. Airflow's metadata DB is a separate `airflow` database in the same
Postgres instance.

## D-003: FilingLens code runs in its own virtualenv inside the Airflow image (phase 0)
Airflow pins many packages through its constraints file (pydantic, fastapi, sqlalchemy...).
Installing FilingLens into Airflow's environment would tie our versions to Airflow's. Instead
the Airflow image builds `/opt/filinglens/venv` from `uv.lock`, and DAG tasks call FilingLens
through `@task.external_python(python=FILINGLENS_PYTHON)`. DAG files themselves only import
`airflow.sdk`.

## D-004: Local auth in the Airflow UI is off by default (phase 0)
`AIRFLOW__CORE__SIMPLE_AUTH_MANAGER_ALL_ADMINS=true` so the local UI needs no login. It is
controlled by `AIRFLOW_ALL_ADMINS` in `.env`; set it to `false` for any shared deployment.

## D-005: Host ports differ from the defaults (phase 0)
RiskCoin already uses 5433, 8081, 8501, 9000 and 9001 on this machine. FilingLens uses
Postgres 5434, RustFS 9020/9021, Airflow 8082, API 8020, UI 8502. All can be changed in `.env`.

## D-006: Simple SQL migrations instead of Alembic (phase 0)
Schema changes are numbered `.sql` files under `src/filinglens/db/migrations/`, applied by a
~60-line migrator that records checksums in `ops.schema_migrations` and refuses edited files.
There is no ORM in this project, so Alembic's model autogeneration would add nothing.
dbt owns `gold.*` and the `ref.company` snapshot; migrations own everything else.

## D-007: Extra columns beyond the plan's data model (phase 0)
- `bronze.filing_manifest`: `listed_at`, `updated_at` for debugging the pipeline.
- `silver.chunks`: `accession_no` (to check that cited chunks belong to the right filing).
- `silver.financial_facts`: `form`, `loaded_at`.
- `ops.llm_calls`: `error`.
- `ops.feedback`: surrogate `feedback_id`, so one answer can get more than one rating.
- `ops.pipeline_runs`: `run_id`, `run_key`, timestamps, `detail` (jsonb).

## D-008: Dev company list (phase 0)
`config/companies.dev.yaml`: AAPL, MSFT, NVDA, AMZN, GOOGL, META, JPM, JNJ, XOM, WMT. Chosen to
cover different fiscal year ends (Sep, Jun, Jan, Dec) and a bank (JPM) whose income statement
lacks "gross profit". The owner may change it. The 50-company list is built from a current
source in a later phase and shown to the owner before any backfill.
