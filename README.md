# FilingLens

An AI copilot over SEC filings for investors and equity analysts.

A 10-K is often 100+ pages, and finding what changed since last year takes hours. FilingLens
ingests 10-K, 10-Q and 8-K filings for large US companies straight from SEC EDGAR. It answers
questions with cited sources, writes "what changed" reports, and sends alerts.

> **Status: all phases (0-6) done.** 50 of the largest S&P 500 companies: the last three 10-Ks
> and three 10-Qs of each are searchable, with risk factors extracted by Claude, a "what
> changed" comparison with the year before and a cited report, and XBRL numbers for all 50.
> A Streamlit dashboard and a full API serve it, email alerts go out for watchlist filings,
> and Airflow reports task lineage with OpenLineage. A 48-question eval set gates CI. Nothing
> reaches users without passing Write-Audit-Publish, and every number comes from SQL. The AWS
> deployment (Terraform) is written and checked but has not been applied. See [Roadmap](#roadmap).

![The Ask tab: a cited, verified answer about NVIDIA's Data Center revenue](docs/images/dashboard-ask.png)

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

## How an answer is checked

Before an answer is returned, the guard (`src/filinglens/copilot/guard.py`, D-055) checks it:

- every cited id (`[c:…]` excerpt, `[f:…]` SQL fact, `[r:…]` change) was given to the model;
- every sentence that states a fact has its own citation (headings, list intros and sentences
  about what the sources don't say are exempt; a list takes its intro line's citation);
- every number matches a cited fact of the metric the sentence names ("net margin was 46.8%"
  can't cite operating margin), or a number with the same unit in a cited excerpt ("46%" isn't
  supported by "46 stores"). A number that is only in the question doesn't count.

If the answer fails, the model gets the errors and one retry. If the retry fails too, the
answer is returned with `verified: false` and the dashboard marks it **Unverified**; it is not
replaced. What-changed reports go through the same checks, and one that fails twice is not
published.

## Results

**300 filings (150 10-Ks, 150 10-Qs) of all 50 companies searchable, $0.0046 per filing to
load and $0.0115 per answer** (2026-12-27 backfill and evals):

| Eval | Questions | Result |
|---|---|---|
| Retrieval (free, CI-gated) | 38 | scope 100%, right item in top 6: 100%, key facts in top 6: 97.6%, numbers 100% |
| End to end (Claude) | 41 | route 100%, guard passed 100%, citations valid 100%, numbers 100%, key facts in the answer 96% |

The end-to-end scores are from the guard before D-055. Replaying those cached answers through
the stricter guard, 17 of 38 fail its per-sentence citation rule (correct answers that cite
once at the end of a bullet); the live eval has not been rerun. Details, costs and latency:
[docs/HOW_IT_WORKS.md](docs/HOW_IT_WORKS.md#phase-5-how-it-works) and
[docs/TESTING.md](docs/TESTING.md).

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
docs/          HOW_IT_WORKS.md, TESTING.md, DECISIONS.md, DATA_MODEL.md, images/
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

## Documentation

| File | What's in it |
|---|---|
| [docs/HOW_IT_WORKS.md](docs/HOW_IT_WORKS.md) | how each phase works: pipeline, numbers, change detection, API and dashboard, scale, AWS, lineage |
| [docs/TESTING.md](docs/TESTING.md) | what was tested in each phase, what wasn't, and known limits |
| [docs/DECISIONS.md](docs/DECISIONS.md) | every design decision and deviation from the plan (D-001 to D-055) |
| [docs/DATA_MODEL.md](docs/DATA_MODEL.md) | every schema and table |
