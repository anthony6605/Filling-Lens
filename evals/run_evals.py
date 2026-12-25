"""Run the FilingLens eval set.

    uv run python -m evals.run_evals retrieval      # free: local embeddings + SQL only
    uv run python -m evals.run_evals router --yes   # Haiku routing calls only (about $0.01)
    uv run python -m evals.run_evals e2e --yes      # full answers (prints a cost estimate)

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
EST_COST = {"text": 0.03, "both": 0.04, "numbers": 0.02, "out_of_scope": 0.001}  # upper, USD
EST_ROUTE_COST = 0.001
MAX_RUN_COST = 2.0  # ask the owner before anything bigger (build plan rule 3)
REL_TOL = Decimal("0.005")


def load_questions(*kinds: str) -> list[dict[str, Any]]:
    data = yaml.safe_load((EVALS / "questions.yaml").read_text())
    return [q for q in data["questions"] if not kinds or q["type"] in kinds]


def _facts_in(facts: list[str], texts: list[str]) -> float:
    blob = " ".join(texts).lower()
    return sum(f.lower() in blob for f in facts) / len(facts) if facts else 1.0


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
            scope = Scope((companies[q["ticker"]],), (q["fiscal_year"],))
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
                facts = fetch_numbers(
                    conn, [companies[q["ticker"]]], [e["metric"]], fiscal_years=[e["fiscal_year"]]
                )
                got = next((f for f in facts if f.metric == e["metric"]), None)
                expected = Decimal(str(e["value"]))
                number_rows.append(
                    {
                        "id": q["id"],
                        "metric": f"{q['ticker']} {e['metric']} FY{e['fiscal_year']}",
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
        for q in load_questions():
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
                    "metrics": plan.metrics,
                    "source": plan.source,
                    "cost_usd": float(plan.cost_usd),
                }
            )
    n = len(rows)
    with_metrics = [r for r, q in zip(rows, load_questions(), strict=True) if q.get("expect")]
    summary = {
        "questions": n,
        "route_accuracy": sum(r["route_ok"] for r in rows) / n,
        "ticker_accuracy": sum(r["tickers_ok"] for r in rows) / n,
        "metric_accuracy": sum(r["metrics_ok"] for r in with_metrics) / len(with_metrics),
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
        for q in load_questions():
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
                row["citations_ok"] = bool(chunk_cites) and all(
                    c.ticker == q["ticker"] and c.fiscal_year == q["fiscal_year"]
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


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="run_evals")
    p.add_argument("mode", choices=["retrieval", "router", "e2e"])
    p.add_argument("--yes", action="store_true", help="confirm the run's LLM cost")
    p.add_argument("--save-baseline", action="store_true")
    args = p.parse_args(argv)
    if args.mode in ("router", "e2e"):
        qs = load_questions()
        est = len(qs) * EST_ROUTE_COST
        if args.mode == "e2e":
            est += sum(EST_COST[q["type"]] for q in qs) * 2  # x2: a retry per question at most
        print(f"{args.mode}: {len(qs)} questions, estimated cost up to ${est:.2f}")
        if est > MAX_RUN_COST:
            print(f"refusing: over ${MAX_RUN_COST:.2f}; ask the owner first")
            return 2
        if not args.yes:
            print("re-run with --yes to spend it")
            return 1
        result = run_router() if args.mode == "router" else run_e2e()
    else:
        result = run_retrieval()
    print(json.dumps(result["summary"], indent=2))
    print(f"report: {write_report(result)}")
    if args.save_baseline and args.mode == "retrieval":
        (EVALS / "baseline.json").write_text(json.dumps(result["summary"], indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
