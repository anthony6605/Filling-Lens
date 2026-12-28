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
picker are ephemeral, so the only dbt objects are in `gold` and `ref`. In phase 2,
`xbrl_refresh` ran `dbt build` straight into gold; phase 3 replaced that with
Write-Audit-Publish (D-031), where the `audit` target builds everything into `audit` first.

## D-030: Write-Audit-Publish for filings: audit tables, copy on publish (phase 3)
Parsed sections, chunks (with embeddings) and extracted risk factors are written to
`audit.filing_sections`, `audit.chunks` and `audit.risk_factors` (filing status `staged`).
`filinglens.pipeline.wap` checks them in code and, for a filing that passes, copies its rows
into silver in one transaction (deleting its earlier published rows first). The plan says
"swap the published views"; for silver we copy instead of swapping views because the unit is
one filing, not the whole table, and the copy is a single short transaction (readers see the
old filing or the new one). Audit rows take their ids from the silver sequences, so a chunk
keeps its id when published and risk factors can cite chunk ids before publication. The audit
tables have no CHECK constraints so bad rows can land there and be reported; silver keeps its
constraints. A blocked filing keeps its staged rows for inspection and is marked `failed`
with the reasons; ops.pipeline_runs records the run as `blocked`. The section rule (items 1A
and 7 with at least 2,000 characters) moved from parsing to the audit, so every publishing
rule is in one place.

## D-031: dbt Write-Audit-Publish moves the tested relations (phase 3)
`filinglens wap` (DAG `dbt_wap`): `dbt snapshot`, then `dbt build --target audit`, which
builds every model and seed into the `audit` schema (generate_schema_name) and runs every
test there; if all pass, each relation is moved into `gold`/`ref` with `ALTER ... SET SCHEMA`
after dropping the old one, all in one transaction. Moving is instant and publishes exactly
the rows that were tested (re-running the models against silver could pick up newer data).
The snapshot is not part of the audit build: its SCD2 history lives in `ref.company_snapshot`
and is append-only. A generic `max_shrink` test fails any model that would lose more than 20%
of its rows versus the published copy. The drop uses no CASCADE, so an unexpected dependent
view makes the publish fail rather than silently disappear. `xbrl_refresh` no longer runs dbt
itself; it emits `facts_loaded`, and `dbt_wap` runs on `changes_published | facts_loaded`.

