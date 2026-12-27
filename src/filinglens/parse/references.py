"""Items a filing only incorporates by reference, filled with the text they point to.

Some 10-Ks keep their MD&A and risk factors in the annual report to shareholders, filed as
Exhibit 13. The 10-K's item then only points there:

- Wells Fargo, by caption: "Information in response to this Item 7 can be found in the 2025
  Annual Report to Shareholders under “Financial Review.” That information is incorporated into
  this item by reference."
- IBM, by page: "Refer to pages 6 through 38 of IBM's 2025 Annual Report to Stockholders, which
  are incorporated herein by reference."

Wells Fargo's 10-Qs point within the same document: Part I, Item 2 is only the list of the
Financial Review's subsection titles, and Part II, Item 1A says "under the “Financial Review -
Risk Factors” section in this Report".

`fill_references` replaces such a pointer with the text it points to:

1. A pointer is an item shorter than `min_chars` that is either a list of titles, or a short
   text (at most 600 characters) that says it incorporates, refers to or "can be found" in
   captions (in quotes) or pages.
2. It points to the annual report (Exhibit 13) when it names an "Annual Report to Shareholders"
   (or Stockholders) or Exhibit 13, otherwise to the filing itself. Pointers within the filing
   are followed only for the items given as `own_items` (the ones the section splitter would
   otherwise guess by running title), so "Item 3: see Note 12" stays as it is.
3. A caption "A - B" is heading A, then heading B inside A's span. A heading is a whole line.
   Of the lines that match, the one followed by the most text before its end wins, so a
   table-of-contents entry loses to the real heading. A span ends at the next heading that is
   another item's title (Wells Fargo's Financial Review ends where "Risk Factors" begins) or a
   caption another item cites on its own; a subsection also ends at an entry that follows it in
   the document's table of contents, and never runs past its parent.
4. Pages are marked by page-number lines that count up one at a time. Whether the number heads
   or ends its page is decided by the captions the filing gives with a page (IBM's "Market Risk"
   on page 37); without one, the number ends the page.
5. Items resolved in the same document are not indexed twice: an item's span loses the parts
   that are a smaller resolved item's span (Wells Fargo's Financial Review contains the
   subsections its Items 1C and 7A point to).
"""

from __future__ import annotations

import re
from bisect import bisect_right
from dataclasses import dataclass, field
from functools import cached_property

from filinglens.parse.html_to_text import is_page_number
from filinglens.parse.sections import Section

_MAX_POINTER_CHARS = 600
_MAX_HEADING_CHARS = 150
_MIN_PAGE_MARKERS = 10
_TOC_LOOKAHEAD = 60

_POINTER_RE = re.compile(r"incorporated\b|\bcan be found\b|\brefer to\b", re.I)
_ANNUAL_REPORT_RE = re.compile(r"annual report to (?:share|stock)holders|exhibit 13\b", re.I)
_QUOTED_RE = re.compile(r"[\u201c\"]([^\u201d\"]{3,160}?)[\u201d\"]")
_PAGES_RE = re.compile(r"\bpages?\s+(\d{1,3})\b(?:\s*(?:through|to|-|\u2013)\s*(\d{1,3})\b)?", re.I)
_CAPTION_SPLIT_RE = re.compile(r"\s+[\u2013\u2014-]\s+")
_LABEL_RE = re.compile(r"^(?:part (?:i|ii|iii|iv) )?(?:item \d{1,2}[a-c]? )?(?:\d{1,3} )?")
_QUALIFIER_RE = re.compile(r"\s*\((?:unaudited|continued)\)\s*$", re.I)


def _norm(line: str) -> str:
    """Lower case words only, without a trailing "(Unaudited)": "Asset/Liability Management"
    -> "asset liability management"."""
    return " ".join(re.findall(r"[a-z0-9]+", _QUALIFIER_RE.sub("", line).lower()))


def _strip_label(norm: str) -> str:
    """Drop a leading "item 4", "part ii" or note number: "item 4 controls and procedures"."""
    return _LABEL_RE.sub("", norm, count=1)


@dataclass(frozen=True)
class Reference:
    captions: tuple[tuple[str, ...], ...]  # each caption as its path: ("Financial Review", ...)
    pages: tuple[int, int] | None = None
    annual_report: bool = False
    titles: bool = False  # the item is a list of titles; its text starts at the first


def _is_title_list(lines: list[str]) -> bool:
    """Titles only. A list that gives pages ("Results of operations / Pages 18-29", Intel) is a
    page index, which the section splitter reads itself."""
    return (
        len(lines) >= 3
        and all(len(line) <= 100 and not line.endswith((".", ";", ":")) for line in lines)
        and sum(bool(re.search(r"[A-Za-z]{3}", line)) for line in lines) >= 3
        and not any(_PAGES_RE.search(line) for line in lines)
    )


