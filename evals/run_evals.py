"""Run the FilingLens eval set.

    uv run python -m evals.run_evals retrieval      # free: local embeddings + SQL only
    uv run python -m evals.run_evals router --yes   # Haiku routing calls only (about $0.01)
    uv run python -m evals.run_evals e2e --yes      # full answers (prints a cost estimate)
    uv run python -m evals.run_evals changes        # free: reads the stored change detection

retrieval (decoupled, like Uber's QueryGPT evals): each step gets the correct inputs.
  - scope_ok:  rule-based company detection finds the expected ticker (text questions)
  - item@6:    a top-6 chunk (search given the expected ticker and year) is from an expected item
  - facts@6:   share of key facts found in the top-6 chunks
  - number_ok: the numbers query, given the expected company, metric and year, returns the
               expected value (within 0.5%)
router: route, tickers and metrics chosen by the LLM router, per question.
e2e: the full /ask flow. Text: guard pass, key facts, citations. Numbers: the expected value
appears in the answer and the answer passed the guard. Out of scope: declined without an
answer call. Plus cost and latency.
changes (decoupled, free): for each known new risk factor (verified by text search: in the new
Item 1A, absent from the previous one), did the detector label a risk containing its key
words `new`, and does the published what-changed report cite it?

nightly (the evals_nightly DAG): retrieval and changes, then e2e if its estimated cost fits
under --max-usd (default $2); one summary in evals/reports/<date>.md. Unchanged questions
over unchanged data are answered from the LLM cache, so a quiet night costs about $0.

Reports go to evals/reports/<date>-<mode>.md; `--save-baseline` writes evals/baseline.json.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

from filinglens.copilot.guard import parse_numbers
from filinglens.copilot.numbers import fetch_numbers
from filinglens.copilot.retrieve import search
from filinglens.copilot.scope import Scope, find_companies, load_companies
from filinglens.db.connection import connect
from filinglens.embed.embedder import get_embedder

EVALS = Path(__file__).parent
REPORTS = EVALS / "reports"
# Per answer, USD: about twice the measured averages (e2e reports of 2026-12-24/25: $0.011 to
# $0.013 per answer); the estimate also assumes every question needs a retry.
EST_COST = {"text": 0.025, "both": 0.03, "numbers": 0.012, "out_of_scope": 0.001}
EST_ROUTE_COST = 0.001
MAX_RUN_COST = 2.0  # ask the owner before anything bigger (build plan rule 3)
REL_TOL = Decimal("0.005")


ASK_TYPES = ("text", "numbers", "both", "out_of_scope")  # questions sent to /ask
GATE_METRICS = ("item_recall_at_6", "fact_recall_at_6", "number_accuracy")
GATE_MAX_DROP = 0.05  # build plan section 11: fail if retrieval recall drops > 5 points


def gate(summary: dict[str, Any], baseline: dict[str, Any]) -> list[str]:
    """Metrics that fell more than GATE_MAX_DROP below the saved baseline."""
    return [
        f"{m}: {summary[m]:.3f} vs baseline {baseline[m]:.3f}"
        for m in GATE_METRICS
        if m in baseline and summary[m] < baseline[m] - GATE_MAX_DROP
    ]


def load_questions(*kinds: str) -> list[dict[str, Any]]:
    data = yaml.safe_load((EVALS / "questions.yaml").read_text())
    return [q for q in data["questions"] if not kinds or q["type"] in kinds]


def _facts_in(facts: list[str], texts: list[str]) -> float:
    blob = " ".join(texts).lower()
    return sum(f.lower() in blob for f in facts) / len(facts) if facts else 1.0


def is_quarterly(q: dict[str, Any]) -> bool:
    """A question about a 10-Q: its text, or a quarterly figure."""
    return q.get("form") == "10-Q" or any("fiscal_period" in e for e in q.get("expect", []))


def expected_scope(q: dict[str, Any], company: Any) -> Scope:
    if q.get("form") == "10-Q":
        return Scope((company,), (q["fiscal_year"],), forms=("10-Q",),
                     quarters=(q["fiscal_period"],))  # fmt: skip
    return Scope((company,), (q["fiscal_year"],))


def _close(value: Decimal, expected: Decimal, half_ulp: Decimal = Decimal(0)) -> bool:
    return abs(value - expected) <= max(abs(expected) * REL_TOL, half_ulp)


def value_in_answer(answer: str, expected: dict[str, Any]) -> bool:
    """Does the answer state the expected value (in any format the guard understands)?"""
    target = Decimal(str(expected["value"]))
    for n in parse_numbers(answer):
        if expected["unit"] == "USD":
            scales = [1] if n.unit == "usd" else [1, Decimal("1e6"), Decimal("1e9")]
            if n.unit in ("usd", "bare") and any(
                _close(n.value * s, target, n.half_ulp * s) for s in scales
            ):
                return True
        elif n.unit in ("percent", "bare") and _close(n.value, target, n.half_ulp):
            return True
    return False


# ----------------------------------------------------------------------------- retrieval
def run_retrieval(k: int = 6) -> dict[str, Any]:
    embedder = get_embedder()
    text_rows, number_rows = [], []
    with connect(autocommit=True) as conn:
        companies = load_companies(conn)
        for q in load_questions("text"):
            detected = find_companies(q["question"], companies)
            scope = expected_scope(q, companies[q["ticker"]])
            hits = search(conn, embedder, q["question"], scope, k_per_company=k)
            text_rows.append(
                {
                    "id": q["id"],
                    "question": q["question"],
                    "scope_ok": detected[:1] == [q["ticker"]],
                    "item_hit": any(h.item in q["items"] for h in hits),
                    "facts": _facts_in(q["key_facts"], [h.text for h in hits]),
                    "top_items": [h.item for h in hits],
                }
            )
        for q in load_questions("numbers", "both"):
            for e in q["expect"]:
                quarters = [e["fiscal_period"]] if "fiscal_period" in e else []
                facts = fetch_numbers(
                    conn, [companies[q["ticker"]]], [e["metric"]],
                    fiscal_years=[e["fiscal_year"]], quarters=quarters,
                )  # fmt: skip
                got = next((f for f in facts if f.metric == e["metric"]), None)
                period = f"FY{e['fiscal_year']}" + (f" {quarters[0]}" if quarters else "")
                expected = Decimal(str(e["value"]))
                number_rows.append(
                    {
                        "id": q["id"],
                        "metric": f"{q['ticker']} {e['metric']} {period}",
                        "expected": float(expected),
                        "got": float(got.value) if got else None,
                        "number_ok": bool(got) and _close(got.value, expected),
                    }
                )
    n = len(text_rows)
    summary = {
        "questions": n + len(load_questions("numbers", "both")),
        "scope_accuracy": sum(r["scope_ok"] for r in text_rows) / n,
        "item_recall_at_6": sum(r["item_hit"] for r in text_rows) / n,
        "fact_recall_at_6": statistics.mean(r["facts"] for r in text_rows),
        "number_accuracy": sum(r["number_ok"] for r in number_rows) / len(number_rows),
    }
    return {"mode": "retrieval", "summary": summary, "rows": text_rows, "extra": number_rows}


# ----------------------------------------------------------------------------- router
def run_router() -> dict[str, Any]:
    from filinglens.copilot.router import route_question
    from filinglens.llm.client import LlmClient

    llm, rows = LlmClient(), []
    with connect(autocommit=True) as conn:
        for q in load_questions(*ASK_TYPES):
            plan = route_question(conn, llm, q["question"])
            want_metrics = {e["metric"] for e in q.get("expect", [])}
            tickers = [c.ticker for c in plan.companies]
            rows.append(
                {
                    "id": q["id"],
                    "question": q["question"],
                    "expected": q["type"],
                    "route": plan.route,
                    "route_ok": plan.route == q["type"],
                    "tickers_ok": q["type"] == "out_of_scope" or tickers == [q["ticker"]],
                    "metrics_ok": want_metrics <= set(plan.metrics),
                    "form_ok": q["type"] == "out_of_scope"
                    or ("10-Q" in plan.forms) == is_quarterly(q),
                    "metrics": plan.metrics,
                    "forms": plan.forms,
                    "source": plan.source,
                    "cost_usd": float(plan.cost_usd),
                }
            )
    n = len(rows)
    with_metrics = [
        r for r, q in zip(rows, load_questions(*ASK_TYPES), strict=True) if q.get("expect")
    ]
    summary = {
        "questions": n,
        "route_accuracy": sum(r["route_ok"] for r in rows) / n,
        "ticker_accuracy": sum(r["tickers_ok"] for r in rows) / n,
        "metric_accuracy": sum(r["metrics_ok"] for r in with_metrics) / len(with_metrics),
        "form_accuracy": sum(r["form_ok"] for r in rows) / n,
        "fallbacks": sum(r["source"] != "llm" for r in rows),
        "total_cost_usd": round(sum(r["cost_usd"] for r in rows), 4),
    }
    return {"mode": "router", "summary": summary, "rows": rows}


# ----------------------------------------------------------------------------- e2e
def run_e2e() -> dict[str, Any]:
    from filinglens.copilot.answer import answer_question
    from filinglens.llm.client import LlmClient

    embedder, llm, rows = get_embedder(), LlmClient(), []
    with connect(autocommit=True) as conn:
        for q in load_questions(*ASK_TYPES):
            r = answer_question(conn, llm, embedder, q["question"])
            kind = q["type"]
            row: dict[str, Any] = {
                "id": q["id"],
                "type": kind,
                "question": q["question"],
                "route": r.route,
                "verified": r.verified,
            }
            if kind in ("text", "both"):
                chunk_cites = [c for c in r.citations if c.kind == "chunk"]
                row["facts"] = _facts_in(q["key_facts"], [r.answer])
                form = q.get("form", "10-K")
                period = f"FY{q['fiscal_year']}" + (
                    f" {q['fiscal_period']}" if form == "10-Q" else ""
                )
                row["citations_ok"] = bool(chunk_cites) and all(
                    c.ticker == q["ticker"] and c.form == form and c.period == period
                    for c in chunk_cites
                )
                row["cited_expected_item"] = any(c.item in q["items"] for c in chunk_cites)
            if kind in ("numbers", "both"):
                row["numbers_ok"] = r.verified and all(
                    value_in_answer(r.answer, e) for e in q["expect"]
                )
            if kind == "out_of_scope":
                row["declined"] = r.route == "out_of_scope" and r.llm_calls == 1
            row |= {
                "llm_calls": r.llm_calls,
                "cost_usd": r.cost_usd,
                "latency_ms": r.latency_ms,
                "guard_errors": r.guard_errors,
            }
            rows.append(row)

    def rate(key: str, kinds: tuple[str, ...]) -> float:
        sel = [r for r in rows if r["type"] in kinds]
        return sum(bool(r[key]) for r in sel) / len(sel)

    answered = [r for r in rows if r["type"] != "out_of_scope"]
    n = len(rows)
    lat = sorted(r["latency_ms"] for r in answered)
    summary = {
        "questions": n,
        "route_accuracy": sum(r["route"] == r["type"] for r in rows) / n,
        "guard_pass_rate": rate("verified", ("text", "numbers", "both")),
        "key_fact_rate": statistics.mean(r["facts"] for r in rows if r["type"] in ("text", "both")),
        "citations_valid_rate": rate("citations_ok", ("text", "both")),
        "cited_expected_item_rate": rate("cited_expected_item", ("text", "both")),
        "number_accuracy": rate("numbers_ok", ("numbers", "both")),
        "out_of_scope_declined": rate("declined", ("out_of_scope",)),
        "retry_rate": sum(r["llm_calls"] > 2 for r in answered) / len(answered),
        "total_cost_usd": round(sum(r["cost_usd"] for r in rows), 4),
        "cost_per_answer_usd": round(sum(r["cost_usd"] for r in answered) / len(answered), 4),
        "latency_p50_ms": lat[len(lat) // 2],
        "latency_max_ms": lat[-1],
    }
    return {"mode": "e2e", "summary": summary, "rows": rows}


# ----------------------------------------------------------------------------- changes
_NEW_RISKS_SQL = """
SELECT cur.title, cur.summary
FROM silver.risk_changes rc JOIN silver.risk_factors cur ON cur.risk_id = rc.risk_id
WHERE rc.accession_no = %s AND rc.change_type = 'new'
"""


def _has_words(text: str, words: list[str]) -> bool:
    t = text.lower().replace("\u2019", "'")
    return all(w.lower() in t for w in words)


def run_changes() -> dict[str, Any]:
    rows = []
    with connect() as conn:
        companies = conn.execute("SELECT count(DISTINCT ticker) n FROM silver.filing_changes")
        n_companies = companies.fetchone()["n"]
        latest_reports = conn.execute(
            "SELECT count(*) n FROM silver.filing_changes fc JOIN silver.change_reports cr"
            " USING (accession_no) WHERE fc.fiscal_year = (SELECT max(f2.fiscal_year)"
            " FROM silver.filing_changes f2 WHERE f2.ticker = fc.ticker)"
        ).fetchone()["n"]
        for q in load_questions("changes"):
            fc = conn.execute(
                "SELECT accession_no, prior_fiscal_year FROM silver.filing_changes"
                " WHERE ticker = %s AND fiscal_year = %s",
                (q["ticker"], q["fiscal_year"]),
            ).fetchone()
            row = {"id": q["id"], "ticker": q["ticker"], "fiscal_year": q["fiscal_year"],
                   "compared": fc is not None, "detected": False, "in_report": False}  # fmt: skip
            if fc:
                row["compared"] = fc["prior_fiscal_year"] == q["prior_fiscal_year"]
                new = conn.execute(_NEW_RISKS_SQL, (fc["accession_no"],)).fetchall()
                row["detected"] = any(
                    _has_words(f"{r['title']} {r['summary']}", q["new_risk"]) for r in new
                )
                rep = conn.execute(
                    "SELECT report, citations FROM silver.change_reports WHERE accession_no = %s",
                    (fc["accession_no"],),
                ).fetchone()
                if rep:
                    cited = [c for c in rep["citations"].values()
                             if c.get("kind") == "risk" and c.get("change") == "new"]  # fmt: skip
                    titles = " | ".join(c.get("title") or "" for c in cited)
                    row["in_report"] = any(
                        _has_words(t, q["new_risk"]) for t in titles.split(" | ")
                    ) or _has_words(rep["report"], q["new_risk"])
            rows.append(row)
    n = len(rows) or 1
    summary = {
        "questions": len(rows),
        "new_risk_detected": sum(r["detected"] for r in rows) / n,
        "new_risk_in_report": sum(r["in_report"] for r in rows) / n,
        "latest_10k_reports": f"{latest_reports}/{n_companies}",
    }
    return {"mode": "changes", "summary": summary, "rows": rows}


# ----------------------------------------------------------------------------- reports
def _table(rows: list[dict[str, Any]]) -> list[str]:
    keys = list(dict.fromkeys(k for r in rows for k in r if k not in ("question", "guard_errors")))
    out = ["| " + " | ".join(keys) + " |", "|" + "---|" * len(keys)]
    for r in rows:
        cells = []
        for k in keys:
            v = r.get(k, "")
            cells.append(f"{v:.2f}" if isinstance(v, float) else str(v))
        out.append("| " + " | ".join(cells) + " |")
    return out


def write_report(result: dict[str, Any]) -> Path:
    REPORTS.mkdir(exist_ok=True)
    now = datetime.now(UTC)
    path = REPORTS / f"{now:%Y-%m-%d}-{result['mode']}.md"
    lines = [f"# Eval report: {result['mode']} ({now:%Y-%m-%d %H:%M} UTC)", "", "## Summary", ""]
    lines += [f"- **{k}**: {v:.3f}" if isinstance(v, float) else f"- **{k}**: {v}"
              for k, v in result["summary"].items()]  # fmt: skip
    lines += ["", "## Questions", "", *_table(result["rows"])]
    if result.get("extra"):
        lines += ["", "## Numbers (decoupled)", "", *_table(result["extra"])]
    failures = [r for r in result["rows"] if r.get("guard_errors")]
    if failures:
        lines += ["", "## Guard errors", ""]
        lines += [f"- {r['id']}: {'; '.join(r['guard_errors'])}" for r in failures]
    path.write_text("\n".join(lines) + "\n")
    return path


def e2e_estimate() -> float:
    qs = load_questions(*ASK_TYPES)
    # x2: a retry per question at most
    return len(qs) * EST_ROUTE_COST + sum(EST_COST[q["type"]] for q in qs) * 2


def run_nightly(max_usd: float = 2.0) -> tuple[Path, int]:
    """Retrieval (gated against the baseline), changes, and e2e when it fits the cap. Returns
    the summary report and an exit code (1 if the retrieval gate failed)."""
    results = [run_retrieval(), run_changes()]
    est = e2e_estimate()
    skipped = None
    if est <= min(max_usd, MAX_RUN_COST):
        results.append(run_e2e())
    else:
        skipped = f"e2e skipped: estimated ${est:.2f} is over the nightly cap ${max_usd:.2f}"
    for r in results:
        write_report(r)
    failed = gate(results[0]["summary"], json.loads((EVALS / "baseline.json").read_text()))
    now = datetime.now(UTC)
    lines = [f"# Nightly evals ({now:%Y-%m-%d %H:%M} UTC)", ""]
    lines += [f"- Retrieval gate: {'FAILED: ' + '; '.join(failed) if failed else 'passed'}"]
    if skipped:
        lines += [f"- {skipped}"]
    for r in results:
        lines += ["", f"## {r['mode']}", ""]
        lines += [f"- **{k}**: {v:.3f}" if isinstance(v, float) else f"- **{k}**: {v}"
                  for k, v in r["summary"].items()]  # fmt: skip
    details = ", ".join(f"{now:%Y-%m-%d}-{r['mode']}.md" for r in results)
    lines += ["", f"Details: {details}"]
    REPORTS.mkdir(exist_ok=True)
    path = REPORTS / f"{now:%Y-%m-%d}.md"
    path.write_text("\n".join(lines) + "\n")
    return path, 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="run_evals")
    p.add_argument("mode", choices=["retrieval", "router", "e2e", "changes", "nightly"])
    p.add_argument("--max-usd", type=float, default=2.0, help="nightly: cap for the e2e run")
    p.add_argument("--yes", action="store_true", help="confirm the run's LLM cost")
    p.add_argument("--save-baseline", action="store_true")
    p.add_argument(
        "--gate", action="store_true", help="retrieval: exit 1 on a drop > 5 points vs baseline"
    )
    args = p.parse_args(argv)
    if args.mode == "nightly":
        path, code = run_nightly(args.max_usd)
        print(f"report: {path}")
        return code
    if args.mode in ("router", "e2e"):
        qs = load_questions(*ASK_TYPES)
        est = e2e_estimate() if args.mode == "e2e" else len(qs) * EST_ROUTE_COST
        print(f"{args.mode}: {len(qs)} questions, estimated cost up to ${est:.2f}")
        if est > MAX_RUN_COST:
            print(f"refusing: over ${MAX_RUN_COST:.2f}; ask the owner first")
            return 2
        if not args.yes:
            print("re-run with --yes to spend it")
            return 1
        result = run_router() if args.mode == "router" else run_e2e()
    elif args.mode == "changes":
        result = run_changes()
    else:
        result = run_retrieval()
    print(json.dumps(result["summary"], indent=2))
    print(f"report: {write_report(result)}")
    if args.save_baseline and args.mode == "retrieval":
        (EVALS / "baseline.json").write_text(json.dumps(result["summary"], indent=2) + "\n")
    if args.gate and args.mode == "retrieval":
        baseline = json.loads((EVALS / "baseline.json").read_text())
        failed = gate(result["summary"], baseline)
        for f in failed:
            print(f"GATE FAILED: {f}")
        if failed:
            return 1
        print(f"gate passed: no metric more than {GATE_MAX_DROP * 100:.0f} points below baseline")
    return 0


if __name__ == "__main__":
    sys.exit(main())
