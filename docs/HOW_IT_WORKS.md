# How FilingLens works, phase by phase

What each phase of the build added and how it works. The README has the overview;
[TESTING.md](TESTING.md) has what was tested in each phase.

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
   `claude-sonnet-5-6` (effort low). The guard (see "How an answer is checked" in the README)
   rejects an answer that cites a chunk it wasn't given, has a factual sentence without its own
   citation, or contains a number that isn't in what it cites. The model gets the errors and
   one retry; if the retry fails too, the answer is returned with `verified: false` and the
   dashboard marks it Unverified. Nothing is replaced: the user sees the answer and the
   warning.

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
   "$331.8 billion" for 331,839 million, and of the metric the sentence names), or a number
   with the same unit in a cited excerpt (D-055).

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

**Deploys.** The server never clones the repo from GitHub: `make cloud-deploy` uploads
`git archive HEAD` (committed files only, pushed or not) to S3 and runs `/usr/local/bin/filinglens-deploy` on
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

## Phase 6: lineage with OpenLineage (D-054)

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
