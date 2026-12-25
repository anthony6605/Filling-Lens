# Data model

One PostgreSQL 16 database with pgvector. Schemas:

| Schema | Owner | Contents |
|---|---|---|
| `bronze` | migrations | `filing_manifest`: one row per filing (accession number), with download status |
| `silver` | migrations | `companies`, `filing_sections`, `chunks` (+ embeddings), `financial_facts`, `risk_factors` |
| `audit` | pipeline / dbt | staging copies of new data, checked before publishing (Write-Audit-Publish) |
| `gold` | dbt | `fct_financials`, `fct_risk_profile`, `mart_filing_changes`, `mart_company_snapshot` |
| `ref` | dbt | `company` (SCD2 snapshot), `fiscal_calendar`, `concept_map` |
| `ops` | migrations | `llm_calls`, `llm_cache`, `answers`, `feedback`, `pipeline_runs`, `rate_limits`, `schema_migrations` |

Raw files live in object storage, not in Postgres:
- `bronze/filings/<cik>/<accession>/<primary_document>`
- `bronze/xbrl/<cik>/<yyyy-mm-dd>.json`

## Keys and idempotency

| Table | Natural key | Notes |
|---|---|---|
| `bronze.filing_manifest` | `accession_no` | every load upserts on it, so re-runs are safe |
| `silver.filing_sections` | (`accession_no`, `item`) | |
| `silver.chunks` | (`section_id`, `ordinal`) | filter columns (`cik`, `fiscal_year`, `fiscal_period`, `form`, `item`, `accession_no`) are copied in so vector search filters before ranking |
| `silver.financial_facts` | (`cik`, `concept`, `unit`, `period_start`, `period_end`) | `NULLS NOT DISTINCT`, so instant facts (no `period_start`) dedupe too; the most recently filed value wins |

## Companies and CIKs

`silver.companies` has one row per filer CIK, refreshed from the submissions API. A ticker
can have several: the current registrant and predecessors whose filings it inherits (XOM:
CIK 2115436 current, 34088 predecessor). Filings, sections and chunks keep the CIK of the
filer; search filters on all CIKs of a ticker.

## Indexes

- `silver.chunks`: HNSW on `embedding` (cosine) and a b-tree on (`cik`, `fiscal_year`).
- `bronze.filing_manifest`: (`cik`, `form`, `filed_at desc`) and `status`.
- Search sets `hnsw.iterative_scan = strict_order` so filtered HNSW scans still return k rows.

## Embedding dimension

`silver.chunks.embedding` is `vector(384)` to match the default model `BAAI/bge-small-en-v1.5`.
Changing to a model with another dimension needs a new migration and a re-embed.

The source of truth is `src/filinglens/db/migrations/`.
