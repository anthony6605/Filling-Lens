"""Convert a filing's (inline XBRL) HTML into plain text with one block per line.

- Drops script/style, the hidden inline-XBRL header (`ix:header`) and other elements styled
  `display:none`.
- Each block element (p, div, li, headings, table rows) becomes its own line; table cells
  are joined with " | " so numbers keep their row labels.
- Whitespace is normalised; page-number-only lines are dropped.
"""

from __future__ import annotations

import html
import re

from selectolax.lexbor import LexborHTMLParser, LexborNode

_BLOCK_TAGS = {
    "p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6",
    "table", "tr", "section", "article", "header", "footer", "blockquote", "hr",
    "center", "pre", "dl", "dt", "dd",
}  # fmt: skip
_CELL_TAGS = {"td", "th"}
_DROP_TAGS = ["script", "style", "noscript", "ix:header", "head", "title"]
_HIDDEN_RE = re.compile(r"display\s*:\s*none", re.I)
_WS_RE = re.compile(r"[ \t\u00a0\u2009\u200b\u202f]+")
_PAGE_NO_RE = re.compile(r"^(page\s+)?\d{1,3}$|^[ivxlc]{1,6}$|^-\s*\d{1,3}\s*-$", re.I)
_TABLE_OF_CONTENTS_LINK_RE = re.compile(r"^(back to )?table of contents$", re.I)


def is_page_number(line: str) -> bool:
    return bool(_PAGE_NO_RE.match(line))


def _walk(node: LexborNode, out: list[str]) -> None:
    for child in node.iter(include_text=True):
        tag = child.tag
        if tag == "-text":
            out.append(child.text_content or "")
            continue
        if tag in _CELL_TAGS:
            out.append(" | ")
            _walk(child, out)
            continue
        is_block = tag in _BLOCK_TAGS
        if is_block:
            out.append("\n")
        _walk(child, out)
        if is_block:
            out.append("\n")


def html_to_text(raw: bytes | str, *, keep_page_numbers: bool = False) -> str:
    """Plain text, one block per line. `keep_page_numbers` keeps page-number-only lines, so an
    annual report can be cut by page ("pages 6 through 38"); see filinglens.parse.references.
    """
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    tree = LexborHTMLParser(text)
    tree.strip_tags(_DROP_TAGS)
    for node in tree.css("[style]"):
        if _HIDDEN_RE.search(node.attributes.get("style") or ""):
            node.decompose()
    body = tree.body or tree.root
    parts: list[str] = []
    if body is not None:
        _walk(body, parts)
    lines = []
    for line in html.unescape("".join(parts)).split("\n"):
        line = _WS_RE.sub(" ", line).strip()
        line = re.sub(r"^(\|\s*)+|(\s*\|)+$", "", line).strip()  # empty edge cells
        line = re.sub(r"(\s*\|\s*){2,}", " | ", line)  # runs of empty cells
        if not line or _TABLE_OF_CONTENTS_LINK_RE.match(line):
            continue
        if not keep_page_numbers and is_page_number(line):
            continue
        lines.append(line)
    return "\n".join(lines)


_ITEM_LINK_RE = re.compile(r"^\W*item\s*(\d{1,2}[abc]?)\b", re.I)


def _item_links(raw: bytes | str) -> list[tuple[str, str]]:
    """(item, anchor) for every table-of-contents link to an existing anchor, in document
    order. The item number is read from the link text or, failing that, from its table row."""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    tree = LexborHTMLParser(text)
    targets = {n.attributes.get("id") for n in tree.css("[id]")}
    targets |= {n.attributes.get("name") for n in tree.css("a[name]")}
    out: list[tuple[str, str]] = []
    for a in tree.css('a[href^="#"]'):
        anchor = (a.attributes.get("href") or "")[1:]
        if not anchor or anchor not in targets:
            continue
        label = _WS_RE.sub(" ", a.text(deep=True) or "").strip()
        m = _ITEM_LINK_RE.match(label)
        if not m:
            row = a.parent
            while row is not None and row.tag != "tr":
                row = row.parent
            if row is None:
                continue
            m = _ITEM_LINK_RE.match(_WS_RE.sub(" ", row.text(deep=True, separator=" ")).strip())
            if not m:
                continue
        out.append((m.group(1).upper(), anchor))
    return out


def find_item_anchors(raw: bytes | str) -> dict[str, str]:
    """Map 10-K items to the HTML anchor of their heading, using the table-of-contents links.

    A ToC row looks like: <tr><td><a href="#i1a">Item 1A.</a></td><td>Risk Factors</td>...
    Only anchors whose target exists in the document are returned. The first link per item
    wins.
    """
    out: dict[str, str] = {}
    for item, anchor in _item_links(raw):
        out.setdefault(item, anchor)
    return out


def _item_number(item: str) -> int:
    return int(re.match(r"\d+", item).group())  # type: ignore[union-attr]


def find_item_anchors_10q(raw: bytes | str) -> dict[str, str]:
    """Map 10-Q items (I-1 ... II-6) to anchors. Part II starts at the first link to item 1A,
    5 or 6, or where the item numbers go back down (Part II, Item 1 after Part I, Item 4)."""
    out: dict[str, str] = {}
    part, last = "I", 0
    for item, anchor in _item_links(raw):
        n = _item_number(item)
        if part == "I" and (item in ("1A", "5", "6") or n < last):
            part = "II"
        if part == "II" and n < last and (f"II-{item}" in out):
            break  # a second table of contents (or links in the text): keep the first
        last = n
        out.setdefault(f"{part}-{item}", anchor)
    return out
