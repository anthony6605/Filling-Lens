"""Paragraph-level diff of one 10-K item across two fiscal years (build plan 9.2).

Each paragraph of the new section is labelled `same`, `rewritten` or `added`, and each
paragraph of the old section that has no counterpart is `removed`. Code does the comparison;
the LLM only explains the result later.

1. Paragraphs are compared after normalization: lower case, curly quotes made straight, and
   every number masked ("fiscal 2025" and "fiscal 2026" read the same), so the yearly roll
   forward of dates and amounts is not reported as a change.
2. A sequence alignment (difflib) pairs identical paragraphs in order.
3. Paragraphs left over on both sides are paired best-first by word-level similarity, which
   also catches paragraphs that moved: at or above `same` they are unchanged, between
   `rewritten` and `same` they were rewritten. The rest are added or removed.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher

_QUOTES = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"'})
_NUMBER_RE = re.compile(r"\d[\d,.]*")
_WORD_RE = re.compile(r"[a-z#']+")


@dataclass(frozen=True)
class ParagraphChange:
    change_type: str  # same | rewritten | added | removed
    old_index: int | None
    new_index: int | None
    old_text: str | None
    new_text: str | None
    similarity: float


def split_paragraphs(text: str, min_chars: int = 80) -> list[str]:
    """One paragraph per line (html_to_text puts each block on its own line). Lines shorter
    than `min_chars` (headings, labels) are left out."""
    return [p.strip() for p in text.splitlines() if len(p.strip()) >= min_chars]


def normalize(paragraph: str) -> str:
    s = paragraph.translate(_QUOTES).lower()
    s = _NUMBER_RE.sub("#", s)
    return " ".join(s.split())


def _words(norm: str) -> list[str]:
    return _WORD_RE.findall(norm)


def similarity(a: str, b: str) -> float:
    """Word-level similarity (0-1) of two paragraphs, after normalization."""
    return _ratio(_words(normalize(a)), _words(normalize(b)))


def _ratio(a: list[str], b: list[str]) -> float:
    if not a and not b:
        return 1.0
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


def diff_paragraphs(
    old: Sequence[str], new: Sequence[str], *, same: float = 0.90, rewritten: float = 0.50
) -> list[ParagraphChange]:
    """Changes in new-section order (removed paragraphs last, in old order)."""
    old_norm = [normalize(p) for p in old]
    new_norm = [normalize(p) for p in new]
    pairs: dict[int, tuple[int, float]] = {}  # new index -> (old index, similarity)

    sm = SequenceMatcher(None, old_norm, new_norm, autojunk=False)
    for tag, i1, i2, j1, _ in sm.get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                pairs[j1 + k] = (i1 + k, 1.0)

    used_old = {i for i, _ in pairs.values()}
    free_old = [i for i in range(len(old)) if i not in used_old]
    free_new = [j for j in range(len(new)) if j not in pairs]
    old_words = {i: _words(old_norm[i]) for i in free_old}
    new_words = {j: _words(new_norm[j]) for j in free_new}
    candidates: list[tuple[float, int, int]] = []
    for j in free_new:
        for i in free_old:
            if old_norm[i] == new_norm[j]:  # moved, unchanged
                candidates.append((1.0, j, i))
                continue
            sm2 = SequenceMatcher(None, old_words[i], new_words[j], autojunk=False)
            if sm2.real_quick_ratio() < rewritten or sm2.quick_ratio() < rewritten:
                continue
            score = sm2.ratio()
            if score >= rewritten:
                candidates.append((score, j, i))
    taken_old: set[int] = set()
    for score, j, i in sorted(candidates, key=lambda c: (-c[0], c[1], c[2])):
        if j in pairs or i in taken_old:
            continue
        pairs[j] = (i, score)
        taken_old.add(i)

    out: list[ParagraphChange] = []
    for j, text in enumerate(new):
        if j in pairs:
            i, score = pairs[j]
            kind = "same" if score >= same else "rewritten"
            out.append(ParagraphChange(kind, i, j, old[i], text, round(score, 4)))
        else:
            out.append(ParagraphChange("added", None, j, None, text, 0.0))
    matched_old = {i for i, _ in pairs.values()}
    for i, text in enumerate(old):
        if i not in matched_old:
            out.append(ParagraphChange("removed", i, None, text, None, 0.0))
    return out


def stats(changes: Sequence[ParagraphChange]) -> dict[str, int]:
    counts = {"same": 0, "rewritten": 0, "added": 0, "removed": 0}
    for c in changes:
        counts[c.change_type] += 1
    return counts
