"""Split section text into overlapping, paragraph-aware chunks measured in tokens.

Lines (paragraphs, table rows) are packed greedily up to `max_tokens`; a line longer than
that is split at sentence boundaries, then at word boundaries. Each new chunk starts with the
trailing lines of the previous one, up to `overlap_tokens`. Chunk text is always an exact
slice of the section text: `text == section[char_start:char_end]`.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

TokenCounter = Callable[[list[str]], list[int]]

_SENTENCE_END = re.compile(r"(?<=[.!?;])\s+")
_BARE_ITEM = re.compile(r"^item\s*\d{1,2}[abc]?\.?$", re.I)
_PAGE_FOOTER = re.compile(r"10-K.*\|\s*\d{1,3}$|^\d{1,3}\s*\|.*10-K", re.I)


@dataclass(frozen=True)
class Chunk:
    ordinal: int
    text: str
    token_count: int
    char_start: int
    char_end: int


@dataclass(frozen=True)
class _Unit:
    start: int
    end: int
    tokens: int


def repeated_noise_lines(document_text: str, min_repeats: int = 5) -> set[str]:
    """Running page headers/footers: short lines repeated across the document that look like
    "Apple Inc. | 2026 Form 10-K | 29" (or "| Q3 2026 Form 10-Q |") or a bare "Item 1A"."""
    counts = Counter(line for line in document_text.split("\n") if len(line) <= 100)
    noisy = set()
    for line, n in counts.items():
        if _BARE_ITEM.match(line) or (n >= min_repeats and ("10-K" in line or "10-Q" in line)):
            noisy.add(line)
    return noisy


def clean_text(text: str, noise: set[str]) -> str:
    keep = [
        line for line in text.split("\n") if line not in noise and not _PAGE_FOOTER.search(line)
    ]
    return "\n".join(keep).strip()


def _split_long(text: str, start: int, max_tokens: int, count: TokenCounter) -> list[_Unit]:
    """Split one over-long line into pieces of at most max_tokens (approximately)."""
    pieces: list[tuple[int, int]] = []
    pos = 0
    for m in _SENTENCE_END.finditer(text):
        pieces.append((pos, m.start()))
        pos = m.end()
    pieces.append((pos, len(text)))
    units: list[_Unit] = []
    cur_s, cur_e, cur_t = None, None, 0
    tok = count([text[s:e] for s, e in pieces])
    for (s, e), t in zip(pieces, tok, strict=True):
        if t > max_tokens:  # a single huge "sentence": split by words
            if cur_s is not None:
                units.append(_Unit(start + cur_s, start + cur_e, cur_t))
                cur_s, cur_t = None, 0
            words = [(m.start() + s, m.end() + s) for m in re.finditer(r"\S+", text[s:e])]
            step = max(1, int(len(words) * max_tokens / t))
            for i in range(0, len(words), step):
                ws, we = words[i][0], words[min(i + step, len(words)) - 1][1]
                units.append(_Unit(start + ws, start + we, count([text[ws:we]])[0]))
            continue
        if cur_s is not None and cur_t + t > max_tokens:
            units.append(_Unit(start + cur_s, start + cur_e, cur_t))
            cur_s, cur_t = None, 0
        if cur_s is None:
            cur_s = s
        cur_e, cur_t = e, cur_t + t
    if cur_s is not None:
        units.append(_Unit(start + cur_s, start + cur_e, cur_t))
    return units


def chunk_text(
    text: str, count_tokens: TokenCounter, *, max_tokens: int = 400, overlap_tokens: int = 50
) -> list[Chunk]:
    if overlap_tokens >= max_tokens:
        raise ValueError("overlap_tokens must be smaller than max_tokens")
    lines, pos = [], 0
    for line in text.split("\n"):
        if line.strip():
            lines.append((pos, pos + len(line)))
        pos += len(line) + 1
    if not lines:
        return []
    tokens = count_tokens([text[s:e] for s, e in lines])
    units: list[_Unit] = []
    for (s, e), t in zip(lines, tokens, strict=True):
        if t > max_tokens:
            units.extend(_split_long(text[s:e], s, max_tokens, count_tokens))
        else:
            units.append(_Unit(s, e, t))

    chunks: list[Chunk] = []
    i = 0
    while i < len(units):
        j, total = i, 0
        while j < len(units) and (j == i or total + units[j].tokens <= max_tokens):
            total += units[j].tokens
            j += 1
        s, e = units[i].start, units[j - 1].end
        chunks.append(Chunk(len(chunks), text[s:e], total, s, e))
        if j >= len(units):
            break
        # step back over trailing units for overlap, but always make progress
        k, back = j, 0
        while k - 1 > i and back + units[k - 1].tokens <= overlap_tokens:
            k -= 1
            back += units[k].tokens
        i = k
    return chunks
