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

## D-009: Answers and change reports use `claude-sonnet-5-6` (owner, before phase 1)
The plan named `claude-sonnet-5-5`. The owner chose `claude-sonnet-5-6` (same $2 / $10 per
million tokens, confirmed on the pricing page on 2026-12-25). Routing, extraction and judging
stay on `claude-haiku-5-5`.

## D-010: Haiku 5.5's two price tiers (owner, before phase 1)
Haiku 5.5 costs $0.10 / $0.50 per million input / output tokens for prompts up to 100,000
tokens, and $0.50 / $2.50 above that. Per the pricing page: the prompt length counts uncached
input plus cache writes plus cache reads; a prompt of exactly 100,000 is still the lower tier;
a request over the threshold pays the higher prices for the whole request, output included;
the 50% batch discount applies on top of either tier. `llm/pricing.py` implements this, and
the budget check prices the worst case of the next call (full prompt + `max_tokens`) at the
tier its prompt falls in. Cache-write and cache-read prices are in `config/llm.yaml` too.

## D-011: One SEC rate limiter shared through Postgres, capped at 5 requests/second (before phase 1)
Airflow's LocalExecutor runs tasks in parallel processes, so an in-process limiter would let
two tasks together exceed the limit. `edgar/ratelimit.py` reserves evenly spaced slots in
`ops.rate_limits` with one atomic `INSERT ... ON CONFLICT DO UPDATE`, using the database
clock. Every process and container therefore shares one limit. Settings reject rates above
5/s (the SEC allows 10). Even spacing plus sleep jitter allows at most rate + 1 = 6 requests in
any 1-second window. Retries also go through the limiter. A memory backend exists for tests.

## D-012: `make` no longer reads `.env` (before phase 1)
`-include .env` made `make` parse `.env` as makefile syntax, which breaks on some values.
Docker Compose and the Python settings read `.env` themselves; the test fixture reads
`TEST_DATABASE_URL` from the environment or from `.env` via python-dotenv.

## D-013: Pipeline steps live in `src/filinglens/pipeline/` (phase 1)
Not in the plan's layout. `pipeline/ingest.py` holds the idempotent steps (sync companies,
list, download, process) that both the Airflow DAGs and the `filinglens ingest` CLI call, so
DAG files stay thin and the steps are testable without Airflow.

## D-014: A ticker can have predecessor CIKs (phase 1)
In 2026 ExxonMobil Holdings Corp (CIK 2115436) became the XOM registrant. It has not filed a
10-K yet; Exxon Mobil Corp's 10-Ks remain under CIK 34088. `config/companies*.yaml` lists
`predecessor_ciks`, `silver.companies` keeps one row per filer CIK (`role` = current or
predecessor, `successor_cik`), and search filters on every CIK of a ticker. Phase 2's
`ref.company` SCD2 snapshot is built from `silver.companies`.

## D-015: No LLM router and no reranker in phase 1 (phase 1)
Phase 1 is text-only, so company and year come from request parameters or plain matching of
tickers, registered names and `config/company_aliases.yaml`, defaulting to the latest parsed
10-K. The LLM router arrives in phase 2. Search fetches 20 candidates per company and keeps
the top 6 by cosine similarity; the cross-encoder reranker stays off until the eval set is
big enough to show whether it helps (retrieval item recall@6 is already 15/15).

## D-016: The phase-1 guard checks numbers against the cited chunks (phase 1)
Before SQL numbers exist (phase 2), the no-made-up-numbers rule is enforced on text answers:
every number in a sentence must appear in a chunk cited in that sentence. Labels such as
"Item 1A", "Form 10-K" and "FY2025" are ignored. One retry with the errors listed; a second
failure returns the answer with `verified: false`.

## D-017: Refusal fallbacks not enabled for Sonnet 5.6 (phase 1)
Questions about public filings are unlikely to hit safety classifiers, and server-side
fallback support for `claude-sonnet-5-6` is not documented in the references used. The
client checks `stop_reason == "refusal"`, logs status `refused`, never caches it, and the
copilot returns "The request was declined."

## D-018: LLM responses are cached in `ops.llm_cache` (phase 1)
Keyed by sha256 of (task, prompt version, model, system prompt, messages, max_tokens,
effort). A cache hit is logged in `ops.llm_calls` with `status = cache_hit` and cost 0. Only
successful (`end_turn`) responses are cached. The budget check uses a conservative prompt
estimate (3 characters per token) plus `max_tokens`, instead of an extra count_tokens call.

## D-019: CPU-only PyTorch on Linux, model baked into the images (phase 1)
`[tool.uv.sources]` pulls torch from the PyTorch CPU index on Linux, so CI and the images do
not download CUDA. The bge-small model is downloaded at image build time (`HF_HOME`,
`HF_HUB_OFFLINE=1` at run time): containers start without network access to Hugging Face.

## D-020: Embedded text carries a context header (phase 1)
Each chunk is embedded as "<company> (<ticker>) 10-K FY<year>, Item <n> <title>" plus its text;
the stored chunk text has no header. Similar wording across companies and sections then
ranks less often above the right chunk.

## D-021: Cross-referenced 10-K items use a title fallback (phase 1)
JPMorgan and ExxonMobil put "Item 7" in a cross-reference index and print the MD&A elsewhere
under its own running title. When a required item is shorter than 2,000 characters, the
splitter takes the longest span from a "Management's discussion and analysis" title line to
the next end marker ("Management's report on internal control", auditor's report or
income statement). Sections record `method = heading | fallback`.
