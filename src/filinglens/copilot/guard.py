"""Checks on an answer before it is returned.

1. Every cited id must be in the context: chunks ([c:123]) and facts from the numbers table
   ([f:MSFT:operating_margin:FY2026]). What-changed reports (check_report) cite risk factors
   ([r:3]), changed paragraphs ([p:7]) and section statistics ([s:1]) the same way.
2. An answer must cite something, unless it is the "not answered" reply, and every sentence
   that states a fact must carry its own citation. Exempt: headings, bold labels, lines that
   end in a colon (they introduce a list) and sentences about what the sources do not say
   ("The excerpts do not quantify ...", "Apple does not report it in its XBRL data").
3. No made-up numbers. Every number in a sentence must either
   - match a fact cited in that sentence (or, failing that, a fact cited elsewhere in the
     answer), allowing for formatting: $331.8 billion, $331,839 million and 331,839 all match
     a value of 331,839,000,000; 46.8% matches 46.78%. If the sentence names a metric next
     to the number ("net margin was 46.8%"), the fact must be that metric; or
   - match a number with the same unit in a source cited in that sentence (or in any cited
     source if the sentence cites none): 46% needs a percentage, not "46 stores". Rounding
     is allowed (46.9% may be written 47%), and a table "in millions" may be written in
     dollars ($391,035 million or $391.0 billion for 391,035).
   The question is not a source: a number that appears only in it fails.
   Labels are not facts and are skipped: "Item 1A", "Form 10-K", "FY2025", "fiscal 2025",
   bare years such as "2025", and dates ("the year ended June 30, 2026").
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from functools import lru_cache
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
# A sentence ends at . ! or ? followed by a capital, unless the word before the period is an
# initial ("Gregory E. Abel") or one of these abbreviations.
_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z(\"“*-])")
_ABBREVIATIONS = frozenset(
    {
        "U.S", "U.K", "Inc", "Corp", "Co", "Ltd", "Bros", "No", "Nos", "Mr", "Mrs", "Ms", "Dr",
        "St", "Jr", "Sr", "vs", "approx", "e.g", "i.e",
    }
)  # fmt: skip
_LIST_ITEM_RE = re.compile(r"^(?P<indent>\s*)(?:[-*•]|\d{1,2}[.)])\s+")

# "10-15%", "$2 to $3 billion", "8 and 40 basis points": the unit after the second number
# belongs to the first one too.
_RANGE_RE = re.compile(
    r"(\d[\d,]*(?:\.\d+)?)(\s*(?:-|\u2013|\u2014|to|and)\s*\$?\d[\d,]*(?:\.\d+)?)"
    r"(\s?(?:%|percent|trillion|billion|million|basis\s+points?|percentage\s+points?|bps)"
    r"(?![A-Za-z]))",
    re.I,
)
# Tables as the parser stores them: "57 | %" and "$ | 193,479" put the unit in its own cell.
_CELL_PERCENT_RE = re.compile(r"(\d)\s*\|\s*%")
_CELL_DOLLAR_RE = re.compile(r"\$\s*\|\s*(?=\d)")
# Metric names an answer may put next to a number, and the fact metrics each can be. An empty
# set means no fact is that metric: "net interest margin" is not net margin.
_SHARE_OF_SALES = (
    r"as an? (?:percentage|percent|share|proportion) of (?:total )?(?:net sales|revenues?|sales)"
)
_METRIC_PHRASES: tuple[tuple[str, frozenset[str]], ...] = (
    (rf"operating (?:income|profit) {_SHARE_OF_SALES}", frozenset({"operating_margin"})),
    (rf"net (?:income|earnings|profit) {_SHARE_OF_SALES}", frozenset({"net_margin"})),
    (rf"gross (?:profit|margin) {_SHARE_OF_SALES}", frozenset({"gross_margin"})),
    (rf"\w+(?: \w+)? {_SHARE_OF_SALES}", frozenset()),  # "operating expenses as a percentage"
    (r"net interest (?:income|margins?)", frozenset()),
    (r"cost of (?:revenues?|sales|goods sold)", frozenset()),
    (r"operating (?:expenses|costs)", frozenset()),
    (r"net (?:profit )?margins?|profit margins?", frozenset({"net_margin"})),
    (r"operating (?:profit )?margins?", frozenset({"operating_margin"})),
    (r"gross (?:profit )?margins?", frozenset({"gross_margin"})),
    (r"gross profit", frozenset({"gross_profit"})),
    (r"operating (?:income|profit|loss)|income from operations", frozenset({"operating_income"})),
    (r"net (?:income|earnings|profit|loss)", frozenset({"net_income"})),
    (r"revenues?|net sales|sales", frozenset({"revenue"})),
    (r"margins?", frozenset({"gross_margin", "operating_margin", "net_margin"})),
    (r"risk factors?|risks?", frozenset({"risk_count", "new_risk_count", "removed_risk_count"})),
)
_METRIC_RE = re.compile(
    r"\b(?:" + "|".join(f"(?P<m{i}>{p})" for i, (p, _) in enumerate(_METRIC_PHRASES)) + r")\b",
    re.I,
)
_KNOWN_METRICS = sorted({m for _, ms in _METRIC_PHRASES for m in ms}, key=len, reverse=True)
# Sentences about the sources themselves, which nothing can be cited for.
_ABOUT_SOURCES_RE = re.compile(
    r"\b(?:excerpts?|XBRL data|(?:filings?|sources?|context|documents?|passages?|figures|numbers"
    r"|data) (?:provided|given|here|above)|provided (?:filings?|excerpts?|sources?|context"
    r"|documents?))\b",
    re.I,
)
_NEGATION_RE = re.compile(r"\b(?:not|no|nothing|neither|nor|without)\b|n't\b", re.I)
_BOLD_LABEL_RE = re.compile(r"^(?:\*\*[^*]+\*\*|__[^_]+__):?$")
_SCALE_FACTORS = (Decimal("1e3"), Decimal("1e6"), Decimal("1e9"))
_TOL = Decimal("1e-9")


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
    unit: str  # usd | percent | points | bare | cell (a table cell whose unit is not given)
    half_ulp: Decimal  # half of the last written digit, in base units
    signed: bool  # written with a minus sign
    start: int = 0  # where it is in the sentence
    end: int = 0

    @property
    def is_year(self) -> bool:
        return self.unit == "bare" and "." not in self.raw and 1900 <= self.value <= 2100

    @property
    def unscaled(self) -> bool:
        """Written without a scale word: "391,035", not "391,035 million"."""
        return self.unit in ("usd", "bare", "cell") and self.value == Decimal(self.raw)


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


def _blank(m: re.Match[str]) -> str:
    """Replace a match with spaces, so positions in the sentence stay the same."""
    return " " * len(m.group())


def parse_numbers(sentence: str) -> list[Number]:
    s = _LIST_MARKER_RE.sub(_blank, sentence)  # "1. " starting a numbered-list line
    for pattern in (_BRACKET_RE, _DATE_RE, _LABEL_RE):
        s = pattern.sub(_blank, s)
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
        out.append(
            Number(raw, value, unit, half, bool(m.group("neg")), m.start("num"), m.end("num"))
        )
    return out


def _matches_fact(n: Number, fact: FactLike) -> bool:
    target = Decimal(fact.value)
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
            if abs(-value - target) <= half + _TOL:
                return True
        elif abs(value - abs(target)) <= half + _TOL:  # "fell 0.3 points" vs -0.28
            return True
    return False


# ----------------------------------------------------------------------------- metrics
def _named_metric(sentence: str, n: Number) -> tuple[str, frozenset[str]] | None:
    """The metric named closest to the number, before or after it: "net margin" in "Net
    margin was 46.8%", "margin" in "a 46.8% margin". None if the sentence names none."""
    s = _BRACKET_RE.sub(_blank, sentence)  # fact ids contain metric names
    best: tuple[int, str, frozenset[str]] | None = None
    for m in _METRIC_RE.finditer(s):
        if m.end() <= n.start:
            dist = n.start - m.end()
        elif m.start() >= n.end:
            dist = m.start() - n.end + 1  # a tie goes to the name before the number
        else:
            continue
        if best is None or dist < best[0]:
            bases = _METRIC_PHRASES[int((m.lastgroup or "m0")[1:])][1]
            best = (dist, m.group().lower(), bases)
    return (best[1], best[2]) if best else None


