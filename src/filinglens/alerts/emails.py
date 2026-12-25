"""Plain-text alert emails. No LLM here: 8-K alerts use the filing's item codes, and 10-K
alerts reuse the published what-changed report (which already passed the guard)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from filinglens.alerts.rules import AlertConfig, Candidate

_REF_RE = re.compile(r"\b([rpsf]):([\w.:-]+)")
MAX_LIST = 8  # risk titles / sources listed in one email


@dataclass(frozen=True)
class Email:
    subject: str
    body: str


def _cut(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def _footer(cand: Candidate) -> str:
    return (
        f"\n--\nYou get this because {cand.ticker} is on the FilingLens watchlist "
        "(config/alerts.yaml)."
    )


def render_8k(cand: Candidate, cfg: AlertConfig) -> Email:
    amended = " (amendment)" if cand.form.endswith("/A") else ""
    labels = [f"{i} {cfg.item_label(i)}".strip() for i in cand.matched_items]
    subject = f"[FilingLens] {cand.ticker} {cand.form}{amended}: {'; '.join(labels)}"
    lines = [
        f"{cand.company} ({cand.ticker}) filed an {cand.form}{amended} on "
        f"{cand.filed_at:%Y-%m-%d}.",
        "",
        "Items that triggered this alert:",
        *[f"  {label}" for label in labels],
    ]
    others = [i for i in cand.items if i not in cand.matched_items]
    if others:
        lines += ["", f"Other items in the filing: {', '.join(others)}"]
    lines += [
        "",
        f"Read the filing: {cand.document_url}",
        f"All documents:   {cand.index_url}",
    ]
    return Email(subject=subject, body="\n".join(lines) + _footer(cand))


def _sources(report: str, citations: dict[str, Any]) -> list[str]:
    seen: list[str] = []
    for kind, ident in _REF_RE.findall(report):
        ref = f"{kind}:{ident}"
        if ref in citations and ref not in seen:
            seen.append(ref)
    out = []
    for ref in seen:
        c = citations[ref]
        if c.get("kind") == "stat":
            what = f"Item {c.get('item')}: paragraph counts"
        else:
            what = c.get("title") or c.get("section") or c.get("metric") or c.get("item") or ""
        out.append(f"  [{ref}] {_cut(str(what), 90)}\n        {c.get('sec_url') or ''}".rstrip())
    return out


def _pct(v: Any) -> str:
    return "n/a" if v is None else f"{float(v):.1f}%"


def _number_moves(moves: list[dict[str, Any]]) -> list[str]:
    """Margins and growth rates (all percentages), with the change in percentage points."""
    out = []
    for m in moves:
        line = f"  {m.get('label')}: {_pct(m.get('prior_value'))} -> {_pct(m.get('value'))}"
        change = m.get("change_pp")
        if change is not None:
            line += f" ({float(change):+.1f} pp)"
        out.append(line)
    return out


def render_periodic(cand: Candidate, cfg: AlertConfig) -> Email:
    ch = cand.changes or {}
    fy = ch.get("fiscal_year")
    fy_text = f" for fiscal {fy}" if fy else ""
    has_report = bool(ch.get("has_report"))
    subject = f"[FilingLens] {cand.ticker} filed its {cand.form}{fy_text}" + (
        ": what changed" if has_report else ""
    )
    lines = [f"{cand.company} ({cand.ticker}) filed a {cand.form} on {cand.filed_at:%Y-%m-%d}."]
    if has_report:
        prior = ch.get("prior_fiscal_year")
        lines += [
            "",
            f"WHAT CHANGED since the fiscal {prior} report",
            f"  Risk factors: {ch.get('new_risk_count', 0)} new, "
            f"{ch.get('removed_risk_count', 0)} removed, "
            f"{ch.get('rewritten_risk_count', 0)} rewritten",
            f"  Sections with changes: {ch.get('sections_changed', 0)}",
        ]
        new_titles = list(ch.get("new_risk_titles") or [])
        if new_titles:
            lines += ["", "New risk factors:"]
            lines += [f"  - {_cut(t, 140)}" for t in new_titles[:MAX_LIST]]
            if len(new_titles) > MAX_LIST:
                lines.append(f"  ... and {len(new_titles) - MAX_LIST} more")
        moves = list(ch.get("number_moves") or [])
        if moves:
            lines += ["", "Big moves in key numbers (from XBRL, via SQL):", *_number_moves(moves)]
        report = str(ch.get("report") or "").strip()
        citations = ch.get("report_citations") or {}
        lines += ["", "REPORT (every sentence cites its source)", "", report]
        sources = _sources(report, citations)
        if sources:
            lines += ["", "Sources:", *sources]
    else:
        lines += ["", cand.note or "No what-changed report for this filing."]
    lines += ["", f"Read the filing: {cand.document_url}", f"All documents:   {cand.index_url}"]
    return Email(subject=subject, body="\n".join(lines) + _footer(cand))


def render(cand: Candidate, cfg: AlertConfig) -> Email:
    return render_8k(cand, cfg) if cand.kind == "8-K" else render_periodic(cand, cfg)
