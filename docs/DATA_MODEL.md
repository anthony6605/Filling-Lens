# Data model

One PostgreSQL 16 database with pgvector. Schemas:

| Schema | Owner | Contents |
|---|---|---|
| `bronze` | migrations | `filing_manifest`: one row per filing (accession number), with download status |
| `silver` | migrations | `companies`, `filing_sections`, `chunks` (+ embeddings), `financial_facts`, `risk_factors`; change detector: `filing_changes`, `section_changes`, `risk_changes`, `number_moves`, `change_reports` |
| `audit` | pipeline / dbt | Write-Audit-Publish staging: `filing_sections`, `chunks`, `risk_extractions`, `risk_factors`, `change_reports` (pipeline), and every dbt model while it is built and tested |
| `gold` | dbt | `fct_financials`, `fct_financials_annual`, `metricflow_time_spine` (phase 2); `fct_risk_profile`, `mart_filing_changes` (phase 3); `mart_company_snapshot` (phase 4) |
| `ref` | dbt / pipeline | `company_snapshot` + `company` view (SCD2, dbt), `concept_map` (dbt seed), `fiscal_calendar` (pipeline) |
| `ops` | migrations | `llm_calls`, `llm_cache`, `answers`, `feedback`, `alerts` (phase 4), `llm_batches`, `llm_batch_requests` (phase 5), `lineage_events` (phase 6), `pipeline_runs`, `rate_limits`, `schema_migrations` |

Raw files live in object storage, not in Postgres:
- `bronze/filings/<cik>/<accession>/<primary_document>`
- `bronze/xbrl/<cik>/<yyyy-mm-dd>.json`
- `cache/sec/...`: every SEC response, with its `fetched-at` metadata

On AWS (phase 6, D-053) the same bucket also holds:
- `releases/<sha>.tar.gz` and `releases/current`: the code the server runs (`git archive`)
- `seed/filinglens.dump`: a `pg_dump -Fc` the server restores once into an empty database
- `backups/filinglens-<yyyy-mm-dd>.dump`: nightly `pg_dump -Fc`, deleted after 14 days

## Keys and idempotency

| Table | Natural key | Notes |
|---|---|---|
| `bronze.filing_manifest` | `accession_no` | every load upserts on it, so re-runs are safe |
| `silver.filing_sections` | (`accession_no`, `item`) | |
| `silver.chunks` | (`section_id`, `ordinal`) | filter columns (`cik`, `fiscal_year`, `fiscal_period`, `form`, `item`, `accession_no`) are copied in so vector search filters before ranking |
| `silver.financial_facts` | (`cik`, `concept`, `unit`, `period_start`, `period_end`) | `NULLS NOT DISTINCT`, so instant facts (no `period_start`) dedupe too; the most recently filed value wins |