def _metric_family(ref: str, fact: FactLike) -> str | None:
    """revenue for revenue_yoy and revenue_growth_yoy; None for a metric the guard does not
    know, which any name may describe."""
    parts = ref.split(":")  # f:MSFT:operating_margin_yoy:FY2026
    metric = parts[2] if len(parts) == 4 else getattr(fact, "metric", "")
    for base in _KNOWN_METRICS:
        if metric == base or metric.startswith(base + "_"):
            return base
    return None


def _metric_ok(ref: str, fact: FactLike, named: tuple[str, frozenset[str]] | None) -> bool:
    family = _metric_family(ref, fact)
    return named is None or family is None or family in named[1]


# ----------------------------------------------------------------------------- source text
@lru_cache(maxsize=4096)
def _source_numbers(text: str) -> tuple[Number, ...]:
    out: list[Number] = []
    for line in text.splitlines():
        line = _CELL_DOLLAR_RE.sub("$", _CELL_PERCENT_RE.sub(r"\1%", line))
        numbers = parse_numbers(_RANGE_RE.sub(r"\1\3\2\3", line))
        if "|" in line:  # in a table the unit is often only in the header or first row
            numbers = [replace(n, unit="cell") if n.unit == "bare" else n for n in numbers]
        out += numbers
    return tuple(out)


