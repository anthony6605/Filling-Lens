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

## D-022: The fiscal calendar is built from reported periods, in Python (phase 2)
`ref.fiscal_calendar` comes from each company's own XBRL facts: the end of the latest
full-year period in every 10-K is a fiscal-year end, the end of the latest quarter in every
10-Q a quarter end. This handles 52/53-week years (Apple, J&J) without rules per company.
The table is built by `filinglens.pipeline.xbrl` (unit-testable, one place for the fiscal-year
rule) rather than in dbt, and dbt reads it as a source. Dates outside the reported calendar
fall back to the nominal `fiscalYearEnd` from the submissions API, with a week of slack.
Facts get `fiscal_period` FY or Q1-Q4 only when their period matches a reported one;
year-to-date and other lengths keep the fiscal year with `fiscal_period = NULL`.

## D-023: Company facts are reloaded in full per company (phase 2)
The company-facts JSON holds a company's entire XBRL history, so each refresh replaces that
company's calendar and facts in one transaction (delete, then COPY), after deduplicating in
Python. Simpler than upserts and still idempotent; about 3 seconds for the 10 dev companies
(145,000 facts after dedupe). One bronze copy is kept per company per day.

## D-024: Metric definitions and their limits (phase 2)
- Margins are fractions of **total** revenue. Walmart reports margins on net sales, so its
  gross margin in FilingLens (24.0%) differs from its own "gross profit rate" (24.2%).
- Gross profit is the reported `GrossProfit`, else net sales minus cost of sales (Amazon,
  Alphabet, Meta, Walmart). Net sales come from `sales_revenue` in the concept map, which puts
  `RevenueFromContractWithCustomerExcludingAssessedTax` before `Revenues`; this reproduces
  Walmart's own gross profit figure.
- Metrics a company doesn't report stay NULL rather than being approximated: operating
  income for J&J (since 2014), JPMorgan and ExxonMobil, gross profit for banks.
- Year-over-year changes come from the gold table. The change across a window of 3 or more
  years is a subtraction in `copilot/numbers.py` (code, not the LLM).

## D-025: The semantic layer defines the metric names; the API queries gold directly (phase 2)
The MetricFlow semantic model (dbt 1.12's spec, on `gold.fct_financials_annual`) defines
revenue, gross_profit, operating_income, net_income, gross_margin, operating_margin,
net_margin and revenue_growth_yoy. The router may only choose those names, but the API runs
fixed parameterized SQL on `gold.fct_financials` instead of calling MetricFlow at request time
(no extra service, no query compilation per question). An integration test runs `mf query`
and checks it returns the same numbers as gold, and a unit test checks the router's metric
list equals the semantic layer's. The time dimension is January 1 of the fiscal year's name,
since period-end dates can't serve (J&J's FY2022 and FY2023 both end in calendar 2023).

## D-026: ref.company is a dbt snapshot of silver.companies (phase 2)
Check strategy on ticker, name, SIC, fiscal year end, role and successor, with hard deletes
invalidated; `valid_from`/`valid_to` via `snapshot_meta_column_names`, and a view adds
`is_current`. History starts with the first snapshot: the SEC's `formerNames` are kept in
`silver.companies.former_names` but not back-filled into SCD2 rows. The snapshot runs with
every `dbt build` (daily, in `xbrl_refresh`).

## D-027: Router details (phase 2)
`claude-haiku-5-5` with structured output, effort low and thinking disabled (allowed at
effort high or below), about $0.0002 per question. The JSON schema lists the known tickers,
metric names and 10-K items as enums, so the reply always parses and can't invent a company
or metric. Two fields beyond the plan: `last_n_years` ("over the last 3 fiscal years"; the
router can't know which year is latest) and `items`. Item filters are hints: if fewer than 6
chunks match, search tops up from all items. If the router fails (API error, refusal,
truncation, bad JSON), the phase-1 rule-based scope and the text route take over; a budget
refusal is not swallowed. Fact ids carry the ticker (`f:MSFT:revenue:FY2026`, not the plan's
`f:revenue:FY2026`) so multi-company answers stay unambiguous.

## D-028: The guard matches numbers by value and precision (phase 2)
A number in the answer passes if it matches a fact cited in its sentence (or anywhere in the
answer) within half of its last written digit: "$331.8 billion" and "$332 billion" match
331,839,000,000; "46.8%" matches 46.78%; "116 basis points" matches 1.16 points. A percent
never matches a percentage-point change. Text numbers still have to appear word for word in a
cited chunk. Dates ("year ended June 30, 2026") and bare years are labels, not facts: the
first e2e run had 9 retries, all from the model restating fiscal period dates.

## D-029: dbt runs in-process, schemas named exactly (phase 2)
`filinglens dbt <args>` runs dbtRunner with the connection derived from `DATABASE_URL`
(password in a `DBT_ENV_SECRET_` variable, which dbt scrubs from logs) and anonymous usage
stats off. `generate_schema_name` returns the configured schema as is (`gold`, `ref`) instead
of dbt's `<target>_<custom>`: there is one database per environment. Staging and the metric
picker are ephemeral, so the only dbt objects are in `gold` and `ref`. Write-Audit-Publish
(building into `audit` first) arrives in phase 3; until then `xbrl_refresh` runs `dbt build`
straight into gold and fails the task if any test fails.
