"""Run the FilingLens eval set.

    uv run python -m evals.run_evals retrieval      # free: local embeddings + SQL only
    uv run python -m evals.run_evals e2e --yes      # calls Claude (prints a cost estimate)

retrieval (decoupled, like Uber's QueryGPT evals): each step gets the correct inputs.
  - scope_ok:  company detection from the question alone finds the expected ticker
  - item@6:    a top-6 chunk (search given the expected ticker and year) is from an expected item
  - facts@6:   share of key facts found in the top-6 chunks
e2e: full /ask flow: guard pass rate, key facts in the answer, citations from the expected
company and items, cost and latency.

Reports go to evals/reports/<date>-<mode>.md; `--save-baseline` writes evals/baseline.json.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from filinglens.copilot.retrieve import search
from filinglens.copilot.scope import Scope, find_companies, load_companies
from filinglens.db.connection import connect
from filinglens.embed.embedder import get_embedder

EVALS = Path(__file__).parent
REPORTS = EVALS / "reports"
EST_COST_PER_ANSWER = 0.03  # USD, upper estimate for Sonnet 5.6 with ~4k tokens of context
MAX_RUN_COST = 2.0  # ask the owner before anything bigger (build plan rule 3)


def load_questions(kind: str = "text") -> list[dict[str, Any]]:
    data = yaml.safe_load((EVALS / "questions.yaml").read_text())
    return [q for q in data["questions"] if q["type"] == kind]


def _facts_in(facts: list[str], texts: list[str]) -> float:
    blob = " ".join(texts).lower()
    return sum(f.lower() in blob for f in facts) / len(facts) if facts else 1.0


def run_retrieval(k: int = 6) -> dict[str, Any]:
    embedder = get_embedder()
    rows = []
    with connect(autocommit=True) as conn:
        companies = load_companies(conn)
        for q in load_questions():
            detected = find_companies(q["question"], companies)
            scope = Scope((companies[q["ticker"]],), (q["fiscal_year"],))
            hits = search(conn, embedder, q["question"], scope, k_per_company=k)
            rows.append(
                {
                    "id": q["id"],
                    "question": q["question"],
                    "scope_ok": detected[:1] == [q["ticker"]],
                    "item_hit": any(h.item in q["items"] for h in hits),
                    "facts": _facts_in(q["key_facts"], [h.text for h in hits]),
                    "top_items": [h.item for h in hits],
                }
            )
    n = len(rows)
    summary = {
        "questions": n,
        "scope_accuracy": sum(r["scope_ok"] for r in rows) / n,
        "item_recall_at_6": sum(r["item_hit"] for r in rows) / n,
        "fact_recall_at_6": statistics.mean(r["facts"] for r in rows),
    }
    return {"mode": "retrieval", "summary": summary, "rows": rows}


def run_e2e() -> dict[str, Any]:
    from filinglens.copilot.answer import answer_question
    from filinglens.llm.client import LlmClient

    embedder, llm, rows = get_embedder(), LlmClient(), []
    with connect(autocommit=True) as conn:
        for q in load_questions():
            r = answer_question(conn, llm, embedder, q["question"])
            rows.append(
                {
                    "id": q["id"],
                    "question": q["question"],
                    "verified": r.verified,
                    "facts": _facts_in(q["key_facts"], [r.answer]),
                    "citations_ok": bool(r.citations)
                    and all(
                        c.ticker == q["ticker"] and c.fiscal_year == q["fiscal_year"]
                        for c in r.citations
                    ),
                    "cited_expected_item": any(c.item in q["items"] for c in r.citations),
                    "llm_calls": r.llm_calls,
                    "cost_usd": r.cost_usd,
                    "latency_ms": r.latency_ms,
                    "guard_errors": r.guard_errors,
                }
            )
    n = len(rows)
    lat = sorted(r["latency_ms"] for r in rows)
    summary = {
        "questions": n,
        "guard_pass_rate": sum(r["verified"] for r in rows) / n,
        "key_fact_rate": statistics.mean(r["facts"] for r in rows),
        "citations_valid_rate": sum(r["citations_ok"] for r in rows) / n,
        "cited_expected_item_rate": sum(r["cited_expected_item"] for r in rows) / n,
        "retry_rate": sum(r["llm_calls"] > 1 for r in rows) / n,
        "total_cost_usd": round(sum(r["cost_usd"] for r in rows), 4),
        "cost_per_answer_usd": round(sum(r["cost_usd"] for r in rows) / n, 4),
        "latency_p50_ms": lat[n // 2],
        "latency_max_ms": lat[-1],
    }
    return {"mode": "e2e", "summary": summary, "rows": rows}


def write_report(result: dict[str, Any]) -> Path:
    REPORTS.mkdir(exist_ok=True)
    now = datetime.now(UTC)
    path = REPORTS / f"{now:%Y-%m-%d}-{result['mode']}.md"
    lines = [f"# Eval report: {result['mode']} ({now:%Y-%m-%d %H:%M} UTC)", "", "## Summary", ""]
    lines += [f"- **{k}**: {v:.3f}" if isinstance(v, float) else f"- **{k}**: {v}"
              for k, v in result["summary"].items()]  # fmt: skip
    lines += ["", "## Questions", ""]
    keys = [k for k in result["rows"][0] if k not in ("question", "guard_errors")]
    lines.append("| " + " | ".join(keys) + " |")
    lines.append("|" + "---|" * len(keys))
    for r in result["rows"]:
        cells = [f"{r[k]:.2f}" if isinstance(r[k], float) else str(r[k]) for k in keys]
        lines.append("| " + " | ".join(cells) + " |")
    path.write_text("\n".join(lines) + "\n")
    return path


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="run_evals")
    p.add_argument("mode", choices=["retrieval", "e2e"])
    p.add_argument("--yes", action="store_true", help="confirm the e2e run's LLM cost")
    p.add_argument("--save-baseline", action="store_true")
    args = p.parse_args(argv)
    if args.mode == "e2e":
        est = len(load_questions()) * EST_COST_PER_ANSWER * 2  # x2: a retry per question at most
        print(f"e2e: {len(load_questions())} questions, estimated cost up to ${est:.2f}")
        if est > MAX_RUN_COST:
            print(f"refusing: over ${MAX_RUN_COST:.2f}; ask the owner first")
            return 2
        if not args.yes:
            print("re-run with --yes to spend it")
            return 1
        result = run_e2e()
    else:
        result = run_retrieval()
    print(json.dumps(result["summary"], indent=2))
    print(f"report: {write_report(result)}")
    if args.save_baseline and args.mode == "retrieval":
        (EVALS / "baseline.json").write_text(json.dumps(result["summary"], indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