def _same_number(n: Number, s: Number) -> bool:
    """`n` (from the answer) is `s` (from a source), allowing for rounding and, for dollars,
    for tables in thousands, millions or billions. Signs are ignored: sources write a fall
    as "decreased 5%"."""
    if n.unit != s.unit and s.unit != "cell" and not (n.unit == "usd" and s.unit == "bare"):
        return False
    ours = [(n.value, n.half_ulp)]
    theirs = [s.value]
    if n.unit == "usd":
        if n.unscaled:
            ours += [(n.value * f, n.half_ulp * f) for f in _SCALE_FACTORS]
        if s.unscaled:
            theirs += [s.value * f for f in _SCALE_FACTORS]
    return any(abs(v - t) <= half + _TOL for v, half in ours for t in theirs)


def _in_text(n: Number, texts: list[str]) -> bool:
    return any(_same_number(n, s) for t in texts for s in _source_numbers(t))


# ----------------------------------------------------------------------------- citations
def _needs_citation(sentence: str) -> bool:
    """False for a heading, a bold label, a line introducing a list, or a sentence about
    what the sources do not say."""
    s = _BRACKET_RE.sub("", sentence).strip()
    s = re.sub(r"^(?:[-*•]|\d{1,2}[.)])\s+", "", s).strip()
    if not re.search(r"[A-Za-z]", s) or s.startswith("#") or _BOLD_LABEL_RE.match(s):
        return False
    if s.rstrip("*_ ").endswith(":"):
        return False
    return not (_ABOUT_SOURCES_RE.search(s) and _NEGATION_RE.search(s))


def _quote(sentence: str, limit: int = 80) -> str:
    s = " ".join(sentence.split())
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def _sentences(line: str) -> list[str]:
    out, start = [], 0
    for m in _SENTENCE_END_RE.finditer(line):
        word = line[start : m.start()].rsplit(None, 1)[-1].rstrip(".!?").lstrip('("“*')
        if (len(word) == 1 and word.isupper()) or word in _ABBREVIATIONS:
            continue
        out.append(line[start : m.start()])
        start = m.end()
    return [*out, line[start:]]


