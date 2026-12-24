import gzip
import itertools
import json
from pathlib import Path

import pytest

from filinglens.parse.chunking import chunk_text, clean_text, repeated_noise_lines
from filinglens.parse.html_to_text import find_item_anchors, html_to_text
from filinglens.parse.sections import split_10k

FIXTURES = Path(__file__).parents[1] / "fixtures" / "filings"
EXPECTED = json.loads((FIXTURES / "expected.json").read_text())


def words(texts):
    return [len(t.split()) for t in texts]


# ---------------------------------------------------------------- html_to_text
def test_hidden_inline_xbrl_header_and_scripts_dropped():
    html = (
        "<html><body><div style='display:none'><ix:header>dei:Secret</ix:header></div>"
        "<script>var x=1</script><p>Visible&nbsp;text</p></body></html>"
    )
    assert html_to_text(html) == "Visible text"


def test_tables_keep_row_labels_and_drop_page_numbers():
    html = (
        "<p>Revenue table</p><table><tr><td>Net sales</td><td></td><td>$</td>"
        "<td>391,035</td></tr></table><p>27</p><p>Next paragraph</p>"
    )
    assert html_to_text(html).split("\n") == [
        "Revenue table",
        "Net sales | $ | 391,035",
        "Next paragraph",
    ]


def test_anchors_from_toc_links():
    html = (
        "<table><tr><td><a href='#a1'>Item 1A.</a></td><td>Risk Factors</td></tr>"
        "<tr><td>Item 7.</td><td><a href='#a7'>MD&A</a></td></tr>"
        "<tr><td><a href='#missing'>Item 8.</a></td></tr></table>"
        "<div id='a1'>Item 1A. Risk Factors</div><div id='a7'>Item 7.</div>"
    )
    assert find_item_anchors(html) == {"1A": "a1", "7": "a7"}


# ---------------------------------------------------------------- sections, synthetic
TOC_DOC = "\n".join(
    [
        "Table of Contents",
        "Item 1. | Business | 1",
        "Item 1A. | Risk Factors | 5",
        "Item 7. | Management's Discussion and Analysis | 20",
        "Item 1. Business",
        "We make things. " * 50,
        "Item 1A",  # bare page header: not a heading
        "Item 1A. Risk Factors",
        "Risk one. " * 300,
        "Item 2, 3, 4",  # list of items: not a heading
        "Item 7. Management's Discussion and Analysis",
        "Results improved. " * 300,
    ]
)


def test_toc_entries_and_page_headers_are_skipped():
    s = split_10k(TOC_DOC)
    assert list(s) == ["1", "1A", "7"]
    assert s["1"].text.startswith("We make things.")
    assert s["1A"].text.startswith("Risk one.")
    assert s["7"].text.startswith("Results improved.")


def test_cross_referenced_item_uses_fallback():
    doc = "\n".join(
        [
            "Item 1A. Risk Factors",
            "Risk. " * 500,
            "Item 7. Management's Discussion and Analysis",
            "MD&A appears on pages 46-160.",
            "Item 8. Financial Statements",
            "See pages 170-300.",
            "Management's discussion and analysis",
            "Our results. " * 400,
            "Management's discussion and analysis",  # running header inside the span
            "More results. " * 100,
            "Management's report on internal control over financial reporting",
            "Controls text.",
        ]
    )
    s = split_10k(doc)
    assert s["7"].method == "fallback"
    assert "Our results." in s["7"].text and "More results." in s["7"].text
    assert "Controls text." not in s["7"].text


# ---------------------------------------------------------------- sections, real filings
@pytest.mark.parametrize("ticker", sorted(EXPECTED))
def test_real_10k_split(ticker):
    exp = EXPECTED[ticker]
    with gzip.open(FIXTURES / f"{ticker}-10k.htm.gz") as f:
        raw = f.read()
    s = split_10k(html_to_text(raw))
    assert s["1A"].text.startswith(exp["item_1a_starts"])
    assert s["1A"].char_count >= 2000
    assert s["7"].method == exp["item_7_method"]
    assert s["7"].char_count >= exp["item_7_min_chars"]
    assert bool(find_item_anchors(raw)) == exp["has_anchors"]
    # no section starts inside the table of contents
    assert all(sec.char_count > 0 or item in {"1B", "6", "9", "9C"} for item, sec in s.items())


# ---------------------------------------------------------------- chunking
def test_chunks_are_exact_slices_within_limits_and_overlap():
    text = "\n".join(f"Paragraph {i} " + "word " * 30 for i in range(40))
    chunks = chunk_text(text, words, max_tokens=100, overlap_tokens=40)
    assert len(chunks) > 5
    for c in chunks:
        assert text[c.char_start : c.char_end] == c.text
        assert c.token_count <= 100
    for a, b in itertools.pairwise(chunks):
        assert b.char_start < a.char_end  # overlap
        assert b.char_start > a.char_start  # progress


def test_long_line_split_by_sentences_then_words():
    text = "Short intro.\n" + "This is a sentence of eight words here. " * 50 + "\n" + "x " * 500
    chunks = chunk_text(text, words, max_tokens=60, overlap_tokens=0)
    assert all(c.token_count <= 60 for c in chunks)
    assert all(text[c.char_start : c.char_end] == c.text for c in chunks)
    covered = "".join(c.text for c in chunks)
    assert covered.count("x") == 500


def test_overlap_must_be_smaller_than_chunk():
    with pytest.raises(ValueError):
        chunk_text("a b c", words, max_tokens=10, overlap_tokens=10)


def test_page_footers_and_bare_item_headers_removed():
    doc = "\n".join(["Apple Inc. | 2026 Form 10-K | 7", "Item 1A", "Real text."] * 6)
    noise = repeated_noise_lines(doc)
    assert clean_text(doc, noise).split("\n") == ["Real text."] * 6
