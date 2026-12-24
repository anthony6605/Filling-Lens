"""Checks on an answer before it is returned.

1. Every cited id ([c:123]) must be one of the chunks given as context.
2. An answer must cite at least one chunk, unless it is the "not answered" reply.
3. No made-up numbers: every number in a sentence must appear in a chunk cited in that
   sentence (or, for a sentence without citations, in any chunk the answer cites).
   Phase 2 extends this to the numbers table from SQL ([f:...] references).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

NOT_ANSWERED = "The filings provided do not answer this."

_BRACKET_RE = re.compile(r"\[([^\[\]]*\bc:\d+[^\[\]]*)\]")
_REF_RE = re.compile(r"\bc:(\d+)\b")
_NUMBER_RE = re.compile(r"(?<![\w.])\$?(\d[\d,]*(?:\.\d+)?)(?:\s?%)?(?![\w])")
# Numbers that are labels rather than facts: "Item 1A", "Form 10-K", "FY2025", "Note 15".
_LABEL_RE = re.compile(
    r"\b(?:items?|notes?|parts?|form|forms|fy|fiscal(?:\s+year)?|section|page|pages)\s*\d[\w.-]*"
    r"|\b\d{1,2}-[KQ]\b|\b(?:10|8)-[KQ](?:/A)?\b",
    re.I,
)
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z(\"“*-])|\n+")


@dataclass
class GuardResult:
    passed: bool
    cited_ids: list[int] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def cited_ids(text: str) -> list[int]:
    out: list[int] = []
    for group in _BRACKET_RE.findall(text):
        for ref in _REF_RE.findall(group):
            if int(ref) not in out:
                out.append(int(ref))
    return out


def _norm_number(raw: str) -> str:
    return raw.replace(",", "").rstrip(".")


def _numbers(sentence: str) -> list[str]:
    s = _BRACKET_RE.sub(" ", sentence)
    s = _LABEL_RE.sub(" ", s)
    return [_norm_number(m.group(1)) for m in _NUMBER_RE.finditer(s)]


def _appears(number: str, texts: Iterable[str]) -> bool:
    pat = re.compile(rf"(?<![\d.]){re.escape(number)}(?![\d])")
    return any(pat.search(t.replace(",", "")) for t in texts)


def check_answer(answer: str, context: dict[int, str], question: str = "") -> GuardResult:
    """`context` maps chunk_id -> chunk text for every chunk given to the model."""
    text = answer.strip()
    ids = cited_ids(text)
    result = GuardResult(passed=True, cited_ids=ids)
    if not text:
        result.errors.append("The answer is empty.")
    unknown = [i for i in ids if i not in context]
    if unknown:
        result.errors.append(
            "Cited ids that are not in the context: " + ", ".join(f"c:{i}" for i in unknown)
        )
    if text and not ids and not text.startswith(NOT_ANSWERED):
        result.errors.append(
            f"The answer cites no chunks. Cite every claim, or reply exactly: {NOT_ANSWERED}"
        )
    all_cited = [context[i] for i in ids if i in context]
    for sentence in _SENTENCE_RE.split(text):
        sent_ids = [i for i in cited_ids(sentence) if i in context]
        sources = [context[i] for i in sent_ids] or all_cited
        for n in _numbers(sentence):
            if not _appears(n, sources) and not _appears(n, [question]):
                where = ", ".join(f"c:{i}" for i in sent_ids) or "the cited chunks"
                result.errors.append(f'The number "{n}" does not appear in {where}.')
    result.passed = not result.errors
    return result
