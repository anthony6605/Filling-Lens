# FilingLens

An AI copilot over SEC filings for investors and equity analysts.

A 10-K is often 100+ pages, and finding what changed since last year takes hours. FilingLens
ingests 10-K, 10-Q and 8-K filings for large US companies straight from SEC EDGAR. It answers
questions with cited sources, writes "what changed" reports, and sends alerts.

> **Status: phase 0 (scaffold).** The stack runs, the database schema exists and CI is set up.
> No filings are ingested yet. See [Roadmap](#roadmap).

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
```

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
| 1 | Thin slice: latest 10-K for 10 companies → sections → embeddings → cited text answers | next |
| 2 | XBRL numbers, company model (SCD2), dbt gold, semantic layer, router, number guard | |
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
