"""Split a 10-K's plain text (from html_to_text) into its items: 1, 1A, 1B, 1C, 2, ... 16,
and a 10-Q's into its part-qualified items: I-1 ... I-4, II-1, II-1A, II-2 ... II-6.

Item headings are messy: the table of contents repeats them, some filings repeat bare
"Item 1A" page headers, capitalisation varies. The approach:

1. Candidates: short lines that look like "Item 1A. Risk Factors" (an item number followed by
   a title). Bare "Item 1A" lines (page headers, ToC cells) and lists such as "Item 2, 3, 4"
   are not candidates.
2. Pick the chain of candidates, in increasing item order, that covers the most text. The
   table of contents is also an increasing chain, but its entries sit a few characters apart,
   so the real headings (with whole sections under them) always win.
3. A 10-Q numbers items again in Part II (Part I, Item 1 is the financial statements; Part II,
   Item 1 is legal proceedings), and many 10-Qs have no "Part II" heading. Items 1-4 can
   therefore be either part; the chain that covers the most text decides.
4. Some filings (e.g. JPMorgan) only cross-reference an item ("MD&A appears on pages 46-160").
   When a required item is shorter than `min_chars`, a fallback looks for the section by its
   running title (e.g. "Management's discussion and analysis") and its usual end marker.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

ITEM_ORDER = [
    "1", "1A", "1B", "1C", "2", "3", "4", "5", "6", "7", "7A", "8",
    "9", "9A", "9B", "9C", "10", "11", "12", "13", "14", "15", "16",
]  # fmt: skip
_RANK = {item: i for i, item in enumerate(ITEM_ORDER)}

_HEADING_RE = re.compile(
    r"^item\s*(\d{1,2}[abc]?)\s*(?:[.:\-\u2013\u2014|]\s*)*(?P<title>[A-Za-z\[\u2018\u201c\"'].*)$",
    re.I,
)
_MAX_HEADING_CHARS = 200


@dataclass(frozen=True)
class Section:
    item: str
    title: str
    text: str
    char_start: int  # offset of the section text in the full document text
    method: str = "heading"  # heading | fallback

    @property
    def char_count(self) -> int:
        return len(self.text)

    @property
    def text_hash(self) -> str:
        return hashlib.sha256(self.text.encode()).hexdigest()


@dataclass(frozen=True)
class _Candidate:
    item: str
    title: str
    start: int  # offset of the heading line
    body_start: int  # offset just after the heading line


def _candidates(text: str) -> list[_Candidate]:
    out: list[_Candidate] = []
    pos = 0
    for line in text.split("\n"):
        nxt = pos + len(line) + 1
        if len(line) <= _MAX_HEADING_CHARS:
            m = _HEADING_RE.match(line)
            if m:
                item = m.group(1).upper()
                title = m.group("title").strip(" .|")
                # A title of one or two characters is a page header misread ("Item 1A" read as
                # item 1, title "A"), not a heading.
                if (
                    item in _RANK
                    and len(title) >= 3
                    and not re.match(r"^(of|and|to|in)\b", title, re.I)
                ):
                    out.append(_Candidate(item, title, pos, min(nxt, len(text))))
        pos = nxt
    return out


def _best_chain(cands: list[_Candidate], text_len: int) -> list[_Candidate]:
    """Weighted longest increasing chain by item order; weight = text up to next candidate."""
    if not cands:
        return []
    spans = [
        (cands[i + 1].start if i + 1 < len(cands) else text_len) - c.body_start
        for i, c in enumerate(cands)
    ]
    best = [0] * len(cands)
    prev = [-1] * len(cands)
    for i, c in enumerate(cands):
        best[i] = spans[i] + 1
        for j in range(i):
            if _RANK[cands[j].item] < _RANK[c.item] and best[j] + spans[i] + 1 > best[i]:
                best[i] = best[j] + spans[i] + 1
                prev[i] = j
    i = max(range(len(cands)), key=lambda k: best[k])
    chain = []
    while i != -1:
        chain.append(cands[i])
        i = prev[i]
    return chain[::-1]


# Fallbacks for items that are only cross-referenced. Patterns match whole (short) lines.
_FALLBACKS: dict[str, tuple[re.Pattern[str], list[re.Pattern[str]]]] = {
    "7": (
        re.compile(r"^management.s discussion and analysis(?: of financial condition.*)?$", re.I),
        [
            re.compile(r"^management.s report on internal control", re.I),
            re.compile(r"^report of independent registered public accounting firm", re.I),
            re.compile(r"^consolidated statements? of (income|operations|earnings)", re.I),
        ],
    ),
    "1A": (
        re.compile(r"^risk factors$", re.I),
        [re.compile(r"^(unresolved staff comments|cybersecurity|properties)$", re.I)],
    ),
}


def _line_offsets(text: str) -> list[tuple[int, str]]:
    out, pos = [], 0
    for line in text.split("\n"):
        out.append((pos, line))
        pos += len(line) + 1
    return out


def _fallback(text: str, item: str, after: int) -> Section | None:
    """Longest span from a title line to the next end marker (skips ToC-style stubs)."""
    start_re, end_res = _FALLBACKS[item]
    lines = _line_offsets(text)
    short = [(p, line) for p, line in lines if p > after and len(line) < 120]
    starts = [p for p, line in short if start_re.match(line)]
    ends = [p for p, line in short if any(r.match(line) for r in end_res)]
    if not starts:
        return None
    best: tuple[int, int] | None = None
    for s in starts:
        if best and best[0] <= s < best[1]:
            continue  # a running header inside the span already found
        e = next((p for p in ends if p > s), len(text))
        if best is None or e - s > best[1] - best[0]:
            best = (s, e)
    assert best is not None
    start, end = best
    body = text[start:end].strip()
    title = text[start : text.index("\n", start) if "\n" in text[start:] else end]
    return Section(item, title.strip(), body, start, method="fallback")


def split_10k(text: str, *, min_chars: int = 2000) -> dict[str, Section]:
    """Return sections keyed by item ("1A", "7", ...)."""
    chain = _best_chain(_candidates(text), len(text))
    sections: dict[str, Section] = {}
    for i, c in enumerate(chain):
        end = chain[i + 1].start if i + 1 < len(chain) else len(text)
        body = text[c.body_start : end].strip()
        sections[c.item] = Section(c.item, c.title, body, c.body_start)
    for item in _FALLBACKS:
        current = sections.get(item)
        if current is None or current.char_count < min_chars:
            after = current.char_start if current else 0
            fb = _fallback(text, item, after)
            if fb is not None and fb.char_count > (current.char_count if current else 0):
                sections[item] = fb
    return sections


# ----------------------------------------------------------------------------- 10-Q
TEN_Q_ORDER = ["I-1", "I-2", "I-3", "I-4", "II-1", "II-1A", "II-2", "II-3", "II-4", "II-5", "II-6"]
_Q_RANK = {item: i for i, item in enumerate(TEN_Q_ORDER)}
_Q_FALLBACKS = {"I-2": "7", "II-1A": "1A"}  # same running titles as the 10-K items


def _q_labels(item: str) -> list[str]:
    if item in ("1", "2", "3", "4"):
        return [f"I-{item}", f"II-{item}"]
    if item in ("1A", "5", "6"):
        return [f"II-{item}"]
    return []


def _q_chain(cands: list[_Candidate], text_len: int) -> list[_Candidate]:
    """Like _best_chain, over 10-Q labels: ranks and positions both strictly increase."""
    if not cands:
        return []
    starts = sorted({c.start for c in cands})
    next_start = {
        s: (starts[i + 1] if i + 1 < len(starts) else text_len) for i, s in enumerate(starts)
    }
    spans = [next_start[c.start] - c.body_start for c in cands]
    best = [0] * len(cands)
    prev = [-1] * len(cands)
    for i, c in enumerate(cands):
        best[i] = spans[i] + 1
        for j in range(i):
            d = cands[j]
            ordered = d.start < c.start and _Q_RANK[d.item] < _Q_RANK[c.item]
            if ordered and best[j] + spans[i] + 1 > best[i]:
                best[i] = best[j] + spans[i] + 1
                prev[i] = j
    i = max(range(len(cands)), key=lambda k: best[k])
    chain = []
    while i != -1:
        chain.append(cands[i])
        i = prev[i]
    return chain[::-1]


def split_10q(text: str, *, min_chars: int = 2000) -> dict[str, Section]:
    """Return a 10-Q's sections keyed by part-qualified item ("I-2", "II-1A", ...)."""
    cands = [
        _Candidate(label, c.title, c.start, c.body_start)
        for c in _candidates(text)
        for label in _q_labels(c.item)
    ]
    chain = _q_chain(cands, len(text))
    sections: dict[str, Section] = {}
    for i, c in enumerate(chain):
        end = chain[i + 1].start if i + 1 < len(chain) else len(text)
        sections[c.item] = Section(c.item, c.title, text[c.body_start : end].strip(), c.body_start)
    for item, like in _Q_FALLBACKS.items():
        current = sections.get(item)
        if current is None or current.char_count < min_chars:
            after = current.char_start if current else 0
            fb = _fallback(text, like, after)
            if fb is not None and fb.char_count > (current.char_count if current else 0):
                sections[item] = Section(item, fb.title, fb.text, fb.char_start, "fallback")
                _cut_out(sections, item, text)
    return sections


def _cut_out(sections: dict[str, Section], item: str, text: str) -> None:
    """Remove a fallback section's span from the heading section that contains it (JPMorgan's
    "Item 1" spans its MD&A too), so the same paragraphs aren't indexed twice."""
    fb = sections[item]
    start, end = fb.char_start, fb.char_start + len(fb.text)
    for key, sec in list(sections.items()):
        if key == item or sec.method != "heading":
            continue
        s_start, s_end = sec.char_start, sec.char_start + len(sec.text)
        if s_start <= start < s_end:
            rest = (text[s_start:start] + "\n" + text[min(end, s_end) : s_end]).strip()
            sections[key] = Section(key, sec.title, rest, s_start, sec.method)


def split_filing(form: str, text: str, *, min_chars: int = 2000) -> dict[str, Section]:
    if form.startswith("10-Q"):
        return split_10q(text, min_chars=min_chars)
    return split_10k(text, min_chars=min_chars)


def item_label(form: str, item: str) -> str:
    """How an item is cited: "Item 7" in a 10-K, "Part I, Item 2" in a 10-Q."""
    if form.startswith("10-Q") and "-" in item:
        part, number = item.split("-", 1)
        return f"Part {part}, Item {number}"
    return f"Item {item}"
