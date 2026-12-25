"""Match this year's risk factors to last year's (build plan 9.2).

Two passes, each best-first with one partner per risk:
1. Same heading: titles are the filing's own risk-factor headings, so a heading that is the
   same (word similarity >= `risk_title_same`, numbers masked) is the same risk: `unchanged`.
2. Reworded: the risks left over are embedded as "title. summary" with the local embedding
   model and paired by cosine similarity >= `risk_match`: the same risk under a reworded
   heading, `rewritten`.
Unmatched risks this year are `new`; unmatched risks last year are `removed`.

3. Text check (confirm_with_text): the extractor does not always split Item 1A the same way
   each year (one year a sub-paragraph is its own risk, the next it is folded into another).
   So a "new" risk whose heading already appears word for word in last year's Item 1A is not
   new, and a "removed" risk whose heading still appears this year was not removed: both are
   relabelled `unchanged`. Headings shorter than MIN_HEADING_CHARS ("Reputation") are not
   checked, since they would match anywhere.

Why two passes: LLM summaries of the same risk differ from year to year, which pulls the
embedding similarity of identical risks down to the level of loosely related ones (0.8-0.9
with bge-small); the heading is the company's own text and much more reliable. The
thresholds were tuned on the dev companies' real 10-K pairs (docs/DECISIONS.md, D-033).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

import numpy as np

from filinglens.changes.section_diff import normalize
from filinglens.changes.section_diff import similarity as text_similarity

MIN_HEADING_CHARS = 30
HEADING_KEY_CHARS = 120
_WORD_RE = re.compile(r"[a-z#']+")


@dataclass(frozen=True)
class RiskRef:
    risk_id: int
    title: str
    summary: str
    category: str = "other"

    @property
    def text(self) -> str:
        return f"{self.title}. {self.summary}"


@dataclass(frozen=True)
class RiskMatch:
    change_type: str  # new | removed | rewritten | unchanged
    risk_id: int | None
    prior_risk_id: int | None
    similarity: float


def _unit(m: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(m, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return m / norms


def similarity_matrix(
    current: Sequence[RiskRef],
    prior: Sequence[RiskRef],
    embed: Callable[[list[str]], np.ndarray],
) -> np.ndarray:
    """Cosine similarity, rows = current risks, columns = prior risks."""
    if not current or not prior:
        return np.zeros((len(current), len(prior)))
    vecs = _unit(np.asarray(embed([r.text for r in [*current, *prior]]), dtype=float))
    return vecs[: len(current)] @ vecs[len(current) :].T


def match_risks(
    current: Sequence[RiskRef],
    prior: Sequence[RiskRef],
    embed: Callable[[list[str]], np.ndarray],
    *,
    threshold: float = 0.87,
    title_same: float = 0.85,
) -> list[RiskMatch]:
    pair_of: dict[int, tuple[int, float, str]] = {}  # current index -> (prior index, score, kind)
    taken: set[int] = set()

    def take(scores: list[tuple[float, int, int]], minimum: float, kind: str) -> None:
        for score, i, j in sorted(scores, key=lambda t: (-t[0], t[1], t[2])):
            if score < minimum:
                break
            if i in pair_of or j in taken:
                continue
            pair_of[i] = (j, score, kind)
            taken.add(j)

    take(
        [(text_similarity(r.title, p.title), i, j)
         for i, r in enumerate(current) for j, p in enumerate(prior)],
        title_same, "unchanged",
    )  # fmt: skip
    left_cur = [i for i in range(len(current)) if i not in pair_of]
    left_pri = [j for j in range(len(prior)) if j not in taken]
    if left_cur and left_pri:
        sim = similarity_matrix([current[i] for i in left_cur], [prior[j] for j in left_pri], embed)
        take(
            [(float(sim[a, b]), i, j)
             for a, i in enumerate(left_cur) for b, j in enumerate(left_pri)],
            threshold, "rewritten",
        )  # fmt: skip

    out: list[RiskMatch] = []
    for i, r in enumerate(current):
        if i not in pair_of:
            out.append(RiskMatch("new", r.risk_id, None, 0.0))
            continue
        j, score, kind = pair_of[i]
        out.append(RiskMatch(kind, r.risk_id, prior[j].risk_id, round(score, 4)))
    for j, p in enumerate(prior):
        if j not in taken:
            out.append(RiskMatch("removed", None, p.risk_id, 0.0))
    return out


def _words(text: str) -> str:
    return " ".join(_WORD_RE.findall(normalize(text)))


def heading_in_text(title: str, text_words: str) -> bool:
    """Is the heading (its first HEADING_KEY_CHARS characters, normalized) in the text?"""
    key = _words(title)[:HEADING_KEY_CHARS]
    return len(key) >= MIN_HEADING_CHARS and key in text_words


def confirm_with_text(
    matches: Sequence[RiskMatch],
    current: Sequence[RiskRef],
    prior: Sequence[RiskRef],
    current_text: str,
    prior_text: str,
) -> list[RiskMatch]:
    cur_by_id = {r.risk_id: r for r in current}
    pri_by_id = {r.risk_id: r for r in prior}
    cur_words, pri_words = _words(current_text), _words(prior_text)
    out = []
    for m in matches:
        if m.change_type == "new":
            still_there = heading_in_text(cur_by_id[m.risk_id].title, pri_words)
        elif m.change_type == "removed":
            still_there = heading_in_text(pri_by_id[m.prior_risk_id].title, cur_words)
        else:
            still_there = False
        out.append(replace(m, change_type="unchanged") if still_there else m)
    return out
