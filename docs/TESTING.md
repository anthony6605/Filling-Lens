# Test history

What was tested at the end of each phase, and what wasn't. Test counts are the totals at
that time. Newest first: the guard changes of 2026-12-28 at the top, then phases 0 to 6.

## Guard fixes (2026-12-28, D-055)

Four kinds of answer used to be marked verified. Each got a failing test first, then the fix:

| Gap | Example | Now |
|---|---|---|
| A factual sentence without a citation, when another sentence has one | "Net sales were $391,035 million [c:101]. It depends on suppliers in Asia." | fails: every factual sentence needs its own citation |
| A number whose unit differs from the source's | "46%" with only "46 stores" in the cited chunk | fails: units must match (rounding still allowed) |
| A number cited to a fact of another metric | "Net margin was 46.8% [f:MSFT:operating_margin:FY2026]" | fails, and says the fact is operating margin |
| A number that appears only in the question | "Was the operating margin above 40%?" → "… above 40%." | fails: the guard no longer reads the question |

**Tested**
- 446 tests in total (unit + integration), all passing; ruff clean. The guard's unit tests went
  from 38 to 82, and an integration test runs the question case through `answer_question`
  with a fake Claude: the answer comes back `verified: false`.
- **The cached evals, re-graded for free.** Every e2e eval question (41) and every published
  what-changed report (60) was replayed through the real code against the LLM cache, with the
  old guard steering (so each request was the one already cached) and a client that raises on
  any cache miss. Each final answer was then checked by both guards. No request reached the API
  (paid calls in `ops.llm_calls`: 273 before and after).
- The first replay found three kinds of false alarm on good answers, all fixed (with tests)
  before the final count:
  - tables as the parser stores them: `57 | %` and `$ | 193,479` keep the unit in the next
    cell, and a percent-of-revenue table marks only its first row with `%`;
  - one unit after two numbers: "increased 8 and 40 basis points";
  - "operating income as a percentage of net sales" read as net sales rather than operating
    margin;
  - abbreviations that cut a sentence in two ("Gregory E. Abel", "U.S.", "Warner Bros."), and
    lists whose citation is on the line that introduces them ("…driven by [c:401]:").
- The new number, unit and metric rules caught no real error in the cached answers: every flag
  they raised was one of the false alarms above.

**Good answers that now fail** (in the final replay):

| | Passed the old guard | Fail the new one | Why |
|---|---|---|---|
| Ask answers (e2e eval) | 38 | 17 | all on the per-sentence citation rule |
| What-changed reports | 60 | 2 | the same rule |

The answers are correct; their citation comes once, at the end of a bullet or paragraph,
covering the sentences before it ("- **Single-source suppliers:** Some components come from
single or limited sources. … [c:5]"). Answers that fail: q01, q02, q03, q05, q06, q08, q09,
q13, q14, q15, q20, q22, q25, b01, b02, b03, b04.

**Not tested yet**
- The live e2e eval with the new guard: each of the 17 would make one more Claude call (the
  retry with the guard's errors), and whether the retry fixes it is unknown. The 2026-12-27
  scores in the README are from the old guard.
- The prompt (`answer_v3`) still says "cite every claim", not "cite every sentence".

## Phase 0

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

## Phase 1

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

## Phase 2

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

## Phase 3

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

## Phase 4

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

## Phase 5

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

## Phase 6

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

## Phase 6: lineage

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
