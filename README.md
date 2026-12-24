# FilingLens

An AI copilot over SEC filings for investors and equity analysts.

A 10-K is often 100+ pages, and finding what changed since last year takes hours. FilingLens
ingests 10-K, 10-Q and 8-K filings for large US companies straight from SEC EDGAR. It answers
questions with cited sources, writes "what changed" reports, and sends alerts.

> **Status: phase 1 (thin slice).** The latest 10-K of each of 10 companies is downloaded from
> EDGAR, split into Items, embedded, and searchable. `POST /ask` answers text questions with
> citations that link to the exact section on sec.gov. No numbers from XBRL yet (phase 2).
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
make ingest       # latest 10-K for the 10 dev companies: about 20 SEC requests, no LLM cost
```

Ask a question (needs `ANTHROPIC_API_KEY` in `.env`; about $0.013 per new answer, repeats are
served from the LLM cache for free):

```bash
curl -s -X POST localhost:8020/ask -H 'Content-Type: application/json' \
  -d '{"question": "What does Apple say about supply-chain risk in its latest 10-K?"}'
```

The response has the answer, `verified` (the guard's verdict), the companies and fiscal years
it used, the cost, and one citation per chunk with a link to the section on sec.gov.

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
dbt + MetricFlow (phase 2) · sentence-transformers `bge-small-en-v1.5` (phase 1) ·
Claude API: `claude-haiku-5-5` for routing and extraction, `claude-sonnet-5-6` for answers ·
FastAPI · Streamlit · GitHub Actions.

## Repository layout

```
config/        company lists, LLM models/prices, alert rules
src/filinglens/
  edgar/ storage/ parse/ embed/ llm/ extract/ changes/ copilot/ alerts/
  db/          migrations (numbered .sql) and connection helpers
dags/          Airflow DAGs
transform/     dbt project (phase 2)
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
| 2 | XBRL numbers, company model (SCD2), dbt gold, semantic layer, router, number guard | next |
| 3 | 3 years of 10-Ks, risk extraction, change detector, Write-Audit-Publish | |
| 4 | Dashboard, alerts, full API, feedback | |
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
