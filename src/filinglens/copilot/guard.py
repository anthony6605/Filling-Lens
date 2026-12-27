"""Checks on an answer before it is returned.

1. Every cited id must be in the context: chunks ([c:123]) and facts from the numbers table
   ([f:MSFT:operating_margin:FY2026]). What-changed reports (check_report) cite risk factors
   ([r:3]), changed paragraphs ([p:7]) and section statistics ([s:1]) the same way.
2. An answer must cite something, unless it is the "not answered" reply.
3. No made-up numbers. Every number in a sentence must either
   - match a fact cited in that sentence (or, failing that, a fact cited elsewhere in the
     answer), allowing for formatting: $331.8 billion, $331,839 million and 331,839 all match
     a value of 331,839,000,000; 46.8% matches 46.78%; or
   - appear word for word in a chunk cited in that sentence (or in any cited chunk if the
     sentence cites none).
   Labels are not facts and are skipped: "Item 1A", "Form 10-K", "FY2025", "fiscal 2025",
   bare years such as "2025", and dates ("the year ended June 30, 2026").
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Protocol

NOT_ANSWERED = "The filings provided do not answer this."

_BRACKET_RE = re.compile(r"\[([^\[\]]*\b[cfprs]:[^\[\]]*)\]")
_CHUNK_REF_RE = re.compile(r"\bc:(\d+)\b")
_SOURCE_REF_RE = re.compile(r"\b([cprs]:\d+)\b")
_FACT_REF_RE = re.compile(
    r"\bf:[A-Z][A-Z0-9.\-]*:[a-z_]+:FY\d{4}(?:Q[1-4])?(?:-FY\d{4}(?:Q[1-4])?)?(?![\w-])"
)
# A number with an optional currency sign, scale word and percent/points unit.
_NUM_RE = re.compile(
    r"(?<![\w.])(?P<neg>[-\u2212\u2013])?(?P<cur>\$)?\s?(?P<num>\d[\d,]*(?:\.\d+)?)"
    r"(?:\s?(?P<scale>trillion|billion|million|thousand|tn|bn|mn|(?-i:[TBMK]))(?![A-Za-z]))?"
    r"(?:\s?(?P<unit>%|percentage\s+points?|basis\s+points?|bps|points?|pts?|pp|percent)"
    r"(?![A-Za-z]))?",
    re.I,
)
_SCALE = {
    "trillion": Decimal("1e12"), "tn": Decimal("1e12"), "t": Decimal("1e12"),
    "billion": Decimal("1e9"), "bn": Decimal("1e9"), "b": Decimal("1e9"),
    "million": Decimal("1e6"), "mn": Decimal("1e6"), "m": Decimal("1e6"),
    "thousand": Decimal("1e3"), "k": Decimal("1e3"),
}  # fmt: skip
# Numbers that are labels rather than facts: "Item 1A", "Form 10-K", "FY2025", "Note 15".
_LABEL_RE = re.compile(
    r"\b(?:items?|notes?|parts?|form|forms|fy|fiscal(?:\s+year)?|section|page|pages)\s*\d[\w.-]*"
    r"|\b\d{1,2}-[KQ]\b|\b(?:10|8)-[KQ](?:/A)?\b|\bQ[1-4]\b",
    re.I,
)
# Dates are labels too: "June 30, 2026", "January 1", "30 June 2026", "2025-07-01".
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
)
_DATE_RE = re.compile(
    rf"\b{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?\b"
    rf"|\b\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH}(?:,?\s+\d{{4}})?\b"
    r"|\b\d{4}-\d{2}-\d{2}\b",
    re.I,
)
_LIST_MARKER_RE = re.compile(r"^\s*(?:[-*•]\s*)?\d{1,2}[.)](?:\s+|$)")
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z(\"“*-])|\n+")


class FactLike(Protocol):
    value: Decimal
    unit: str  # USD | percent | points | count


@dataclass
class GuardResult:
    passed: bool
    cited_ids: list[int] = field(default_factory=list)
    cited_facts: list[str] = field(default_factory=list)
    cited_sources: list[str] = field(default_factory=list)  # every text ref: c:1, r:2, p:3
    errors: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Number:
    raw: str  # as written, without commas: "331.8"
    value: Decimal  # in base units: USD, percent or points
    unit: str  # usd | percent | points | bare
    half_ulp: Decimal  # half of the last written digit, in base units
    signed: bool  # written with a minus sign

    @property
    def is_year(self) -> bool:
        return self.unit == "bare" and "." not in self.raw and 1900 <= self.value <= 2100


def cited_ids(text: str) -> list[int]:
    out: list[int] = []
    for group in _BRACKET_RE.findall(text):
        for ref in _CHUNK_REF_RE.findall(group):
            if int(ref) not in out:
                out.append(int(ref))
    return out


def cited_source_refs(text: str) -> list[str]:
    out: list[str] = []
    for group in _BRACKET_RE.findall(text):
        for ref in _SOURCE_REF_RE.findall(group):
            if ref not in out:
                out.append(ref)
    return out


def cited_fact_refs(text: str) -> list[str]:
    out: list[str] = []
    for group in _BRACKET_RE.findall(text):
        for ref in _FACT_REF_RE.findall(group):
            if ref not in out:
                out.append(ref)
    return out


def parse_numbers(sentence: str) -> list[Number]:
    s = _LIST_MARKER_RE.sub(" ", sentence)  # "1. " starting a numbered-list line
    s = _BRACKET_RE.sub(" ", s)
    s = _DATE_RE.sub(" ", s)
    s = _LABEL_RE.sub(" ", s)
    out = []
    for m in _NUM_RE.finditer(s):
        raw = m.group("num").replace(",", "").rstrip(".")
        try:
            value = Decimal(raw)
        except InvalidOperation:  # pragma: no cover - the regex only matches digits
            continue
        decimals = len(raw.split(".")[1]) if "." in raw else 0
        half = Decimal(5) * Decimal(10) ** -(decimals + 1)
        scale_word = (m.group("scale") or "").lower()
        unit_word = (m.group("unit") or "").lower()
        if scale_word:
            factor = _SCALE[scale_word]
            value, half = value * factor, half * factor
        if unit_word in ("%", "percent"):
            unit = "percent"
        elif unit_word.startswith(("basis", "bps")):
            unit, value, half = "points", value / 100, half / 100
        elif unit_word:
            unit = "points"
        elif m.group("cur") or scale_word:
            unit = "usd"
        else:
            unit = "bare"
        out.append(Number(raw, value, unit, half, bool(m.group("neg"))))
    return out


def _matches_fact(n: Number, fact: FactLike) -> bool:
    target = Decimal(fact.value)
    tol_extra = Decimal("1e-9")
    candidates: list[tuple[Decimal, Decimal]] = []
    if fact.unit == "USD":
        if n.unit == "usd":
            candidates = [(n.value, n.half_ulp)]
        elif n.unit == "bare":  # "331,839" next to "(in millions)"
            candidates = [
                (n.value * f, n.half_ulp * f) for f in (1, Decimal("1e6"), Decimal("1e9"))
            ]
    elif (n.unit in (fact.unit, "bare") and fact.unit in ("percent", "points")) or (
        fact.unit == "count" and n.unit == "bare"  # "21 risk factors"
    ):
        candidates = [(n.value, n.half_ulp)]
    for value, half in candidates:
        if n.signed:
            if abs(-value - target) <= half + tol_extra:
                return True
        elif abs(value - abs(target)) <= half + tol_extra:  # "fell 0.3 points" vs -0.28
            return True
    return False


def _appears(number: str, texts: Iterable[str]) -> bool:
    pat = re.compile(rf"(?<![\d.]){re.escape(number)}(?![\d])")
    return any(pat.search(t.replace(",", "")) for t in texts)


def check_answer(
    answer: str,
    context: Mapping[int, str],
    question: str = "",
    facts: Mapping[str, FactLike] | None = None,
    extra_sources: Mapping[str, str] | None = None,
) -> GuardResult:
    """`context` maps chunk_id -> chunk text; `facts` maps fact ref -> fact, for everything
    the model was given. `extra_sources` are other text refs it was given (r:1, p:2, s:3 from
    a what-changed comparison)."""
    sources = {f"c:{k}": v for k, v in context.items()} | dict(extra_sources or {})
    return check_text(answer, sources, question, facts)


def check_report(
    report: str, sources: Mapping[str, str], facts: Mapping[str, FactLike] | None = None
) -> GuardResult:
    """A what-changed report: `sources` maps text refs (r:1, p:2, s:3) -> their text."""
    return check_text(report, sources, "", facts, allow_not_answered=False)


def check_text(
    text: str,
    sources: Mapping[str, str],
    question: str = "",
    facts: Mapping[str, FactLike] | None = None,
    *,
    allow_not_answered: bool = True,
) -> GuardResult:
    facts = facts or {}
    text = text.strip()
    refs = cited_fact_refs(text)
    src_refs = cited_source_refs(text)
    result = GuardResult(
        passed=True,
        cited_ids=cited_ids(text),
        cited_facts=refs,
        cited_sources=src_refs,
    )
    if not text:
        result.errors.append("The answer is empty.")
    unknown = [r for r in src_refs if r not in sources] + [r for r in refs if r not in facts]
    if unknown:
        result.errors.append("Cited ids that are not in the context: " + ", ".join(unknown))
    exempt = allow_not_answered and text.startswith(NOT_ANSWERED)
    if text and not src_refs and not refs and not exempt:
        hint = f", or reply exactly: {NOT_ANSWERED}" if allow_not_answered else "."
        result.errors.append(f"The answer cites nothing. Cite every claim{hint}")
    all_texts = [sources[r] for r in src_refs if r in sources]
    all_facts = [facts[r] for r in refs if r in facts]
    for sentence in _SENTENCE_RE.split(text):
        sent_srcs = [r for r in cited_source_refs(sentence) if r in sources]
        sent_refs = [r for r in cited_fact_refs(sentence) if r in facts]
        text_sources = [sources[r] for r in sent_srcs] or all_texts
        fact_sources = [facts[r] for r in sent_refs] or all_facts
        for n in parse_numbers(sentence):
            if n.is_year or _appears(n.raw, [question]):
                continue
            if any(_matches_fact(n, f) for f in fact_sources) or _appears(n.raw, text_sources):
                continue
            uncited = [r for r, f in facts.items() if _matches_fact(n, f)]
            if uncited:
                result.errors.append(
                    f'The number "{n.raw}" matches {uncited[0]}, which this sentence does not cite.'
                )
                continue
            where = ", ".join(sent_srcs + sent_refs) or "the cited sources"
            result.errors.append(f'The number "{n.raw}" does not appear in {where}.')
    result.passed = not result.errors
    return result