| `silver.risk_factors` | `risk_id` | replaced per filing on publish; `ordinal` is the order in Item 1A |
| `silver.filing_changes` | `accession_no` (the newer 10-K) | one comparison per 10-K with its previous 10-K; children cascade |
| `ref.fiscal_calendar` | (`cik`, `fiscal_year`, `fiscal_period`) | rebuilt per company with its facts |
| `gold.fct_financials` | (`cik`, `fiscal_year`, `fiscal_period`) | tested unique by dbt |
| `gold.fct_risk_profile` | (`ticker`, `fiscal_year`) | one row per published 10-K |
| `gold.mart_filing_changes` | `accession_no` | one row per compared 10-K |
| `gold.mart_company_snapshot` | `ticker` | one row per company (current CIK), tested unique |
| `ops.alerts` | `accession_no` | UNIQUE: never two alerts for one filing |
| `ops.feedback` | `feedback_id` | many per answer; `answer_id` must exist in `ops.answers` |
| `ops.llm_batches` | `batch_id` (Anthropic's id) | one row per Message Batch |
| `ops.llm_batch_requests` | (`batch_id`, `request_hash`) | the requests of a batch; children cascade |

## Fiscal periods (phase 2)

`ref.fiscal_calendar` lists the periods each company reported: FY rows from 10-Ks, Q1-Q3
from 10-Qs, with exact start and end dates. A fiscal year is named for the calendar year it
ends in, except that a year ending January 1-7 belongs to the year before (J&J's year ending
2023-01-01 is FY2022). `silver.financial_facts.fiscal_year` and `fiscal_period` are derived
from each fact's own dates, never from the SEC's `fy`/`fp` fields, which describe the filing
that repeated the value. `fiscal_period` is FY, Q1-Q4 (Q4 only for standalone fourth-quarter
values) or NULL (year-to-date and other lengths).

## Financial metrics (phase 2)

`ref.concept_map` (a dbt seed) lists, per metric, the XBRL concepts in priority order. For each
company and period, `gold.fct_financials` takes the highest-priority concept with a value, then
computes margins (fractions of total revenue), year-over-year growth (fractions) and margin
changes (percentage points). `lineage` (jsonb) records the concept and filing behind each
metric. Metrics a company doesn't report are NULL. See D-024.

The semantic layer (MetricFlow, `transform/models/marts/fct_financials.yml`) is defined on
`gold.fct_financials_annual`; its metric names are the only ones the router can choose.

## Write-Audit-Publish (phase 3)

Filing status in `bronze.filing_manifest`: `listed` -> `downloaded` -> `staged` (parsed into
the audit tables, risk factors extracted) -> `parsed` (audited and published to silver) or
`failed` (unreadable, or blocked by the audit; `error` says why, and the staged rows stay in
`audit` for inspection). The audit checks: items 1A and 7 present with at least 2,000
characters, chunks and embeddings for every searchable section, a successful extraction with at
least 3 risk factors, every risk factor valid against the pydantic schema, and every chunk it
cites present in the same filing. See D-030.

dbt: `filinglens wap` builds every model and seed into `audit`, runs every test (including a
20% row-count shrink limit), and only then moves the relations into `gold`/`ref` in one
transaction. See D-031.

## What changed (phase 3)

For each published 10-K and the company's previous one (`silver.filing_changes`):
- `section_changes`: paragraphs added, removed or rewritten in items 1, 1A, 3, 7, 7A (counts of
  unchanged paragraphs are in `filing_changes.section_stats`);
- `risk_changes`: each risk factor matched across years: `new`, `removed`, `rewritten`
  (same risk, reworded heading) or `unchanged`;
- `number_moves`: margin changes of 2+ percentage points and revenue-growth changes of 10+
  points, with the fact ids behind them;
- `change_reports`: the LLM's explanation, only if it passed the guard.
`gold.mart_filing_changes` joins them per filing; `gold.fct_risk_profile` counts risk factors
per company and year by category, with new/removed/rewritten counts. The semantic layer adds
`risk_count`, `new_risk_count` and `removed_risk_count` (`transform/models/marts/changes.yml`).

## Product (phase 4)

- `gold.mart_company_snapshot`: per company, the latest fiscal year with numbers (revenue,
  net income, margins, revenue growth), the latest risk profile (count, new, removed) and the
  latest 10-K with a what-changed comparison. `GET /companies` adds the newest filing date per
  form and the alerts of the last 30 days live (D-037).
- `ops.alerts`: one row per filing that triggered an alert: `kind` (`8-K` or `periodic`), the
  matched 8-K `items`, the email `subject` and `body` as sent, `recipients`, `channel`
  (`smtp` or `log`), `status` (`pending` → `sent`, or `failed` with `error` and `attempts`).
- `ops.feedback`: thumbs up/down (`rating` +1/-1) and an optional comment per `/ask` answer.

## 10-Qs and batches (phase 5)

- 10-Q sections are keyed by part and item: `I-1` (financial statements), `I-2` (MD&A),
  `I-3`, `I-4`, `II-1`, `II-1A` (risk factors), ... `II-6`. 10-K items keep their plain keys
  (`1A`, `7`). Chunks of a 10-Q carry `fiscal_period` `Q1`-`Q3` (10-K chunks: `FY`), so a
  search can pick one quarter. 10-Qs have no `risk_extractions` / `risk_factors` (D-040).
- `section.method` is `heading`, or `fallback` for a section found by running title or by page
  from a cross-reference index (D-050), or `reference` for an item filled from the caption or
  pages it incorporates by reference (D-052). `section.source_doc` names the exhibit the text
  came from (Wells Fargo's and IBM's annual reports, Exhibit 13); NULL means the primary
  document. Citations link to `coalesce(source_doc, primary_doc)`.
- `bronze.filing_manifest.exhibit_docs`: file names of the filing's EX-13 documents (empty:
  none), stored next to the primary document under `bronze/filings/<cik>/<accession>/`;
  `exhibits_checked_at`: when the filing index was read (NULL: not yet).