## D-032: Risk extraction details (phase 3)
Haiku 5.5 with structured outputs, thinking disabled (a reading task: thinking adds output
tokens without improving it), effort medium, max_tokens 16,000 (a 60-risk reply runs past 6K
tokens). The prompt numbers chunks 1..n within the filing instead of using database ids, so
re-parsing an unchanged filing produces the same request and hits the LLM cache (plan 9.1:
"never re-extract an unchanged filing"). Item 1A above 160,000 characters is sent in parts
(META's is 200K); a reply cut off by max_tokens is retried on the two halves. A reply that
fails validation is retried once with the errors; over-long titles (headings copied from the
filing that run to several sentences) are cut at a word boundary by code instead of costing a
retry. The extractor copies the filing's own headings as titles, which the change detector
relies on. First run: 30 filings, 989 risk factors, 34 calls, $0.153 ($0.005 per filing).

## D-033: Risk matching: headings first, then embeddings, then a text check (phase 3)
The plan's single embedding-similarity threshold did not separate well on real data: with
bge-small, the same risk under the same heading scored 0.88-0.90 (the LLM summaries differ from
year to year) while unrelated risks of the same company reached 0.81-0.83. Tuned on the 20 real
10-K pairs of the dev companies (662 current-year risks):
1. same heading (word similarity of titles >= 0.85, numbers masked): `unchanged` (516 risks);
2. the rest by embedding similarity of "title. summary" >= 0.87: `rewritten`. Of the 146
   leftovers, pairs at >= 0.93 were all the same risk reworded (mostly JPMorgan changing "can"
   to "could"); 0.87-0.93 were mostly right; 0.84-0.87 mixed; below 0.84 mostly wrong;
3. text check: 23 of 66 "new" and 24 of 55 "removed" risks had headings that appear word for
   word in the other year's Item 1A: the extractor had split the section differently that
   year. Those are relabelled `unchanged`. Headings under 30 characters are not checked.
A 7-question eval of known new risks (verified by plain text search: in the new Item 1A,
absent from the previous one) is detected 7/7.

## D-034: Change reports: local ids, guard, write-audit-publish (phase 3)
Sonnet 5.6 gets only the detector's output: section counts (`s:`), new/removed/reworded risks
(`r:`), up to 24 changed paragraphs taken round-robin across items 1A, 7, 3, 1 and 7A, longest
first, cut at 700 characters (`p:`), and the number moves as the copilot's facts (`f:`). The
guard (generalized from the copilot's) checks that every cited id exists and every number
matches a cited fact or appears in the cited text; one retry, then the report is blocked (kept
in `audit.change_reports`, not published). Retrying a blocked report bypasses the LLM cache,
which would otherwise return the rejected reply. Reports are written for each company's latest
10-K by default (`--all` for every pair). The revenue-growth change is a subtraction in code
with its own fact id (`f:NVDA:revenue_growth_change:FY2025-FY2026`). First run: 10 reports,
11 calls (one retry), $0.391.

## D-035: Change detection details (phase 3)
Paragraphs are the lines of a section (html_to_text puts each block on its own line); lines
under 80 characters (headings, labels) are not compared on their own. Numbers are masked before
comparing, so the yearly roll-forward of dates and amounts is not reported as a change. A
sequence alignment pairs identical paragraphs in order; leftovers are paired best-first by
word-level similarity, which also catches moved paragraphs (>= 0.90 unchanged, 0.50-0.90
rewritten). Pairs are consecutive published 10-Ks per ticker (a predecessor CIK's filings count
for its successor). Re-publishing either filing deletes the comparison (foreign keys cascade),
and bumping `detector_version` in config/changes.yaml recomputes all of them.

## D-036: The dashboard reads everything through the API (phase 4)
The Streamlit app calls the FastAPI service (`API_URL`, `http://api:8020` in compose) for
every number and text it shows; it has no database connection. One code path serves the API,
the dashboard and any other client, and the dashboard can only show what the API would. Its
helpers (API client, citation links, formatting) live in `filinglens.product.ui` rather than
`app/`, because `streamlit run app/dashboard.py` puts `app/` (not the repo root) on
`sys.path`. The dashboard is tested headless with `streamlit.testing` against API responses
recorded from the dev database (`tests/fixtures/api`).

## D-037: Company snapshot: published data in gold, live fields from the API (phase 4)
The plan puts latest numbers, last filing dates and open alerts in `mart_company_snapshot`.
dbt only runs after a 10-K is published or XBRL is refreshed, so 8-K/10-Q filing dates and
alerts in a gold table would go stale between runs. The mart holds what only the pipeline
changes (latest annual numbers, latest risk profile, latest compared 10-K); `GET /companies`
adds the newest filing date per form from `bronze.filing_manifest` and the alerts sent for
filings in the last 30 days from `ops.alerts`, at request time. Alerts have no open/closed
state (there are no user accounts), so "open alerts" became "alerts in the last 30 days".

## D-038: Alert rules (phase 4)
- No LLM: 8-K alerts list the filing's item codes (we keep 8-K metadata only); 10-K alerts
  reuse the published what-changed report, which already passed the guard.
- Only filings filed in the last `max_age_days` (3) can alert, so the first run, or a backfill
  of 50 companies, doesn't email one alert per old filing.
- A new 10-K's alert waits up to `report_wait_hours` (24) after it is listed for its
  what-changed report, then goes out without it. Forms we don't download (10-Q until
  phase 5) don't wait.
- One alert per accession number (UNIQUE in `ops.alerts`). The row is written before the
  email is sent; a failed send is retried on later runs up to `max_attempts` (3). If the
  process dies between sending and marking the row sent, the next run sends it again: at
  least once, never silently dropped.
- 8-K/A amendments with a watched item alert too (labelled "amendment"); a predecessor CIK's
  filing alerts under its successor's ticker.
- `filinglens alerts test` sends the newest real 8-K with a watched item, marked `[TEST]`, and
  does not record it, so it never blocks the real alert.

## D-039: API details beyond the plan (phase 4)
- Two extra read endpoints: `GET /changes` (filings with a comparison, newest first: the
  dashboard's list) and `GET /alerts`.
- `GET /companies/{ticker}/financials?period=annual|quarterly`.
- Margins and growth are returned in percent (`*_pct`) and margin changes in percentage
  points (`*_change_pp`); gold stores ratios. Each value carries its XBRL concept and the
  filing it came from.
- `GET /companies/{ticker}/risks` also returns each risk factor's change status versus the
  previous 10-K, links to its evidence chunks, and the risks removed since the prior 10-K.
- `POST /feedback` returns 201, and 404 for an unknown `answer_id`.

## D-040: 10-Qs (phase 5)
- The last `quarterly_reports` (3) 10-Qs of each company are downloaded, split, chunked,
  embedded and published through the same Write-Audit-Publish as 10-Ks.
- 10-Q items are keyed by part: `I-1` (financial statements), `I-2` (MD&A), `I-3`, `I-4`,
  `II-1`, `II-1A` (risk factors), etc. Labels read "Part II, Item 1A". A 10-K's "Item 7" and a
  10-Q's "Item 2" are different items in different parts, so they don't share a key.
- Only `I-2` (MD&A) is required for a 10-Q to publish. Many 10-Qs have no Part II Item 1A, or
  say "no material changes" and refer back to the 10-K (Johnson & Johnson, Exxon Mobil), so
  that item is optional.
- 10-Qs are not sent to risk extraction (`extract_risk_forms: [10-K]`): a quarterly Item 1A is
  a list of updates to the 10-K's, not a full list, so counting or diffing it against the
  10-K would be wrong. That keeps 10-Qs free to load.
- The fiscal quarter comes from `ref.fiscal_calendar` when the XBRL facts have it, and otherwise
  from the report date and the company's fiscal year end (`fiscal_quarter_for`).
- Search filters on accession number (`pick_filings` chooses the filings first, from the
  question's forms, years and quarters), so a question about "the latest 10-Q" can't pull a
  chunk from a 10-K of the same year. A 10-K item in a 10-Q question is mapped to its 10-Q
  item (Item 7 → I-2, Item 1A → II-1A, ...).

## D-041: Section parser: titles shorter than 3 characters are not headings (phase 5)
Found while adding 10-Qs: a page header such as "Item 1A" with no title after it was taken
for a heading and started a new section in the wrong place. A heading now needs a title of 3+
characters. This also fixed Microsoft's 10-Ks, whose Item 9A was not found before. The
real-filing tests (7 10-Ks, 6 10-Qs) pin the expected items.

## D-042: Batch API backfill fills the LLM cache (phase 5)
- `filinglens batch extract|explain` builds the same requests the normal step would send
  (`PreparedRequest`, same prompt version and hash), drops those already in `ops.llm_cache`,
  sends the rest as one Message Batch, and stores each successful reply in the cache. The
  normal step then runs and reads every reply from the cache, so extraction, the guard and
  Write-Audit-Publish are unchanged and there is one code path to test.
- Only the first request of each filing can be batched: a long Item 1A split into parts, or a
  retry after the guard blocks a report, depends on the previous reply, so those go live in
  the normal step. In practice almost every request is a first request.
- Every batch and its requests are recorded (`ops.llm_batches`, `ops.llm_batch_requests`), so
  `filinglens batch collect <id>` can store the results after a crash or restart. Batched
  calls are logged in `ops.llm_calls` at the batch price (half) with their `batch_id`.
- Truncated (`max_tokens`) and errored replies are not cached; the normal step sends them live.
- The worst case (every reply at `max_tokens`) is checked against the monthly budget before
  submitting, and anything over $2 needs `--yes` (the owner's rule).

## D-043: Quarterly numbers and risk counts in the numbers route (phase 5)
- Questions naming a quarter (Q1-Q3) get quarterly facts from `gold.fct_financials` with
  `fiscal_period = Qn`; growth is "vs the same quarter a year earlier". Q4 is not a 10-Q and
  is not offered.
- `risk_count`, `new_risk_count` and `removed_risk_count` are metrics read from
  `gold.fct_risk_profile`, cited as facts like any SQL number, so the LLM never counts.

## D-044: "What changed" questions use the published report (phase 5)
When the router sets `what_changed`, Ask adds the latest published comparison of each company
(counts, new/removed risk titles, number moves, the report) as cited `change` sources, and the
guard accepts them. The detection stays in code (design rule 3).

## D-045: CI eval gate on a fixture corpus (phase 5)
- CI can't download filings or call Claude, so the retrieval evals run on a saved slice of the
  dev database (`tests/fixtures/evals/corpus.json.gz`, 3.8 MB): the sections, chunks and
  financials the eval questions need, embeddings stored as float16. Loading it into a fresh
  database reproduces the local scores exactly.
- The job fails if any of scope accuracy, item recall@6, fact recall@6 or number accuracy drops
  more than 5 points below `evals/baseline.json`.
- After changing questions or the corpus: `python -m evals.corpus dump`, then
  `python -m evals.run_evals retrieval --save-baseline`, and commit both.

## D-046: Nightly evals (phase 5)
`evals_nightly` (06:30 UTC, paused when created) runs the free evals and the gate, then the full
end-to-end run only if its estimate fits `EVALS_NIGHTLY_MAX_USD` (default $2) and the monthly
budget. It writes `evals/reports/<date>.md` and fails if the gate fails.

## D-047: One company list per environment (phase 5)
`FILINGLENS_ENV=dev` (default) reads `config/companies.dev.yaml` (10 companies); `full` reads
`config/companies.yaml` (50). The full list is the 50 largest S&P 500 companies by market cap
at the 2026-12-24 close (historyofmarket.com); each CIK is resolved from `company_tickers.json`,
and all 50 file 10-Ks, so none was skipped.

## D-048: Risk summaries: the prompt asks for 40 words, the check allows 50 (phase 5)
In the 50-company backfill, two 10-Ks (RTX FY2023, Arista FY2025) were blocked because one
summary had 41 words, even after the retry. The limit is there to keep summaries short, not
to block a filing over a word, so the validator (and the audit) now allows up to 50 words
while the prompt still asks for at most 40.

## D-049: Revenue must be at least gross profit and operating income (phase 5)
Some old XBRL facts carry a wrong value under the preferred concept: P&G's `Revenues` for
FY2013-14 ($29.2B vs $80.1B of net sales) and GE's quarterly `Revenues` in 2015 (~$2.7B vs
~$25B). `int_financial_metrics` still picks revenue by concept priority, but a candidate smaller
than the period's gross profit (reported, or net sales minus cost of sales) or operating income
ranks after those that pass. If none pass, `assert_financials_sane` still fails and nothing
publishes. Found by that test, which blocked the first gold build after the backfill.

## D-050: Filings whose items are labelled only in a cross-reference index (phase 5)
GE and Intel don't put "Item 1A" / "Item 7" headings in the body; a "Form 10-K cross-reference
index" at the end maps items to pages or to their own headings. When a required item is still
shorter than `min_section_chars` after the usual fallback:
1. if the index gives page ranges and the text keeps page footers ("22 2025 FORM 10-K"), the
   section is cut by page (GE 10-Ks and 10-Qs);
2. otherwise the running-title fallback searches the whole text instead of only after the
   item's (index) heading, skipping table-of-contents entries, and a section ends where another
   required section starts (Intel's MD&A is followed by its risk factors).
Both count as `method = 'fallback'`. Wells Fargo and IBM, which incorporate MD&A (and for Wells
Fargo, risk factors) from the annual report filed as Exhibit 13, are handled by D-052.

## D-051: Exhibit 13 (annual report incorporated by reference) is not supported yet (phase 5; superseded by D-052)
Wells Fargo's 10-K incorporates its risk factors and MD&A ("Financial Review") from the annual
report filed as Exhibit 13, and IBM's incorporates its MD&A ("pages 6 through 38 of IBM's 2025
Annual Report"). We download only the primary document, so both fail the audit (Item 7, and for
Wells Fargo Item 1A, under `min_section_chars`) and stay unpublished; Wells Fargo's 10-Qs
likewise. Their XBRL numbers are loaded, so number questions about them work. Supporting them
means downloading the exhibit from the filing index and resolving each "incorporated by
reference" sentence (a quoted heading, or a page range) to the exhibit's text; it is left as
follow-up work rather than a per-company patch. 48 of the 50 companies have their 10-Ks loaded.

## D-052: Items incorporated by reference are filled from the text they name (phase 5)
Supersedes D-051. Wells Fargo's and IBM's 10-Ks keep MD&A (and Wells Fargo its risk factors) in
the annual report filed as Exhibit 13, and Wells Fargo's 10-Q Item 2 only lists its Financial
Review's subsection titles.
- **Download**: after a filing's primary document, its index page
  (`<accession>-index.htm`, one request, cached for good) is read once
  (`exhibits_checked_at`); its EX-13 documents (any `EX-13.n`) are saved next to the primary
  document and listed in `bronze.filing_manifest.exhibit_docs`. A failed filing that gains an
  exhibit is queued for staging again. `filinglens ingest exhibits` does this for filings
  downloaded earlier; the first run read 300 indexes (108 s) and found 6 filings with an EX-13
  (Wells Fargo's and IBM's three 10-Ks each).
- **Parse** (`filinglens.parse.references`): a searchable or required item shorter than
  `min_section_chars` is a pointer if it is a list of titles, or a short text (at most 600
  characters) that incorporates or refers to captions in quotes or pages. A pointer that names an
  "Annual Report to Shareholders/Stockholders" or Exhibit 13 is resolved in the exhibit; one
  within the filing only for the items the splitter would otherwise guess by running title (1A
  and 7; I-2 and II-1A), so "Item 3: see Note 12" in other companies' filings stays as filed.
  Captions ("Financial Review – Risk Factors") are whole-line headings, parent first; of the
  lines that match, the one followed by the most text wins, so table-of-contents entries lose.
  A span ends at the next heading that is another item's title (the Financial Review ends where
  "Risk Factors" begins), a caption another item cites on its own, or, for a subsection, the
  entry after it in the table of contents. Pages come from page-number lines that count up one
  at a time (kept by `html_to_text(keep_page_numbers=True)`); whether a number heads or ends its
  page is decided by captions given with a page (IBM's "Market Risk", page 37: numbers head
  IBM's pages), else it ends the page. When several items resolve in one document, a larger span
  loses the smaller ones' text, so nothing is indexed twice.
- These sections have `method = 'reference'` and `source_doc` = the exhibit's file name, no
  anchor; search hits, Ask evidence and what-changed reports link to that file.
- Checked against all 300 downloaded filings: with no exhibit, only Wells Fargo's three 10-Qs
  parse differently (Item 2 from 290 characters to 173-191k); every other filing's sections are
  byte-for-byte the same (also a unit test over the 17 fixture filings).
- Not changed: Wells Fargo's 10-Q Part II Item 1A comes from the existing running-title
  fallback, which runs from its one-paragraph "Risk Factors" to the end of the document.
  Ending that fallback at "Controls and Procedures" would fix it but shortens Intel's and
  Morgan Stanley's; the item is searchable, not required, and not extracted.


## D-053: AWS is one Graviton EC2 server running the same Compose stack (phase 6)
The build plan asks for "Terraform for AWS (S3, EC2 or ECS, IAM, SSM, budget alarm), like
RiskCoin". `infra/` follows RiskCoin's shape (one EC2 server, an S3 bucket, an IAM role, no
inbound ports, a budget with three alerts) with these choices:
- **EC2, not ECS.** The stack is six services and two one-shot init jobs on one Compose
  network, with Airflow's LocalExecutor and a Postgres that holds every layer. ECS would need RDS (or EFS for
  Postgres), a load balancer and a task definition per service: several times the cost and a
  second way to run the stack. One server runs `docker compose` with
  `docker-compose.aws.yml` on top, so the cloud runs the same files as the laptop.
- **Graviton (`t4g.large`, arm64, 2 vCPU, 8 GB).** The images are built for arm64 on the Mac, so
  the server builds the same images; the stack idles at about 1.8 GB (API 614 MB with the
  embedding model, scheduler 543 MB), and 4 GB of swap covers image builds and embedding peaks.
  `t4g.large` costs about $49/month (on-demand, us-east-1), x86 `t3.large` about $61.
  CPU credits are `standard`: a long embedding run slows down instead of billing extra.
- **S3 replaces RustFS** on the server: `S3_ENDPOINT_URL` and the S3 keys are empty, so boto3
  uses the instance role (IMDSv2, hop limit 2 so containers reach it). The settings now accept
  empty values (`s3_client` passes keys only when both are set). RustFS stays in the base file
  behind a `local-store` profile.
- **No inbound ports.** The security group has no ingress; egress is TCP 443, 80 (Ubuntu
  mirrors) and 587 (SMTP alerts). The owner reaches the dashboard, API and Airflow by Session
  Manager port forwarding (`make cloud-tunnel p=8502`), and every host port is bound to
  127.0.0.1. The server keeps a public IPv4 address for outbound traffic ($3.65/month) instead
  of a NAT gateway (about $33/month).
- **Secrets in SSM Parameter Store, not in Terraform.** `filinglens cloud secrets` copies the
  Claude key, the SEC User-Agent and the SMTP settings from `.env` to SecureString parameters
  under `/filinglens/`; the server reads them at each deploy into its own `.env` (mode 600).
  Terraform never sees them, so they are not in its state. Postgres and Airflow passwords and
  the Fernet key are generated on the server and never leave it.
- **Releases through S3.** The repo was private when this was written, so the server could not
  clone it (RiskCoin's server clones a public repo). It is public now; releases still go through
  S3, so the server deploys exactly the local commit, pushed or not, and needs no GitHub access. `make cloud-deploy` uploads `git archive HEAD` (committed files only:
  no `.env`, no data) to `releases/<sha>.tar.gz`, points `releases/current` at it, and runs the
  server's deploy script through SSM Run Command. The server keeps the live release and the
  two newest.
- **Seed instead of a second backfill.** `make cloud-seed` copies the local `bronze/` and
  `cache/` objects with their metadata (1.43 GB; the SEC cache's `fetched-at` decides freshness)
  and a `pg_dump -Fc` (141 MB) of the local database. The first deploy restores the dump when
  `silver.companies` doesn't exist, so the server starts with all 50 companies and no Claude
  call or SEC download is repeated. A restore that fails halfway is not retried: the database
  is then not empty (README, "Phase 6").
- **Backups**: `pg_dump -Fc` to `backups/` at 05:15 UTC by cron; a lifecycle rule deletes them
  after 14 days. The bucket is versioned; old versions expire after 7 days.
- **The server is not replaced by Terraform** on a new Ubuntu image or an edited `user_data`
  (`ignore_changes`): the database lives on its disk.
- **Docker from Docker's apt repository**, not Ubuntu's `docker.io`: `docker-compose.aws.yml`
  uses the `!override` merge tag, which older Compose releases don't know.
- **Checks without an account**: `make infra-check` and CI run `terraform fmt`/`validate`,
  tflint with the AWS ruleset, shellcheck on the server scripts and the rendered `user_data`,
  and `docker compose config` on the merged files. checkov 3.4.17 was run once: 35 passed, 6
  skipped with reasons in `main.tf` (KMS, replication, access logs, event notifications,
  detailed monitoring, public IP), none failed.
- **OpenLineage**: added afterwards, see D-054. (Original note:) It is optional in the plan. The tasks run in an external Python
  environment (`@task.external_python`), so Airflow's OpenLineage provider would see job-level
  runs only, without the datasets; dataset lineage would need explicit inlets and outlets on
  each task. Left for later.

## D-054: OpenLineage events go to the FilingLens API, with datasets declared per task (phase 6)
The plan's optional "lineage with OpenLineage", replacing the "not done" note in D-053.
- **Emitter**: Airflow's OpenLineage provider 2.21.2, the version Airflow 3.4.1's constraints
  pin (`apache-airflow[postgres,openlineage]==3.4.1` in the Airflow image). It sends a START
  and a COMPLETE/FAIL event for every task and DAG run, namespace `filinglens`.
- **Datasets**: the tasks run FilingLens in its own interpreter (`@task.external_python`), so
  no extractor sees their SQL and the events would have no inputs or outputs. Each task
  instead declares what it reads and writes in `dags/lineage_datasets.py`, and
  `**io("<dag>.<task>", <assets>)` turns that into inlets and outlets of OpenLineage `Dataset`
  objects, which the provider reports and Airflow ignores for scheduling. A probe DAG showed
  both: the datasets arrived in the events and the Asset outlet still recorded its event.
  Airflow Assets were not used for this: the provider converts only `file://` and
  `postgres://` Asset URIs, and the DAGs' Assets are names that chain the DAGs, not tables.
  Names follow the OpenLineage naming spec (`postgres://postgres:5432` +
  `filinglens.<schema>.<table>`, `s3://<bucket>` + prefix; the SEC APIs by URL). A unit test
  reads the DAG files and fails if a task has no declaration, names another task's key, a
  table that no migration creates, or dbt sources/relations that differ from `transform/`.
- **Receiver: the FilingLens API, not Marquez.** Marquez's images are amd64 only (so they
  can't run on the Graviton server) and its last release, 0.50.0, is from October 2024.
  `POST /api/v1/lineage` (the path Marquez uses, so a real OpenLineage backend is a change of
  `AIRFLOW__OPENLINEAGE__TRANSPORT`) checks each event, stores it in `ops.lineage_events`
  (raw payload plus the fields the graph needs; a resent event is ignored) and deletes events
  older than 30 days. It needs `LINEAGE_API_KEY` as a bearer token: a fixed local default in
  compose, generated on the AWS server; with no key set it accepts nothing.
- **Graph**: `GET /lineage` (JSON or Graphviz DOT, optionally only what is upstream and
  downstream of one dataset) and a Lineage tab in the dashboard: datasets -> task -> datasets,
  each task colored by its latest run. It shows tasks that have run in the window; a declared
  but never-run task is not shown.
- **Scope**: task-level lineage. dbt_wap is one task with the dbt sources as inputs and the
  published relations as outputs; model-to-model lineage stays in dbt's own docs. No column
  lineage. If the API is down, Airflow logs the failed emit and the task still runs.
  `OPENLINEAGE_DISABLED=true` turns emission off.

## D-055: The guard checks each sentence, units and metrics, and ignores the question
Four kinds of answer were marked verified that should not have been (tests in
`tests/unit/test_guard.py`, history in `docs/TESTING.md`):
- **Every factual sentence carries its own citation.** Before, one citation anywhere was
  enough. Exempt: headings, bold labels, lines ending in a colon, and sentences about what the
  sources do not say (a source word such as "excerpts", "XBRL data" or "filings provided" plus
  a negation). A list item takes the citation of the line that introduces it ("…driven by
  [c:4]:"), down to the next line at the intro's level. Sentences end at `.`, `!` or `?` before
  a capital, except after an initial or a listed abbreviation (U.S., Inc., Bros., …).
- **Units must match in text.** A number in a cited excerpt now supports an answer only with
  the same unit: percent, points, dollars or a plain count. Rounding to the written precision
  is allowed both ways (46.9% may be written 47%, not 46%), dollar tables "in millions" may be
  written in millions or billions, and a table cell with no unit of its own (the parser writes
  `57 | %` and puts `%` only in a table's first row) matches any unit. Before, the digits only
  had to appear, so "46%" matched "46 stores", and "46%" matched "46.9%".
- **The metric named must be the fact's.** The metric name closest to a number ("net margin",
  "operating income as a percentage of net sales", or just "margin") must fit the cited fact's
  metric, read from its id. Names the guard does not know constrain nothing; "net interest
  margin", "cost of sales" and "operating expenses" match no fact.
- **The question is not a source.** `check_answer` no longer takes it, so a number the user
  typed has to come from SQL or an excerpt like any other.
- **Measured cost of the stricter rule**: replaying the cached e2e eval, 17 of the 38 answers
  that passed now fail, all on the per-sentence citation rule; each would make one retry call
  (about $0.012) and, if the retry still fails, be returned marked unverified. Two of 60
  what-changed reports fail the same way (a new report that fails twice is not published;
  the 60 already published stay). The prompt was
  not changed, and the live eval was not rerun.
