# FilingLens

An AI copilot over SEC filings for investors and equity analysts.

A 10-K is often 100+ pages, and finding what changed since last year takes hours. FilingLens
ingests 10-K, 10-Q and 8-K filings for large US companies straight from SEC EDGAR. It answers
questions with cited sources, writes "what changed" reports, and sends alerts.

> **Status: phase 5 (scale).** 50 of the largest S&P 500 companies: the last three 10-Ks and
> three 10-Qs of each are searchable (all 50, including the two whose MD&A sits in an annual
> report exhibit), with risk factors extracted by Claude, a "what
> changed" comparison with the year before and a cited report, and XBRL numbers for all 50.
> A Streamlit dashboard and a full API serve it, and email alerts go out for watchlist filings.
> A 48-question eval set gates CI. Nothing reaches users without passing Write-Audit-Publish,
> and every number comes from SQL. See [Roadmap](#roadmap).

## Core design rules

1. **No made-up numbers.** The LLM never produces a financial number on its own. Every number
   comes from SQL over XBRL facts, and a guard checks every number in an answer against the
   table it was given.
2. **Filter before you search.** Vector search is restricted by company and fiscal period
   *before* similarity ranking, because 10-Ks from different years read almost the same.
3. **Code finds the diff, the LLM explains it.** LLMs are unreliable at comparing long
   documents across years. Code detects added, removed and rewritten text and risk factors.
   The LLM only writes up the differences it is given.
4. **Write → Audit → Publish.** New data, including LLM output, lands in an `audit` schema and
   is published only after checks pass. Users never see a batch that failed.
5. **Every LLM call is metered.** One client logs tokens, cost and prompt version to
   `ops.llm_calls`, and refuses calls once the monthly budget is reached.

## Architecture

```
SEC EDGAR (submissions API, XBRL company facts)
   │
BRONZE  raw files in object storage (RustFS / S3) + bronze.filing_manifest (keyed by accession no.)
   │
SILVER  filing_sections, chunks + embeddings (pgvector), financial_facts, ref.* calendars & concept maps
   │
QUALITY GATE  write → audit → publish (dbt tests + LLM output checks)
   │
GOLD / AI  dbt marts + semantic layer, risk-factor extraction, change detector
   │
COPILOT  router → SQL + filtered vector search → rerank → cited answer → guard
   │
PRODUCT  FastAPI · Streamlit dashboard · email alerts
```

Airflow 3 schedules everything. Postgres 16 holds every layer in one database (schemas
`bronze`, `silver`, `audit`, `gold`, `ref`, `ops`). See [docs/DATA_MODEL.md](docs/DATA_MODEL.md)
and [docs/DECISIONS.md](docs/DECISIONS.md).

## Quick start

Needs Docker (about 4 GB of free memory) and [uv](https://docs.astral.sh/uv/).

```bash
make env          # creates .env from .env.example
# edit .env: set SEC_USER_AGENT_NAME and SEC_USER_AGENT_EMAIL (the SEC requires them)
make up           # builds and starts everything, waits until healthy
make test         # lint-free unit tests + integration tests against the compose Postgres
make airflow-smoke  # runs the healthcheck DAG inside Airflow
make ingest       # 3 newest 10-Ks for the 10 dev companies (about 50 SEC requests), risk
                  # factors extracted by Haiku (about $0.005 per 10-K), audited, published
make xbrl         # XBRL company facts: about 11 SEC requests, no LLM cost
make changes      # compare each 10-K with the previous one (free), reports for the latest
                  # 10-Ks (Sonnet, about $0.04 each)
make wap          # dbt: build + test in audit, publish gold/ref only if every test passes
make alerts-test  # print a [TEST] alert for the newest real watchlist 8-K (no LLM, no email
                  # unless SMTP_* is set in .env)
make backfill     # all 50 companies (FILINGLENS_ENV=full), LLM work sent as Message Batches at
                  # half price: about $1.06 for the 40 companies beyond the dev list, 35 minutes
```

`make ingest` / `make xbrl` / `make changes` cover the 10 dev companies
(`config/companies.dev.yaml`); set `FILINGLENS_ENV=full` in `.env` to make every command,
DAG and the API use the 50 in `config/companies.yaml`.

Then open the dashboard at http://localhost:8502.

Ask a question (needs `ANTHROPIC_API_KEY` in `.env`; about $0.011 per new answer, repeats are
served from the LLM cache for free):

```bash
curl -s -X POST localhost:8020/ask -H 'Content-Type: application/json' -d '{"question":
  "How did Microsoft'"'"'s operating margin change over the last 3 fiscal years and what did management say about it?"}'
```

The response has the answer, its `route`, `verified` (the guard's verdict), the companies,
fiscal years and metrics it used, every number given to the model (`numbers`), the cost, and
citations: `f:...` for numbers (with a link to the filing) and `c:...` for filing excerpts
(with a link to the section on sec.gov).

In Airflow, assets chain the DAGs: `edgar_poll` (hourly) → `filings_download` →
`filings_process` (stage → extract_risks → audit_publish) → `filing_changes` (detect → explain)
→ `dbt_wap`; `xbrl_refresh` (daily) reloads the facts and also triggers `dbt_wap`; `alerts`
(every 30 minutes) emails watchlist filings.

| Service | URL |
|---|---|
| API (OpenAPI docs) | http://localhost:8020/docs |
| Dashboard | http://localhost:8502 |
| Airflow | http://localhost:8082 |
| RustFS console | http://localhost:9021 |
| Postgres | `localhost:5434` |

Ports are set in `.env`. `make help` lists all commands.

## Tech stack

Python 3.12 · uv · ruff · pytest · Airflow 3.4 · PostgreSQL 16 + pgvector · RustFS (S3 API) ·
dbt-core 1.12 + dbt-postgres + MetricFlow · sentence-transformers `bge-small-en-v1.5` ·
Claude API: `claude-haiku-5-5` for routing and extraction, `claude-sonnet-5-6` for answers ·
FastAPI · Streamlit · GitHub Actions · Terraform 1.17 + AWS provider 6.75 · OpenLineage
(Airflow provider 2.21.2) (phase 6).

## Repository layout

```
config/        company lists, LLM models/prices, alert rules
src/filinglens/
  edgar/ storage/ parse/ embed/ llm/ extract/ changes/ copilot/ alerts/
  product/     read queries behind the API, and the dashboard's API client
  db/          migrations (numbered .sql) and connection helpers
dags/          Airflow DAGs
transform/     dbt project: seeds (concept map), snapshots (ref.company), models (gold), tests
app/           api.py (FastAPI), dashboard.py (Streamlit)
evals/         question set, eval runner, CI corpus loader, baseline, reports
tests/         unit/ and integration/
docker/        Dockerfiles and Postgres init
infra/         Terraform for AWS, server boot and deploy scripts (phase 6)
docs/          DECISIONS.md, DATA_MODEL.md
```

## Roadmap

| Phase | Scope | Status |
|---|---|---|
| 0 | Scaffold: compose stack, schema, CI | **done** |
| 1 | Thin slice: latest 10-K for 10 companies → sections → embeddings → cited text answers | **done** |
| 2 | XBRL numbers, company model (SCD2), dbt gold, semantic layer, router, number guard | **done** |
| 3 | 3 years of 10-Ks, risk extraction, change detector, Write-Audit-Publish | **done** |
| 4 | Dashboard, alerts, full API, feedback | **done** |
| 5 | 40+ evals, CI eval gate, 50 companies, 10-Qs, Batch API, cost and latency report | **done** |
| 6 | Optional: Terraform on AWS (one server, S3, SSM, budget alarm); lineage with OpenLineage | **done** (AWS code not applied) |

## Phase 0: what was tested

**Tested**
- Unit tests (no services needed): settings and the SEC User-Agent format, masking of secrets,
  config files (company list, LLM prices for every model, alert items), the migration file
  discovery rules, object storage helpers (against moto), the `/health` endpoint (DB up and
  down), CLI parsing.
- Integration tests (real Postgres + pgvector, each run in a throwaway database): migrations
  apply once and then do nothing; all six schemas and the `vector` extension exist; manifest
  status values are enforced; the financial-facts dedupe key also covers instant facts;
  384-dimension vectors insert; an edited, already-applied migration is refused.
- LLM pricing and budget (before phase 1): both Haiku 5.5 tiers (exactly 100,000 prompt
  tokens stays on the lower tier, 100,001 moves the whole request up), cache tokens counted in
  the threshold, batch discount on both tiers; the budget check refuses a long-context call
  that lower-tier prices would have allowed, and only counts this month's `ops.llm_calls`.
- SEC rate limiter: rates above 5/s rejected; even spacing with no burst after idle time;
  4 threads share one limit; 3 separate Postgres-backed limiters (standing in for 3
  processes) together stay at 5/s, with at most 6 requests in any 1-second window.
- Manually: `make up` brings every service to healthy; `/health` reports the DB; the Airflow
  healthcheck DAG runs FilingLens code in its isolated virtualenv against Postgres and RustFS.

**Not tested yet**
- Anything touching sec.gov or the Claude API (phase 1).
- The Docker images in CI. CI validates the compose file but doesn't build the images.

## Phase 1: how it works

1. **List** (`edgar_poll`, hourly): reads each company's submissions JSON from data.sec.gov and
   upserts every 10-K/10-Q/8-K into `bronze.filing_manifest`. Exxon's 10-Ks sit under its
   predecessor CIK, so `config/companies.dev.yaml` maps tickers to predecessor CIKs.
2. **Download** (`filings_download`, runs when the list step finds something new): fetches the
   main document of the newest 10-K per company into `bronze/filings/<cik>/<accession>/`.
   Every SEC response is cached in object storage, so nothing is downloaded twice. All
   requests go through one Postgres-backed limiter (at most 5 per second for all processes).
3. **Process** (`filings_process`): HTML → text (inline-XBRL headers and hidden text dropped,
   tables kept as `a | b | c` rows) → Items (`1`, `1A`, `7`, …) found from their headings,
   with a fallback for filings that put the MD&A in an exhibit by cross-reference (JPM, XOM) →
   400-token chunks with 50-token overlap → `bge-small-en-v1.5` embeddings. A filing without
   Items 1A and 7 is rejected rather than half-loaded. Re-processing replaces a filing's rows
   in one transaction.
4. **Ask**: find companies and years in the question (tickers, names, aliases), then filter
   pgvector by company CIKs and fiscal year *before* ranking. The 6 best chunks go to
   `claude-sonnet-5-6` (effort low). The guard rejects an answer that cites a chunk it wasn't
   given, has a sentence without a citation, or contains a number that isn't in the chunks it
   cites. One retry, then it returns "The filings provided do not answer this."

## Phase 1: what was tested

**Tested**
- Unit tests (126 tests in all with the integration tests below, all passing):
  - the EDGAR client: User-Agent on every request; 429 and 503 retried, with every attempt
    taking a limiter slot; 404 not retried; a final give-up; non-SEC hosts refused; filing
    documents never downloaded twice; cached JSON refetched once its TTL runs out
  - the submissions parser, including the older pages and the fiscal-year rule
    (J&J's year ends on the Sunday nearest 31 December, so a period ending 1–7 January counts
    as the year before)
  - section splitting against **7 real 10-Ks** stored as test fixtures (AAPL, MSFT, NVDA, JNJ,
    JPM, XOM, WMT): each must yield Items 1A and 7 with plausible lengths
  - chunking (every chunk is an exact slice of its section; the token limit holds)
  - the guard (unknown citations, uncited sentences, numbers not in the cited chunks) and the
    scope finder (tickers, names, aliases, years)
- Integration tests against real Postgres:
  - the pipeline on a fixture filing with a fake embedder: re-processing is idempotent, a
    filing without Items 1A and 7 is rejected, search filters by year before ranking
  - answers: one retry when the guard fails; a question naming no company makes no LLM call
  - the LLM client (Claude API mocked) logs cost, serves repeats from its cache, refuses
    calls over the monthly budget without calling the API, and logs refusals and errors
    without caching them
- Against the real services:
  - all 10 dev companies ingested: 866 filings listed, 10 10-Ks downloaded (about 21 requests,
    3.6 per second), 212 sections, 2,109 chunks; a second run downloads nothing
  - all three ingest DAGs run inside Airflow (`airflow dags test`); with nothing new, download
    and process skip
  - `POST /ask` through the API container returns a verified answer with working sec.gov links
- Evals on 15 questions covering all 10 companies (`evals/questions.yaml`):

| Metric | Result |
|---|---|
| Company and year found correctly | 15/15 |
| Expected Item among the 6 retrieved chunks | 15/15 |
| Expected key facts among retrieved chunks | 96.7% |
| Answers passing the guard (first try, no retries) | 15/15 |
| Expected key facts in the answer | 87.8% |
| Citations valid and pointing to the expected Item | 15/15 |
| Cost per answer | $0.013 (total $0.19) |
| Latency p50 / max | 4.3 s / 5.6 s |

Reports are in `evals/reports/`; `evals/baseline.json` holds the retrieval scores for later
phases to compare against. Total Claude spend in phase 1, including development: **$0.21**.

**Not tested yet, and known limits**
- Key facts are checked by substring match, so a correct paraphrase scores 0 (q14: the answer
  was right but worded differently). Phase 5 adds an LLM judge.
- Only the latest 10-K per company is processed. 10-Qs and 8-Ks are listed but not downloaded.
- No numbers from XBRL: questions about figures get text answers only, and the guard only
  checks that numbers appear in the cited text. Phase 2 adds SQL-backed numbers.
- No question router or reranker yet (see D-015 in `docs/DECISIONS.md`).
- Section splitting has fixtures for 7 of the 10 dev filings. AMZN, GOOGL and META passed
  the pipeline's own checks in the real run but have no fixture. Unusual 10-K layouts outside the dev list may fall back or be rejected.
- The images are large because of PyTorch (CPU build) and the baked-in embedding model:
  about 4.8 GB for the app and 7.1 GB for Airflow, as Docker Desktop reports them. CI still
  doesn't build them.
- Airflow logs a harmless `No module named 'pendulum'` traceback when it starts a FilingLens
  task: it checks whether the isolated virtualenv has Airflow's date library.

## Phase 2: how it works

1. **XBRL facts** (`xbrl_refresh`, daily, or `make xbrl`): downloads each company's
   company-facts JSON (one bronze copy per day) and reloads `silver.financial_facts`: 145,250
   facts after removing the 47% that repeat in later filings (the most recently filed value
   wins, so restatements replace originals).
2. **Fiscal calendar**: `ref.fiscal_calendar` is built from the periods each company reported
   (a 10-K's period end is a fiscal-year end, a 10-Q's a quarter end), which handles June
   (Microsoft), September 52/53-week (Apple), January (Walmart, NVIDIA) and
   Sunday-nearest-December-31 (J&J) years. Every fact is labelled from its own dates, never
   from the SEC's `fy` field, which names the filing that repeated it.
3. **dbt** (`make dbt-build`): a seed maps each metric to XBRL concepts in priority order
   (companies tag revenue four different ways); `gold.fct_financials` picks one value per
   company, period and metric and computes margins, growth and margin changes;
   `ref.company` is an SCD2 snapshot of the company list. 19 dbt data tests, including accounting
   sanity checks (gross profit ≤ revenue, a quarter ≤ its year).
4. **Semantic layer**: MetricFlow metrics (revenue, gross/operating/net margin, revenue
   growth, ...) on `gold.fct_financials_annual`. These names are the only metrics the router
   may choose.
5. **Router**: `claude-haiku-5-5` with structured output picks the route (numbers, text, both,
   out of scope), companies, years, metrics and 10-K items. About $0.0002 per question; if it
   fails, the phase-1 rule-based scope takes over.
6. **Numbers**: fixed, parameterized SQL on `gold.fct_financials`. Each fact gets an id like
   `f:MSFT:operating_margin:FY2026`; year-over-year and multi-year changes are given as facts
   too, so the model never has to compute one.
7. **Guard**: every number in the answer must match a cited fact (by value, allowing
   "$331.8 billion" for 331,839 million) or appear word for word in a cited excerpt.

## Phase 2: what was tested

**Tested**
- 202 tests in total (unit + integration), all passing; ruff clean.
- Unit:
  - fiscal calendars from real company-facts fixtures (MSFT, AAPL, WMT, JNJ): June years,
    52/53-week years, January year ends, J&J's years ending January 1-3, quarters after the
    last 10-K, standalone Q4 values, dates before XBRL
  - labels come from period dates, not the filing; dedupe keeps the latest filing
    (restatements win), including instant facts
  - the guard's number matching: formats ($331.8 billion, $331,839 million, 46.8%,
    116 basis points), rounding, signs, percent vs percentage points, uncited facts, dates
  - the router: schema rules for structured output, fallbacks (API error, bad JSON, refusal,
    truncation), budget refusals passed through, request parameters overriding detection
  - the router's metric names equal the semantic layer's
- Integration, against a throwaway Postgres database:
  - load the fixtures, run `dbt build` (seeds, snapshot, models, all dbt tests)
  - gold matches the 10-K income statements: Microsoft FY2026 revenue 331,839, operating
    income 155,237, operating margin 46.78%, growth 17.79% (the 10-K says 18%); Walmart's
    derived gross profit equals its reported 171,018; J&J's missing operating income stays
    NULL
  - reloading facts does not duplicate them
  - SCD2: a company rename closes the old `ref.company` row and opens a current one
  - `mf query` returns the same revenue, operating margin and growth as gold
  - a "both" answer cites facts and passes the guard; an out-of-scope question makes no
    answer call
- Against the real services (all from cached SEC copies after the first download, 11
  requests): facts for all 11 CIKs (10 companies plus Exxon's predecessor)
  loaded; `dbt build` passes (25 nodes, 19 data tests) on the real data; MetricFlow validates against the
  warehouse.
- Evals on 31 questions (15 text from phase 1, plus 10 numbers, 3 both, 3 out of scope).
  Expected numbers were computed from the figures printed in each 10-K, not from FilingLens.

| Metric | Result |
|---|---|
| Router: route / companies / metrics correct | 31/31, 31/31, 13/13 (no fallbacks), $0.006 |
| Number queries return the 10-K value (given the right inputs) | 14/14 |
| Answers state the expected number and pass the guard | 13/13 |
| Out-of-scope questions declined without an answer call | 3/3 |
| Answers passing the guard | 28/28 |
| Citations valid and from the expected Item (text, both) | 18/18 |
| Expected key facts in the answer (text, both) | 89.8% |
| Retry rate | 32% on the first run, 0% after the guard fix (see below) |
| Cost per answer | $0.011 (whole run $0.31, including the retries) |
| Latency p50 / max | 3.5 s / 10.4 s |

The first e2e run needed a guard retry for 9 of 28 answers. None was a wrong number: the model
restated fiscal period dates ("year ended June 30, 2026") and the guard took the day as a
fact. The guard now skips dates (D-028); replaying the same answers from the cache gives no
retries. Reports: `evals/reports/2026-12-25-*.md`. Total Claude spend so far (phases 1 and 2,
from `ops.llm_calls`): $0.55.

**Not tested yet, and known limits**
- Only full-year numbers are offered to the copilot; quarterly rows exist in gold (FY, Q1-Q3)
  but the numbers route asks for fiscal years only.
- Margins use total revenue, so they can differ from a company's own definition (Walmart
  reports margins on net sales: 24.2% gross profit rate vs 24.0% here). See D-024.
- Metrics outside the concept map (EPS, segment revenue, cash flow) are answered from the
  filing text, if at all.
- ExxonMobil's new holding-company CIK has only 10-Qs so far; its full-year numbers come from
  the predecessor CIK until it files a 10-K.
- SCD2 history starts with the first snapshot; earlier renames (the SEC's former names) are
  not back-filled.
- No Write-Audit-Publish yet: `dbt build` writes gold directly and fails the DAG task on a
  failing test (done in phase 3).
- Key facts are still checked by substring match (q09, q10, q14 lose points for wording).
- The images still aren't built in CI. They were rebuilt locally: `xbrl_refresh` runs inside
  Airflow (`airflow dags test`: 145,250 facts, then `dbt build` 25/25 in 11 s), and the
  rebuilt API container answers the Microsoft question above with route `both`, 7 numbers,
  3 MD&A citations and `verified: true`.

## Phase 3: how it works

1. **Three 10-Ks per company** (`make ingest`): the two older 10-Ks of each company were
   downloaded (20 documents) and all 30 were parsed and embedded again through the new gate.
2. **Write**: a parsed 10-K lands in the `audit` schema (sections, chunks, embeddings), then
   **risk extraction** (`claude-haiku-5-5`, structured output) lists every risk factor in
   Item 1A: the filing's own heading, a category (macro, competition, regulatory, legal,
   supply chain, cyber, financial, operational, ESG, other), a summary of at most 40 words and
   the chunks it comes from.
3. **Audit**: code checks every staged filing: items 1A and 7 present with 2,000+ characters,
   chunks and embeddings everywhere they should be, at least 3 risk factors, every risk factor
   valid against the schema, and every cited chunk in the same filing.
4. **Publish**: a filing that passes is copied into silver in one transaction; one that fails
   is marked `failed` with the reasons and users keep seeing the previous data.
5. **Change detector** (code, no LLM), for each 10-K and the one before it:
   - paragraphs of items 1, 1A, 3, 7 and 7A labelled unchanged, rewritten, added or removed
     (numbers are masked first, so "fiscal 2025" → "fiscal 2026" is not a change);
   - risk factors matched across years: same heading → unchanged; otherwise embedding
     similarity → reworded; and a "new" risk whose heading already appears in last year's
     text is not new (D-033);
   - number moves: margins moving 2+ percentage points, revenue growth changing 10+ points.
6. **Explain**: `claude-sonnet-5-6` gets only those differences, each with an id, and writes a
   short cited report. The guard checks every id and every number; a report that fails twice
   is kept in `audit` and not published.
7. **dbt Write-Audit-Publish** (`make wap`): every model is built and tested in the `audit`
   schema (54 nodes, including a 20% row-count shrink limit) and moved into `gold`/`ref` in
   one transaction only if all pass. New gold models: `fct_risk_profile` (risk factors per
   company and year, by category, with new/removed counts) and `mart_filing_changes` (one row
   per compared 10-K, with its report). New semantic metrics: `risk_count`, `new_risk_count`,
   `removed_risk_count`.

## Phase 3: what was tested

**Tested**
- 237 tests in total (unit + integration), all passing; ruff clean.
- Unit: paragraph diff (moves, rewrites, year roll-forward), risk matching (heading pass,
  embedding pass, one partner each, text check), number moves (thresholds, the growth change
  computed in code), extraction (schema rules, local chunk ids, retry with errors, split on
  max_tokens, refusal), every audit rule, the dbt publish list, and the report guard.
- Integration, on a throwaway database with real Apple 10-K text and a fake LLM:
  - stage → extract → audit → publish; staged rows are invisible to the copilot until
    published, and every published risk cites a chunk of its own filing;
  - **broken batches are blocked**: an extraction citing a chunk that doesn't exist and an
    unknown category (the filing is marked failed with the reasons, `ops.pipeline_runs` says
    `blocked`, and search returns exactly the chunks it returned before); a change report with
    a made-up number (not published); an XBRL value that makes gross profit exceed revenue, and
    a table losing half its rows (dbt blocks both; gold keeps its old values);
  - change detection (idempotent) and a report that cites risks with links to sec.gov;
  - `gold.mart_filing_changes` and `gold.fct_risk_profile` built through the dbt gate.
- On the real data (10 dev companies, 30 10-Ks):

| Check | Result |
|---|---|
| Filings published through the audit | 30/30 (none blocked) |
| Risk factors extracted | 989 (21-52 per 10-K, 33 on average); $0.153 for 34 calls ($0.005 per 10-K) |
| Comparisons (10-K vs previous 10-K) | 20, in 23 s, no LLM |
| What-changed reports for the latest 10-Ks | 10/10 published, guard passed (1 needed a retry); $0.391 ($0.039 per report) |
| Known new risk factors detected (eval, verified by text search) | 7/7, and 7/7 cited in the report |
| dbt Write-Audit-Publish | 54/54 nodes passed, 7 relations published |
| Retrieval evals (default: latest 10-K) | unchanged from the baseline: item@6 1.0, facts@6 0.967, numbers 14/14 |

In Airflow 3.4.1 (rebuilt images) all 7 DAGs import without errors, and `airflow dags test`
succeeded for `filings_process` (skipped: nothing staged), `filing_changes` (nothing new: no
LLM call) and `dbt_wap` (54/54 tests passed, 7 relations published). The chain
`filings_published → filing_changes → changes_published → dbt_wap` was not triggered by a
real new filing; each DAG was run on its own.

Claude spend in phase 3: $0.544 (extraction $0.153, reports $0.391); total so far $1.09, from
`ops.llm_calls`. Reports: `evals/reports/2026-12-25-changes.md`.

**Not tested yet, and known limits**
- Risk extraction is an LLM reading task: titles are the filing's headings, but where a filing
  has none (Exxon uses short labels like "Reputation"), the model writes its own, and the split
  of Item 1A into risks can vary from year to year. The text check (D-033) removes most of the
  false "new" and "removed" risks this causes, not all of them.
- Risk matching thresholds were tuned on the 10 dev companies; they need a second look on the
  50 (phase 5).
- Paragraph diffs are noisy for filings that restructure heavily (JPMorgan: 282 paragraphs
  added and 378 removed in FY2025); the report gets only the 24 most substantial.
- Ask does not use the change data yet: "what changed in Apple's 10-K?" is answered from the
  text, not from the report. The `GET /filings/{accession}/changes` endpoint and the dashboard
  tab are phase 4, as is routing `risk_count` / `new_risk_count` questions to the numbers route
  (the metrics exist in the semantic layer).
- The end-to-end Ask evals were not re-run (retrieval is unchanged and the copilot code only
  gained the generalized guard, which is unit-tested); they are re-run in phase 5.
- 10-Qs are listed but not downloaded (phase 5). Amendments (10-K/A) are listed, not compared.

## Phase 4: how it works

1. **API** (http://localhost:8020/docs). Fixed, parameterized SQL over published data only
   (`filinglens.product.queries`); only `POST /ask` calls Claude.

   | Endpoint | Returns |
   |---|---|
   | `GET /companies` | every company: latest annual numbers, risk counts, latest compared 10-K, newest filing date per form, alerts in the last 30 days |
   | `GET /companies/{ticker}/financials?period=annual\|quarterly` | revenue, profits, margins (percent), growth, margin changes (points), each value with its XBRL concept and source filing |
   | `GET /companies/{ticker}/risks?fiscal_year=` | the risk factors of one 10-K (default: latest), by category, each new / rewritten / unchanged with links to its evidence; risks removed since the prior 10-K |
   | `GET /changes` | 10-Ks with a what-changed comparison, newest first |
   | `GET /filings/{accession}/changes` | sections, risk changes, number moves and the cited report for one 10-K |
   | `GET /alerts` | alerts already sent |
   | `POST /ask` | cited answer (phases 1-2) |
   | `POST /feedback` | thumbs up/down and a comment on an answer (`ops.feedback`) |

2. **Dashboard** (http://localhost:8502). It reads everything through the API (D-036).
   - **Ask**: a question box (with optional companies), the answer with clickable citations
     (filing sections and SEC filings), "verified" or "unverified" from the guard, the SQL
     numbers given to the model, the route and cost, and thumbs up/down.
   - **Company**: latest revenue and margins with their year-over-year changes, risk count;
     revenue and net income, and margins, over every loaded fiscal year (10 by default, with a
     table view);
     risk factors by category for any loaded 10-K, the list with its change status, and the
     risks removed since the prior 10-K; recent alerts.
   - **What changed**: every compared 10-K with its counts, then for the chosen one: the cited
     report (each citation links to the section on sec.gov), new / removed / rewritten risk
     factors, number moves and paragraph counts by section.
3. **Alerts** (`config/alerts.yaml`, the `alerts` DAG every 30 minutes, `make alerts`):
   - an 8-K from a watchlist company with item 1.01, 2.01, 2.02 or 5.02 (8-K/A included);
   - a new 10-K or 10-Q from a watchlist company. A 10-K's alert includes its what-changed
     report (counts, new risk titles, number moves, the report and its sources), waiting up to
     24 hours for it.
   - Only filings filed in the last 3 days alert (no flood on the first run or a backfill),
     never twice for the same filing (`ops.alerts`), and a failed send is retried up to 3
     times (D-038). No LLM is involved.
   - Emails go through SMTP when `SMTP_HOST` is set (STARTTLS on 587, TLS on 465), and are
     printed to the log otherwise. `make alerts-test` sends the newest real watchlist 8-K,
     marked `[TEST]`, without recording it.
4. **dbt**: new gold model `mart_company_snapshot` (one row per company), built and tested in
   `audit` like the others (62 nodes now).

## Phase 4: what was tested

**Tested**
- 270 tests in total (unit + integration), all passing; ruff clean.
- Unit:
  - alerts: config loading and validation, 8-K and 10-K/10-Q email text (amendments, report
    sources limited to the ones cited), the log sender, the SMTP sender (STARTTLS and login,
    against a fake server), and the missing-settings errors;
  - API: 404 for unknown tickers, years and filings, 422 for bad parameters, list limits,
    feedback (201, 404 for an unknown answer, 422 for a rating other than +1/-1);
  - dashboard helpers: citation links, number formatting, API errors;
  - **the dashboard, run headless** (`streamlit.testing`) against API responses recorded from
    the dev database: the Company tab (numbers, risk table and its filter, a bank with no
    gross margin, an API error shown instead of a crash), the What changed tab (every
    citation linked, all 20 comparisons including one without a report), and Ask (the
    answer, its links and cost, thumbs up sent to `/feedback`, an empty question not sent).
- Integration, on a throwaway database:
  - alerts: of 7 seeded filings, exactly the 3 that qualify alert (a watched 8-K item, a
    10-Q, a predecessor CIK's 8-K/A under its successor's ticker); a non-watched item, a
    non-watchlist company and an old filing don't; a new 10-K waits for its report, then goes
    out without it after 24 hours; a second run sends nothing; a dry run writes nothing;
    failed sends are retried and stop at 3 attempts; test alerts are not recorded;
  - every read endpoint and feedback, on Microsoft's real XBRL facts plus a seeded 10-K
    comparison, published through dbt Write-Audit-Publish (including the new mart).
- On the real data (10 dev companies):
  - **the three dashboard tabs work**: rendered headless for every company and all 20
    comparisons with no errors, then screenshotted in Chrome (light and dark), from a local
    run and from the compose `ui` container;
  - **Ask from the dashboard**: "What does Apple say about supply-chain risk in its latest
    10-K?" gave a verified answer citing Apple's FY2026 Item 1A, 2 Claude calls, $0.015,
    6.1 s; the thumbs up landed in `ops.feedback`;
  - **a test 8-K alert prints correctly**: `filinglens alerts test` printed NVIDIA's 8-K of
    2026-12-09 (item 5.02) with links to the filing, and inside the Airflow container
    Microsoft's 8-K of 2026-11-05 (5.02); Microsoft's newer 8-K (item 5.07 only) was rightly
    skipped. A 10-K alert rendered from Apple's real report reads correctly;
  - the real alert run (`filinglens alerts run --dry-run`, then the `alerts` DAG) on
    2026-12-25: nothing due (the newest watchlist 8-K is 10 days old), so nothing was sent;
  - dbt Write-Audit-Publish: 62/62 nodes passed, 8 relations published.
- Airflow 3.4.1 (rebuilt images): all 8 DAGs import without errors, and `airflow dags test
  alerts` succeeded (nothing due; logged in `ops.pipeline_runs`).

Claude spend in phase 4: $0.015 (the one dashboard question); total so far $1.11, from
`ops.llm_calls`.

**Not tested yet, and known limits**
- No real email was sent: `SMTP_*` is empty in `.env`, so alerts are printed. The SMTP path is
  tested against a fake server only. To send for real, set `SMTP_HOST`, `SMTP_USER`,
  `SMTP_PASSWORD` (for Gmail, an app password), `ALERT_EMAIL_FROM` and `ALERT_EMAIL_TO`.
- No real alert has fired yet: no watchlist company filed a qualifying 8-K or report in the
  last 3 days. The scheduled DAG will send the next one.
- 8-K alerts carry only the item codes; the 8-K text is not downloaded or summarized.
- The dashboard has no login (accounts are a non-goal) and shows every company to anyone who
  can reach port 8502.
- Ask still doesn't use the change data ("what changed in Apple's 10-K?" is answered from the
  text, not the report), and `risk_count` / `new_risk_count` questions are not routed to the
  numbers route yet: moved to phase 5 with the eval work.
- Charts use one light palette (validated for colorblind readers); Streamlit's dark theme
  keeps the same colors.

## Phase 5: how it works

1. **50 companies** (`config/companies.yaml`): the 50 largest S&P 500 companies by market cap at
   the close of 2026-12-24 (source in the file). Tickers only; CIKs come from
   `company_tickers.json`. All 50 file 10-Ks (no 20-F filers to skip). `FILINGLENS_ENV=full`
   selects this list, `dev` (default) the 10 in `companies.dev.yaml` (D-047).
2. **10-Qs**: the last 3 per company are downloaded, split into part-qualified items (`I-2` is
   MD&A, `II-1A` risk factors), chunked, embedded and published like 10-Ks; they are not sent to
   risk extraction, so they cost nothing to load (D-040). Fiscal quarters follow each company's
   calendar (Apple's December quarter is FY2026 Q1).
3. **Ask** knows quarters and forms: "the latest 10-Q", "Q2 FY2027" search the right filing only
   (filtered by accession number before ranking), quarterly numbers come from SQL with
   quarter-on-same-quarter growth, risk-factor counts (`risk_count`, `new_risk_count`,
   `removed_risk_count`) are numbers from `gold.fct_risk_profile`, and "what changed" questions
   get the published comparison as cited `change` sources (D-043, D-044).
4. **Batch API** (`filinglens batch extract|explain`, `make backfill`): builds exactly the
   requests the normal step would send, drops the cached ones, prices the worst case (refusing
   over $2 without `--yes`, and anything over the monthly budget), sends one Message Batch,
   and stores each reply in the LLM cache. The normal step then runs and finds every reply in
   the cache, so the guard and Write-Audit-Publish are unchanged (D-042). Batches are recorded
   in `ops.llm_batches`, so `filinglens batch collect <id>` resumes after a crash.
5. **Evals** (`evals/questions.yaml`, 48 questions: 21 text, 13 numbers, 4 both, 3 out of scope,
   7 what-changed; 10 new ones on 10-Qs with expected values read from the filings):
   - CI job `evals`: loads a slice of the dev database (`tests/fixtures/evals/corpus.json.gz`,
     3.8 MB) into a fresh pgvector service and runs the retrieval and number evals; it fails
     if any metric drops more than 5 points below `evals/baseline.json` (D-045).
   - `evals_nightly` DAG (06:30 UTC, paused when created): the free evals and the gate, then
     the full end-to-end run if its estimate fits `EVALS_NIGHTLY_MAX_USD` (default $2); writes
     `evals/reports/<date>.md` (D-046).
   - `make eval-gate`, `make eval-router` (about $0.01), `make eval-e2e` (about $0.50).
6. **Parser** (found by the backfill): filings that label items only in a cross-reference index
   (GE, Intel) are cut by page or by running title (D-050); a revenue fact smaller than the
   period's gross profit is no longer picked as revenue (D-049).
7. **Exhibit 13** (D-052): Wells Fargo's and IBM's 10-Ks only point to the annual report filed
   as Exhibit 13 ("can be found in the 2025 Annual Report to Shareholders under “Financial
   Review – Risk Factors”", "Refer to pages 6 through 38"). Download reads each filing's index
   once and saves its EX-13 documents; `filinglens.parse.references` follows the pointer to the
   named caption or pages and cuts that text out of the exhibit, and citations link to the
   exhibit file. The same code reads Wells Fargo's 10-Q, whose Item 2 is only a list of its
   Financial Review's subsections. `filinglens ingest exhibits` checks filings downloaded
   earlier.

### Measured cost and latency (2026-12-27 backfill and evals)

| What | Count | Cost | Per unit | Time |
|---|---|---|---|---|
| Download (SEC, under 5 requests/s) | 240 filings | $0 | | 2.5 min |
| Parse, chunk, embed (CPU) | 240 filings, 54,543 chunks in total | $0 | | 19.4 min (4.8 s per filing) |
| Risk extraction, Haiku, batched (+12 live retries) | 117 10-Ks | $0.316 | **$0.0027 per 10-K** | batch 3.2 min |
| Publish (audit), XBRL refresh (50 companies), dbt | | $0 | | 2 min |
| Change detection | 76 comparisons | $0 | | 1 min |
| What-changed reports, Sonnet, batched | 38 reports | $0.741 | **$0.0195 per report** | batch 1.7 min |
| **Backfill of 40 companies** | **231 published filings** | **$1.06** | **$0.0046 per filing** | **about 35 min** |
| Ask (e2e eval, 41 questions, no cache) | 41 answers | $0.437 | **$0.0115 per answer** | p50 4.8 s, p90 6.0 s, max 13.6 s |
| Exhibit 13 follow-up: 300 filing indexes read, Wells Fargo and IBM (9 filings) staged, extracted live, 2 reports batched | 9 filings | $0.052 | | index 1.8 min, stage 1.3 min |

For comparison, the same work sent live: $0.0051 per 10-K (dev backfill, phase 3) and $0.0391
per report. Times are wall clock on a MacBook (Apple silicon) with the compose stack.

### Eval scores (2026-12-27, on the 50-company database)

| Eval | Questions | Result |
|---|---|---|
| Retrieval (free, CI-gated) | 38 | scope 100%, right item in top 6: 100%, key facts in top 6: 97.6%, numbers 100% |
| End to end (Claude) | 41 | route 100%, guard passed 100%, citations valid 100%, cited the expected item 100%, numbers 100%, out-of-scope declined 100%, key facts in the answer 96% |
| Router (Claude, 2026-12-26) | 41 | route 97.6% (since fixed: q26 relabelled as b04), tickers, metrics and forms 100% |

Reports: `evals/reports/2026-12-27-e2e.md`, `evals/reports/2026-12-27-retrieval.md`.

In one line: **300 filings (150 10-Ks, 150 10-Qs) of all 50 companies searchable, every answer
cited and verified on a 41-question set (96% of key facts), $0.0046 per filing to load and
$0.0115 per answer.**

## Phase 5: what was tested

**Tested**
- 348 tests in total (unit + integration), all passing; ruff clean. New in phase 5:
  - parser: 10-Q items on 8 real 10-Qs (Apple, Microsoft, JPMorgan, J&J, NVIDIA, Exxon, GE,
    Intel) and 9 real 10-Ks (adding GE and Intel, whose items are only in a cross-reference
    index); synthetic page-index and trailing-index filings. The new tests fail on the old
    parser;
  - Ask: quarterly facts and labels, risk counts, 10-Q filing selection, the 10-K → 10-Q item
    map, `what_changed` context and its citations through the guard;
  - Batch API: plan (dedupe, cached requests dropped, worst-case price), submit, collect after
    a restart, truncated and errored replies not cached, the budget check, and that the batch
    requests are byte-for-byte what extraction sends (against a fake SDK);
  - evals: the CI gate (a 10-point drop fails, a 4-point drop passes);
  - Exhibit 13 (D-052): pointer sentences (caption, pages, within the filing, title lists,
    Intel's page index left alone), captions vs table-of-contents entries, page numbers at the
    top or bottom of a page, nested items not indexed twice; real Wells Fargo and IBM 10-Ks with
    their exhibits and Wells Fargo's 10-Q; the EX-13 rows of a real filing index; and a
    database test from exhibit download through publish to a citation that links to the
    exhibit. A guard test checks that the 17 other fixture filings parse byte-for-byte as
    before.
- CI: the `evals` job runs on GitHub Actions on the fixture corpus (gate passed, 1m14s).
- On the real data:
  - **the backfill** above: 240 filings downloaded with none rejected; Write-Audit-Publish
    blocked 22 on the first pass: GE, Intel and Wells Fargo (sections not found), IBM (MD&A
    not found), RTX and Arista (one 41-word risk summary). After the parser fix (D-050) and the
    summary slack (D-048), 13 of them published; Wells Fargo and IBM stay blocked (D-051);
  - **the first gold build after the backfill failed `assert_financials_sane`** on 5 rows (P&G
    FY2013-14, GE 2015 quarters: a wrong `Revenues` fact). Fixed in `int_financial_metrics`
    (D-049); then 62/62 dbt nodes passed and gold was published;
  - 3 real Message Batches: 128 + 6 extraction requests and 38 reports, all succeeded;
  - Ask on 10-Q text (Microsoft), quarterly numbers (NVIDIA Q2 FY2027) and "what changed"
    (Apple): verified answers, about $0.06;
  - Airflow: `evals_nightly` run with a $0 cap (gate passed, e2e skipped, report written);
    no DAG import errors;
  - **Exhibit 13 on the real data**: all 300 downloaded filings re-parsed with and without the
    new code: only Wells Fargo's 10-Qs change when no exhibit is present. 300 filing indexes
    read (6 filings with an EX-13: Wells Fargo's and IBM's 10-Ks); the 9 blocked filings
    staged, extracted (28-33 risk factors each) and published with none blocked; 4 new
    comparisons, 2 reports; dbt 62/62; the retrieval eval unchanged (gate passed). Ask about
    Wells Fargo's risk factors and IBM's MD&A: both verified, cited from the exhibits, $0.030;
  - `.env` switched to `FILINGLENS_ENV=full`: Airflow, the API and the UI now serve and poll
    all 50 companies (`/companies` returns 50, `/changes` 100 comparisons).

Claude spend in phase 5: $1.82 (backfill $1.06, evals $0.44, Exhibit 13 $0.08, development
runs $0.25); total so far $2.94, from `ops.llm_calls`.

**Not tested yet, and known limits**
- Wells Fargo's 10-Q Part II, Item 1A (searchable, not required, not extracted) comes from the
  older running-title fallback and runs from its one-paragraph "Risk Factors" to the end of the
  document; its Part I, Item 1 (financial statements) is only the table of contents (D-052).
- Exhibit 13 page cutting is checked on IBM only (numbers at the top of each page); a page
  range in a report whose numbers sit at the bottom is cut the other way, which the unit tests
  cover but no real filing does yet.
- The eval questions are about the 10 dev companies; the 40 new companies are covered by the
  pipeline's audits, not by eval questions with expected answers.
- The key-fact check matches strings, so an answer that says "General Data Protection
  Regulation" instead of "GDPR" counts as a miss (q10, q14).
- Reports were written for the latest 10-K of each new company only; the prior-year
  comparisons are detected and shown without a report (`filinglens batch explain --all`,
  about $0.75).
- The nightly eval DAG has only run with a $0 cap (no Claude calls); it is paused until turned on.
- 10-Q risk factors (Part II, Item 1A) are searchable but not extracted or compared.

## Phase 6: how it works

FilingLens on one AWS server, built by Terraform in `infra/` (D-053). Nothing here has been
applied yet: it needs the owner's AWS account (see "Running it" below).

| Piece | What it is |
|---|---|
| Server | EC2 `t4g.large` (Graviton arm64, 2 vCPU, 8 GB, 4 GB swap), Ubuntu 24.04, 60 GB encrypted gp3 disk, IMDSv2 only |
| Stack | the same `docker-compose.yml`, plus `docker-compose.aws.yml`: S3 instead of RustFS, ports on 127.0.0.1, eval reports in `/opt/filinglens/data` |
| Storage | S3 bucket `filinglens-<account>-<region>`: filings, SEC cache, releases, seed, backups; private, versioned, SSE-S3 |
| Access | IAM role for the bucket and `/filinglens/*` parameters; Session Manager for shell and port forwarding; no inbound port, no SSH key |
| Secrets | SSM Parameter Store SecureStrings, copied from `.env` by `make cloud-secrets`; never in Terraform state |
| Cost alarm | AWS Budgets, $60/month: emails at 50% and 100% of actual cost and at 100% forecast |
| Backups | `pg_dump` to `s3://…/backups/` at 05:15 UTC, kept 14 days |

**Deploys.** The repo is private, so the server never clones it: `make cloud-deploy` uploads
`git archive HEAD` (committed files only) to S3 and runs `/usr/local/bin/filinglens-deploy` on
the server through SSM Run Command. The deploy script writes the server's `.env` from SSM,
starts Postgres, restores the seed dump if the database is empty, builds the images and starts
the stack, then waits for the API to be healthy. Uncommitted changes are not deployed.

**Estimated cost** (on-demand, us-east-1, December 2026 prices):

| Item | Running all month | Stopped |
|---|---|---|
| EC2 `t4g.large` ($0.0672/h) | $49.06 | $0 |
| EBS 60 GB gp3 | $4.80 | $4.80 |
| Public IPv4 address ($0.005/h) | $3.65 | $0 (released while stopped) |
| S3 (about 2 GB with backups), SSM, Session Manager, Budgets | under $0.20 | under $0.20 |
| **Total** | **about $58** | **about $5** |

Claude API costs are separate and unchanged: the server uses the same `LLM_MONTHLY_BUDGET_USD`
cap. Data transfer out is small (answers and dashboards through the tunnel).

### Running it

You need an AWS account, credentials on your machine (`aws configure`), Terraform 1.17, and
the AWS CLI with its Session Manager plugin.

```bash
cp infra/terraform.tfvars.example infra/terraform.tfvars   # set alert_email (budget alerts)
make cloud-init && make cloud-plan     # free: shows what would be created
make cloud-apply                       # creates the resources: about $58/month while running
make cloud-secrets                     # .env secrets -> SSM SecureStrings
make cloud-seed                        # with the local stack up: filings, SEC cache, DB dump -> S3 (1.6 GB)
make cloud-deploy                      # upload HEAD and deploy (the first one builds about 14 GB of images)
make cloud-tunnel p=8502               # then open http://localhost:8502 (api 8020, airflow 8082)
make cloud-stop                        # stop paying for compute; make cloud-start to resume
```

AWS sends an email to confirm the budget alert subscription: accept it. `make cloud-shell`
opens a shell on the server; the boot log is `/var/log/cloud-init-output.log`, the deploy
output is returned by `make cloud-deploy`. Airflow's DAGs start paused, as locally: unpause
them in the Airflow UI through the tunnel. `make cloud-destroy` deletes everything except
the bucket (set `force_destroy_bucket = true` to delete it too).

**Restore a backup** (on the server, `make cloud-shell`, then `sudo -i`):

```bash
source /etc/filinglens.conf && cd /opt/filinglens/app
aws s3 ls "s3://$FILINGLENS_BUCKET/backups/"
aws s3 cp "s3://$FILINGLENS_BUCKET/backups/filinglens-<date>.dump" /opt/filinglens/data/restore.dump
c="docker compose -f docker-compose.yml -f docker-compose.aws.yml"
$c stop api ui airflow-apiserver airflow-scheduler airflow-dag-processor
$c exec -T postgres pg_restore -U filinglens -d filinglens --clean --if-exists --no-owner \
  < /opt/filinglens/data/restore.dump
$c up -d
```

A seed restore that failed halfway (the deploy output says so) leaves a partial database; drop
and recreate it before deploying again: `$c exec postgres dropdb -U filinglens filinglens`, then
`$c exec postgres createdb -U filinglens filinglens` and `make cloud-deploy`.

## Phase 6: what was tested

**Tested (no AWS account was used: nothing was applied or created)**
- `terraform fmt`, `init -backend=false` and `validate` (Terraform 1.17.3, AWS provider 6.75.0;
  the lock file holds checksums for linux amd64/arm64 and macOS arm64); tflint 0.66.0 with the
  AWS ruleset 0.50.0: no findings. checkov 3.4.17: 35 passed, 0 failed, 6 skipped with reasons.
- shellcheck 0.11.0 on `deploy.sh`, `backup.sh`, `user_data` as Terraform renders it, and the
  deploy wrapper it writes: clean. `make infra-check` runs all of these in containers, and a new
  CI job (`infra`) runs it on every push.
- `docker compose config` on the merged files: RustFS dropped, every port on 127.0.0.1, S3
  endpoint and keys empty in all seven app and Airflow services, `init` no longer waits for
  RustFS.
- `deploy.sh` run in an Ubuntu 24.04 container with stand-ins for `aws`, `docker` and `curl`:
  passwords generated once and kept on the second run; `.env` written with mode 600, values with
  spaces quoted, a missing SEC parameter reported; the seed restored only when the database is
  empty and a dump exists; a secret with a single quote stops the deploy and leaves the old
  `.env`; after a rollback the live release is kept along with the two newest.
- The seed restore, rehearsed locally: `pg_dump -Fc` of the 50-company database (141 MB, 17 s)
  restored into an empty database with `--no-owner --exit-on-error` (29 s); all 35 tables have
  the same row counts (853,465 rows), and migrations then find nothing pending.
- 20 new unit tests (moto for S3 and SSM): secrets written as SecureStrings, empty ones skipped,
  overwritten on re-run, refused without the required ones or with a value the server can't
  quote (the value is never shown); the bucket mirror keeps content type and `fetched-at`
  metadata, copies only new or changed objects and skips the rest on a re-run; the release
  archive holds committed files only, keeps the execute bit, and `releases/current` follows the
  latest upload; Run Command polling (not-yet-visible invocation, success, failure, timeout);
  the S3 client with empty settings uses boto3's default credentials and real S3; CLI arguments.

### Lineage with OpenLineage (D-054)

Airflow's OpenLineage provider sends an event when each task starts and ends to the FilingLens
API (`POST /api/v1/lineage`, with `LINEAGE_API_KEY`), which stores it in `ops.lineage_events`.
Each task declares the tables, bucket prefixes and SEC APIs it reads and writes in
`dags/lineage_datasets.py`, so every event names its real inputs and outputs. The dashboard's
**Lineage** tab draws datasets → task → datasets for the last 30 days, each task colored by
its latest run (green succeeded, red failed, yellow running), and narrows the graph to what
feeds and reads one table. `GET /lineage?format=dot&dataset=<id>` returns the same graph.

| Task | Reads | Writes |
|---|---|---|
| `edgar_poll.list_new_filings` | SEC submissions | `silver.companies`, `bronze.filing_manifest`, `cache/sec` |
| `filings_download.download` | `bronze.filing_manifest`, SEC Archives | `bronze/filings`, `bronze.filing_manifest`, `cache/sec` |
| `filings_process.stage` | `bronze/filings`, `bronze.filing_manifest`, `silver.companies`, `ref.fiscal_calendar` | `audit.filing_sections`, `audit.chunks` |
| `filings_process.extract_risks` | `audit.filing_sections`, `audit.chunks` | `audit.risk_extractions`, `audit.risk_factors` |
| `filings_process.audit_publish` | the four `audit` tables | `silver.filing_sections`, `silver.chunks`, `silver.risk_factors` |
| `xbrl_refresh.load_facts` | SEC company facts | `bronze/xbrl`, `silver.financial_facts`, `ref.fiscal_calendar` |
| `filing_changes.detect` | silver sections and risks, `gold.fct_financials` | `silver.filing_changes`, `section_changes`, `risk_changes`, `number_moves` |
| `filing_changes.explain` | the change tables | `audit.change_reports`, `silver.change_reports` |
| `dbt_wap.build_audit_publish` | the 10 dbt sources | the 9 gold and ref relations |
| `alerts.send` | `bronze.filing_manifest`, `gold.mart_filing_changes` | `ops.alerts` |

To send the events to another OpenLineage backend instead, change
`AIRFLOW__OPENLINEAGE__TRANSPORT` in `docker-compose.yml`; `OPENLINEAGE_DISABLED=true` turns
emission off.

**Tested (lineage)**
- A probe DAG with the real provider (console transport): an `@task.external_python` task's
  declared datasets arrive as inputs and outputs, and its Asset outlet still records its event.
- On the running stack: `alerts`, `dbt_wap` and `filinglens_healthcheck` run through Airflow
  with the HTTP transport; 9 events stored (1.5-3 KB each), `alerts.send` 3 inputs → 1
  output, `dbt_wap` 10 → 9; the graph has 20 datasets and 23 edges; a POST without the key is
  refused (401). No DAG import errors.
- 33 new tests (401 in total, all passing; ruff clean): event checks on a real provider event (and 8 malformed variants), the API
  receiver (key missing, wrong or not configured, bad JSON, over 1 MB), the graph (upstream
  and downstream of a dataset, states, DOT escaping), storage in Postgres (resends ignored,
  pruning, graph from START/COMPLETE/FAIL runs), the dashboard tab on recorded responses, and
  a check of every DAG file: each task declares its own datasets, every table exists in the
  migrations or the dbt project, and the dbt lists match `transform/`.

**Not tested yet**
- Lineage of the ingest, XBRL and change DAGs on the running stack: they were not run (they
  call the SEC and, for new filings, Claude); their declarations are checked by the tests
  only. Runs started by the scheduler (not `airflow dags test`) use the same listener and
  were not observed separately.
- Anything on AWS: `terraform apply`, the first boot (Docker and AWS CLI install), the image
  build on Graviton, the instance role from inside containers, SSM Run Command and port
  forwarding, the budget emails, the nightly backup cron. These need the owner's account and
  start the costs above.
- Memory under load on 8 GB: measured locally at about 1.8 GB idle; a full re-embedding or a
  `dbt build` alongside the dashboard has not been measured on the server.