def _check_numbers(
    sentence: str,
    sent_srcs: list[str],
    sent_refs: list[str],
    sources: Mapping[str, str],
    facts: Mapping[str, FactLike],
    result: GuardResult,
    all_texts: list[str],
    all_refs: list[str],
) -> None:
    """Every number in the sentence must match a cited fact or a cited source. A sentence
    that cites nothing is checked against everything the answer cites."""
    text_sources = [sources[r] for r in sent_srcs] or all_texts
    fact_refs = sent_refs or all_refs
    for n in parse_numbers(sentence):
        if n.is_year:
            continue
        named = _named_metric(sentence, n)
        same_value = [r for r in fact_refs if _matches_fact(n, facts[r])]
        if any(_metric_ok(r, facts[r], named) for r in same_value):
            continue
        if _in_text(n, text_sources):
            continue
        if same_value and named:
            result.errors.append(
                f'The number "{n.raw}" matches {same_value[0]}, but the sentence calls it'
                f' "{named[0]}".'
            )
            continue
        uncited = [r for r, f in facts.items() if _matches_fact(n, f) and _metric_ok(r, f, named)]
        if uncited:
            result.errors.append(
                f'The number "{n.raw}" matches {uncited[0]}, which this sentence does not cite.'
            )
            continue
        where = ", ".join(sent_srcs + sent_refs) or "the cited sources"
        result.errors.append(f'The number "{n.raw}" does not appear in {where}.')


# ----------------------------------------------------------------------------- checks
def check_answer(
    answer: str,
    context: Mapping[int, str],
    facts: Mapping[str, FactLike] | None = None,
    extra_sources: Mapping[str, str] | None = None,
) -> GuardResult:
    """`context` maps chunk_id -> chunk text; `facts` maps fact ref -> fact, for everything
    the model was given. `extra_sources` are other text refs it was given (r:1, p:2, s:3 from
    a what-changed comparison). The question is deliberately not an input: a number the
    user typed is not evidence."""
    sources = {f"c:{k}": v for k, v in context.items()} | dict(extra_sources or {})
    return check_text(answer, sources, facts)


def check_report(
    report: str, sources: Mapping[str, str], facts: Mapping[str, FactLike] | None = None
) -> GuardResult:
    """A what-changed report: `sources` maps text refs (r:1, p:2, s:3) -> their text."""
    return check_text(report, sources, facts, allow_not_answered=False)


def check_text(
    text: str,
    sources: Mapping[str, str],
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
    cites_something = bool(src_refs or refs)
    if text and not cites_something and not exempt:
        hint = f", or reply exactly: {NOT_ANSWERED}" if allow_not_answered else "."
        result.errors.append(f"The answer cites nothing. Cite every claim{hint}")
    all_texts = [sources[r] for r in src_refs if r in sources]
    all_refs = [r for r in refs if r in facts]
    intro: tuple[list[str], int] | None = None  # a cited line ending in ":", and its indent
    for line in text.split("\n"):
        if not line.strip():
            continue
        item = _LIST_ITEM_RE.match(line)
        indent = len(item.group("indent")) if item else -1
        if intro and indent <= intro[1]:
            intro = None  # back at the intro's level: the list is over
        inherited = intro[0] if intro else []
        for sentence in _sentences(line):
            own = cited_source_refs(sentence) + cited_fact_refs(sentence)
            cited_here = own or inherited
            if cites_something and not exempt and not cited_here and _needs_citation(sentence):
                result.errors.append(f'This sentence cites nothing: "{_quote(sentence)}"')
            sent_srcs = [r for r in cited_here if r in sources]
            sent_refs = [r for r in cited_here if r in facts]
            _check_numbers(
                sentence, sent_srcs, sent_refs, sources, facts, result, all_texts, all_refs
            )
        if _BRACKET_RE.sub("", line).rstrip(" *_").endswith(":"):
            line_refs = cited_source_refs(line) + cited_fact_refs(line)
            intro = (line_refs or inherited, indent) if (line_refs or inherited) else None
    result.passed = not result.errors
    return result