def find_reference(text: str) -> Reference | None:
    """The reference in a pointer item's text, or None if the text is not a pointer."""
    lines = [line.strip() for line in text.split("\n") if line.strip()]
    if _is_title_list(lines):
        return Reference(tuple((line,) for line in lines), titles=True)
    if len(text) > _MAX_POINTER_CHARS or not _POINTER_RE.search(text):
        return None
    captions = []
    for quoted in _QUOTED_RE.findall(text):
        path = tuple(p for p in _CAPTION_SPLIT_RE.split(quoted.strip(" .,;")) if p)
        if path:
            captions.append(path)
    m = _PAGES_RE.search(text)
    pages = (int(m.group(1)), int(m.group(2) or m.group(1))) if m else None
    if pages and pages[1] < pages[0]:
        pages = None
    if not captions and not pages:
        return None
    return Reference(tuple(captions), pages, bool(_ANNUAL_REPORT_RE.search(text)))


@dataclass
class Document:
    """A document's text (from html_to_text; an exhibit's with page numbers kept)."""

    text: str
    name: str | None = None  # an exhibit's file name; None for the filing's own document
    lines: list[tuple[int, str]] = field(init=False)
    norms: list[str] = field(init=False)
    labels: list[str] = field(init=False)

    def __post_init__(self) -> None:
        self.lines, pos = [], 0
        for line in self.text.split("\n"):
            self.lines.append((pos, line))
            pos += len(line) + 1
        self.norms = [
            _norm(line) if len(line) <= _MAX_HEADING_CHARS else "" for _, line in self.lines
        ]
        self.labels = [_strip_label(n) for n in self.norms]

    def offset(self, i: int) -> int:
        return self.lines[i][0] if i < len(self.lines) else len(self.text)

    def chars(self, lo: int, hi: int) -> int:
        return self.offset(hi) - self.offset(lo)

    @cached_property
    def page_markers(self) -> dict[int, int]:
        """Page number -> line index, from the longest run of page-number lines that count up
        one at a time (a table of contents also has numbers, but not such a long run)."""
        best: dict[int, tuple[int, int | None]] = {}  # value -> (chain length, previous index)
        prev: dict[int, int | None] = {}
        length: dict[int, int] = {}
        for i, (_, line) in enumerate(self.lines):
            if not re.fullmatch(r"\d{1,3}", line):
                continue
            v = int(line)
            before = best.get(v - 1)
            n = (before[0] + 1) if before else 1
            prev[i] = before[1] if before else None
            length[i] = n
            if v not in best or n >= best[v][0]:
                best[v] = (n, i)
        if not length:
            return {}
        i: int | None = max(length, key=lambda k: length[k])
        if length[i] < _MIN_PAGE_MARKERS:
            return {}
        out: dict[int, int] = {}
        while i is not None:
            out[int(self.lines[i][1])] = i
            i = prev[i]
        return out


def _page_window(doc: Document, first: int, last: int, top: bool) -> tuple[int, int] | None:
    """Line range of pages first..last. `top`: the number heads its page, else it ends it."""
    marks = doc.page_markers
    if top:
        if first not in marks:
            return None
        return marks[first], marks.get(last + 1, len(doc.lines))
    if last not in marks:
        return None
    return (marks[first - 1] + 1 if first - 1 in marks else 0), marks[last] + 1


def _numbers_on_top(doc: Document, refs: list[Reference]) -> bool:
    """Do page numbers head their pages? Votes from captions given with a page."""
    votes = 0
    for ref in refs:
        if not ref.pages or not ref.captions:
            continue
        first, last = ref.pages
        title = _norm(ref.captions[0][-1])
        hits = [i for i, n in enumerate(doc.norms) if n == title]
        for top, vote in ((True, 1), (False, -1)):
            w = _page_window(doc, first, last, top)
            if w and any(w[0] <= i < w[1] for i in hits):
                votes += vote
    return votes > 0


def _toc_after(doc: Document, title: str, before: int) -> set[str]:
    """Entries that follow `title` in a table of contents before line `before`."""
    t = _norm(title)
    first = next((i for i in range(before) if doc.norms[i] == t), None)
    if first is None:
        return set()
    out = set()
    for j in range(first + 1, min(first + 1 + _TOC_LOOKAHEAD, len(doc.lines))):
        if not doc.labels[j]:
            break  # a long line: the table of contents has ended
        out.add(doc.labels[j])
    return out


def _heading_span(
    doc: Document,
    title: str,
    stops: set[str],
    lo: int,
    hi: int,
    skip: tuple[int, int] = (0, 0),
) -> tuple[int, int] | None:
    """Longest span (line range) from a heading line equal to `title` to the next stop.
    Lines in `skip` (the pointer item itself, when it lists the titles) are not headings."""
    t = _norm(title)
    if not t:
        return None
    best: tuple[int, int] | None = None
    for i in range(lo, hi):
        if doc.norms[i] != t or skip[0] <= i < skip[1]:
            continue
        end = next(
            (j for j in range(i + 1, hi) if doc.labels[j] in stops and doc.norms[j] != t), hi
        )
        if end > i + 1 and (best is None or doc.chars(i, end) > doc.chars(*best)):
            best = (i, end)
    return best


