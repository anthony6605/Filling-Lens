# FilingLens

An AI copilot over SEC filings for investors and equity analysts.

A 10-K is often 100+ pages, and finding what changed since last year takes hours. FilingLens
ingests 10-K, 10-Q and 8-K filings for large US companies straight from SEC EDGAR. It answers
questions with cited sources, writes "what changed" reports, and sends alerts.

> **Status: phase 3 (what changed and the quality gate).** The last three 10-Ks of each of 10
> companies are searchable, with their risk factors extracted by Claude, and every 10-K has a
> "what changed" comparison with the year before: new, removed and reworded risk factors,
> changed paragraphs and big moves in the numbers, explained in a cited report. Nothing reaches
> users without passing Write-Audit-Publish. `POST /ask` routes each question to numbers (SQL),
> text (filing excerpts) or both, and checks every number in the answer against its source.
> See [Roadmap](#roadmap).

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
```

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
→ `dbt_wap`; `xbrl_refresh` (daily) reloads the facts and also triggers `dbt_wap`.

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
FastAPI · Streamlit · GitHub Actions.

## Repository layout

```
config/        company lists, LLM models/prices, alert rules
src/filinglens/
  edgar/ storage/ parse/ embed/ llm/ extract/ changes/ copilot/ alerts/
  db/          migrations (numbered .sql) and connection helpers
dags/          Airflow DAGs
transform/     dbt project: seeds (concept map), snapshots (ref.company), models (gold), tests
app/           api.py (FastAPI), dashboard.py (Streamlit)
evals/         question set and eval runner (phase 1+)
tests/         unit/ and integration/
docker/        Dockerfiles and Postgres init
docs/          DECISIONS.md, DATA_MODEL.md
```

## Roadmap

| Phase | Scope | Status |
|---|---|---|
| 0 | Scaffold: compose stack, schema, CI | **done** |
| 1 | Thin slice: latest 10-K for 10 companies → sections → embeddings → cited text answers | **done** |
| 2 | XBRL numbers, company model (SCD2), dbt gold, semantic layer, router, number guard | **done** |
| 3 | 3 years of 10-Ks, risk extraction, change detector, Write-Audit-Publish | **done** |
| 4 | Dashboard, alerts, full API, feedback | next |
| 5 | 40+ evals, CI eval gate, 50 companies, cost and latency report | |
| 6 | Optional: Terraform on AWS | |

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
