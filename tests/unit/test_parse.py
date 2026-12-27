import gzip
import itertools
import json
from pathlib import Path

import pytest

from filinglens.parse.chunking import chunk_text, clean_text, repeated_noise_lines
from filinglens.parse.html_to_text import find_item_anchors, find_item_anchors_10q, html_to_text
from filinglens.parse.sections import item_label, split_10k, split_10q, split_filing

FIXTURES = Path(__file__).parents[1] / "fixtures" / "filings"
EXPECTED = json.loads((FIXTURES / "expected.json").read_text())
EXPECTED_10Q = json.loads((FIXTURES / "expected_10q.json").read_text())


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
    if exp.get("index_only"):
        # items labelled only in a cross-reference index (GE, Intel): the two required
        # sections are found by page or by running title, and don't overlap
        a, b = sorted((s["1A"], s["7"]), key=lambda x: x.char_start)
        assert a.char_start + len(a.text) <= b.char_start
        return
    # no section starts inside the table of contents
    assert all(sec.char_count > 0 or item in {"1B", "6", "9", "9C"} for item, sec in s.items())


@pytest.mark.parametrize("ticker", sorted(EXPECTED_10Q))
def test_real_10q_split(ticker):
    exp = EXPECTED_10Q[ticker]
    with gzip.open(FIXTURES / f"{ticker}-10q.htm.gz") as f:
        raw = f.read()
    s = split_10q(html_to_text(raw))
    assert sorted(k for k, v in s.items() if v.char_count > 0) == exp["items"]
    assert s["I-2"].method == exp["item_i2_method"]
    assert s["I-2"].char_count >= exp["item_i2_min_chars"]
    assert s["I-2"].text.startswith(exp["item_i2_starts"])
    assert sorted(find_item_anchors_10q(raw)) == exp["anchors"]
    # MD&A is never swallowed by the financial statements or by Part II
    assert "Quantitative and Qualitative Disclosures" not in s["I-2"].text[:200]
    if "II-1A" in s:
        assert s["II-1A"].char_count < s["I-2"].char_count * 10


def test_10q_items_and_labels():
    doc = "\n".join(
        [
            "PART I. FINANCIAL INFORMATION",
            "Item 1. Financial Statements",
            "Statements. " * 300,
            "Item 2. Management's Discussion and Analysis",
            "Results. " * 300,
            "Item 3. Quantitative and Qualitative Disclosures About Market Risk",
            "Market. " * 300,
            "Item 4. Controls and Procedures",
            "Controls. " * 300,
            "PART II. OTHER INFORMATION",
            "Item 1. Legal Proceedings",
            "Legal. " * 300,
            "Item 1A. Risk Factors",
            "Risks. " * 300,
            "Item 6. Exhibits",
            "Exhibits. " * 300,
        ]
    )
    s = split_filing("10-Q", doc)
    assert "Results." in s["I-2"].text and "Market." not in s["I-2"].text
    assert "Legal." in s["II-1"].text and "Statements." not in s["II-1"].text
    assert "Risks." in s["II-1A"].text
    assert item_label("10-Q", "II-1A") == "Part II, Item 1A"
    assert item_label("10-K", "7") == "Item 7"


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


def _paged(pages: dict[int, str], form: str = "10-K") -> str:
    """A filing laid out like GE's: page footers, a page-numbered cross-reference index."""
    out = []
    for n in range(1, 13):
        out.append(pages.get(n, f"Filler text for page {n}. " * 20))
        out.append(f"{n} 2025 FORM {form}" if n % 2 == 0 else f"2025 FORM {form} {n}")
    return "\n".join(out)


def test_page_index_10k():
    risk = "RISK FACTORS. The following discussion of risks. " + "Risk text. " * 300
    mdna = "MANAGEMENT'S DISCUSSION AND ANALYSIS (MD&A). " + "Results text. " * 300
    index = "\n".join([
        "Form 10-K Cross Reference Index",
        "Item 1A. | Risk Factors | 7-8",
        "Item 1B. | Unresolved Staff Comments | Not applicable",
        "Item 7. | Management's Discussion and Analysis | 3-5",
        "Item 8. | Financial Statements | 9-11",
    ])  # fmt: skip
    text = _paged({3: mdna, 7: risk, 12: index})
    s = split_10k(text)
    assert s["1A"].method == "fallback" and s["1A"].text.startswith("RISK FACTORS.")
    assert "Results text" not in s["1A"].text and "page 9." not in s["1A"].text
    assert s["7"].text.startswith("MANAGEMENT'S DISCUSSION") and "page 5." in s["7"].text
    assert "page 6." not in s["7"].text


def test_page_index_10q_uses_part_i():
    mdna = "ABOUT THE COMPANY. " + "Quarter text. " * 300
    index = "\n".join([
        "Part I - FINANCIAL INFORMATION",
        "Item 1. | Financial Statements",
        "8-11",
        "Item 2. | Management's Discussion and Analysis",
        "3-6",
        "Part II - OTHER INFORMATION",
        "Item 1. | Legal Proceedings | 10",
        "Item 2. | Unregistered Sales of Equity Securities | 11",
    ])  # fmt: skip
    s = split_10q(_paged({3: mdna, 12: index}, "10-Q"))
    assert s["I-2"].text.startswith("ABOUT THE COMPANY.") and "page 6." in s["I-2"].text
    assert "page 7." not in s["I-2"].text


def test_fallback_searches_before_a_trailing_index():
    """Intel: the only "Item" headings are a cross-reference index at the end, after the
    real sections; the table of contents at the start is skipped."""
    text = "\n".join([
        "Contents",
        "Management's Discussion and Analysis",
        "Operating Segment Results",
        "Liquidity and Capital Resources",
        "Risk Factors",
        "Other Key Information",
        "Financial Statements",
        "Executive Officers",
        "Management's Discussion and Analysis",
        "Overview",
        "Our MD&A begins with an overview. " + "Results text. " * 300,
        "Risk Factors",
        "The following summarizes the material risks. " + "Risk text. " * 300,
        "Risk Factors",
        "Other Key Information",
        "Information About Our Executive Officers",
        "Market for Our Common Stock",
        "Officers text. " * 100,
        "Form 10-K Cross-Reference Index",
        "Item 1A. | Risk Factors",
        "Item 7. | Management's Discussion and Analysis of Financial Condition",
        "Item 8. | Financial Statements and Supplementary Data",
    ])  # fmt: skip
    s = split_10k(text)
    assert s["7"].text.startswith("Management's Discussion and Analysis\nOverview")
    assert "Risk text" not in s["7"].text
    assert s["1A"].text.startswith("Risk Factors\nThe following summarizes")
    assert "Officers text" not in s["1A"].text