- `ops.llm_batches`: one row per Message Batch: `task`, `n_requests`, `status`
  (`in_progress` → `ended` → `collected`, or `canceled`), `succeeded`, `failed`, `cost_usd`
  (at the batch price), submit/end/collect times.
- `ops.llm_batch_requests`: each request's `request_hash` (its `custom_id`, and the key it is
  cached under in `ops.llm_cache`), `task`, `prompt_version`, `model` and `accession_no`, so
  `filinglens batch collect` can store results after a restart.
- `ops.llm_calls.batch_id`: set on calls answered by a batch (D-042).

## Companies and CIKs

`silver.companies` has one row per filer CIK, refreshed from the submissions API. A ticker
can have several: the current registrant and predecessors whose filings it inherits (XOM:
CIK 2115436 current, 34088 predecessor). Filings, sections and chunks keep the CIK of the
filer; search filters on all CIKs of a ticker.

## Indexes

- `silver.chunks`: HNSW on `embedding` (cosine) and a b-tree on (`cik`, `fiscal_year`).
- `silver.financial_facts`: (`cik`, `fiscal_year`, `concept`) and a partial index on
  (`cik`, `fiscal_period`, `fiscal_year`) for labelled facts.
- `bronze.filing_manifest`: (`cik`, `form`, `filed_at desc`) and `status`.
- Search sets `hnsw.iterative_scan = strict_order` so filtered HNSW scans still return k rows.

## Embedding dimension

`silver.chunks.embedding` is `vector(384)` to match the default model `BAAI/bge-small-en-v1.5`.
Changing to a model with another dimension needs a new migration and a re-embed.

The source of truth is `src/filinglens/db/migrations/` for tables the pipeline owns and
`transform/` (dbt) for `gold` and the dbt-owned `ref` objects.

## Lineage (phase 6)

`ops.lineage_events`: one row per OpenLineage event Airflow sends (D-054), keyed by
`(run_id, job_name, event_type, event_time)` so a resent event is ignored. `job_name` is
`<dag_id>.<task_id>` for a task (`parent_job_name` = the DAG) or `<dag_id>` for a DAG run.
`inputs` and `outputs` are `[{namespace, name}]` as declared in `dags/lineage_datasets.py`:

| Dataset | namespace | name |
|---|---|---|
| Postgres table | `postgres://postgres:5432` | `filinglens.<schema>.<table>` |
| Object prefix | `s3://<bucket>` | `bronze/filings`, `bronze/xbrl`, `cache/sec` |
| SEC API | `https://data.sec.gov`, `https://www.sec.gov` | `submissions`, `api/xbrl/companyfacts`, `Archives/edgar/data` |

`payload` is the event as received. Rows older than `LINEAGE_RETENTION_DAYS` (30) are deleted
by the receiver, at most once an hour.