def _caption_span(
    doc: Document, path: tuple[str, ...], stops: set[str], lo: int, hi: int
) -> tuple[int, int] | None:
    for depth, title in enumerate(path):
        own = stops | (_toc_after(doc, title, lo) if depth else set())
        found = _heading_span(doc, title, own, lo, hi)
        if found is None:
            if depth == len(path) - 1:
                return None
            continue  # parent not found: look for the child in the current window
        lo, hi = found
    return lo, hi


def _resolve(
    doc: Document, ref: Reference, stops: set[str], top: bool, skip: tuple[int, int] = (0, 0)
) -> list[tuple[int, int]]:
    """Line ranges of the text a reference points to in `doc` (empty if not found)."""
    lo, hi = 0, len(doc.lines)
    window = _page_window(doc, *ref.pages, top) if ref.pages else None
    if window:
        lo, hi = window
    if ref.titles:
        for (title,) in ref.captions:
            found = _heading_span(doc, title, stops, lo, hi, skip)
            if found:
                return [found]
        return []
    spans = [s for path in ref.captions if (s := _caption_span(doc, path, stops, lo, hi))]
    if spans:
        return _merge(spans)
    return [window] if window else []


def _merge(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _subtract(spans: list[tuple[int, int]], cut: tuple[int, int]) -> list[tuple[int, int]]:
    out = []
    for a, b in spans:
        if cut[1] <= a or cut[0] >= b:
            out.append((a, b))
            continue
        if a < cut[0]:
            out.append((a, cut[0]))
        if cut[1] < b:
            out.append((cut[1], b))
    return out


def _text(doc: Document, spans: list[tuple[int, int]]) -> str:
    keep = [
        line
        for a, b in spans
        for _, line in doc.lines[a:b]
        if line.strip() and not is_page_number(line.strip())
    ]
    return "\n".join(keep).strip()


def _line_range(doc: Document, start: int, length: int) -> tuple[int, int]:
    starts = [p for p, _ in doc.lines]
    return bisect_right(starts, start) - 1, bisect_right(starts, start + length)


def fill_references(
    sections: dict[str, Section],
    text: str,
    items: list[str] | set[str],
    *,
    exhibits: list[Document] | None = None,
    own_items: list[str] | set[str] = (),
    min_chars: int = 2000,
) -> list[str]:
    """Replace the pointer items among `items` with the text they point to: in the filing's
    annual report exhibits, or for `own_items` in the filing itself (`text`). Returns the items
    replaced."""
    refs: dict[str, Reference] = {}
    for item in items:
        sec = sections.get(item)
        if sec is not None and sec.char_count < min_chars:
            ref = find_reference(sec.text)
            if ref is None or (ref.annual_report and not exhibits):
                continue
            if ref.annual_report or item in own_items:
                refs[item] = ref
    if not refs:
        return []
    own = Document(text)
    titles = {k: _strip_label(_norm(s.title)) for k, s in sections.items()}
    solo = {k: {_norm(c[0]) for c in r.captions if len(c) == 1} for k, r in refs.items()}

    found: dict[str, tuple[Document, list[tuple[int, int]]]] = {}
    for item, ref in refs.items():
        stops = {t for k, t in titles.items() if k != item and t}
        stops |= {c for k, cs in solo.items() if k != item for c in cs}
        stops.discard(titles.get(item, ""))
        targets = (exhibits or []) if ref.annual_report else [own]
        sec = sections[item]
        for doc in targets:
            top = _numbers_on_top(doc, list(refs.values())) if ref.pages else False
            skip = _line_range(doc, sec.char_start, sec.char_count) if doc is own else (0, 0)
            spans = _resolve(doc, ref, stops, top, skip)
            if spans:
                found[item] = (doc, spans)
                break

    # an item's span loses the parts that are a smaller item's span in the same document
    size = {k: sum(d.chars(a, b) for a, b in s) for k, (d, s) in found.items()}
    for item, (doc, spans) in found.items():
        for other, (odoc, ospans) in found.items():
            if other != item and odoc is doc and size[other] < size[item]:
                for cut in ospans:
                    spans = _subtract(spans, cut)
        found[item] = (doc, spans)

    replaced = []
    for item, (doc, spans) in found.items():
        body = _text(doc, spans)
        sec = sections[item]
        if len(body) <= sec.char_count or not spans:
            continue
        start = doc.offset(spans[0][0])
        sections[item] = Section(item, sec.title, body, start, "reference", doc.name)
        replaced.append(item)
    return replaced
