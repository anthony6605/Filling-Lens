"""Items that only point to where their text is (filinglens.parse.references)."""

import gzip
import json
from pathlib import Path

import pytest

from filinglens.edgar.exhibits import annual_report_docs
from filinglens.parse.html_to_text import html_to_text
from filinglens.parse.references import Document, Reference, fill_references, find_reference
from filinglens.parse.sections import Section, split_10k, split_10q, split_filing

FIXTURES = Path(__file__).parents[1] / "fixtures" / "filings"
POINTER_10K = ["1", "1A", "1B", "1C", "2", "3", "5", "7", "7A", "8", "9A"]
POINTER_10Q = ["I-1", "I-2", "I-3", "II-1", "II-1A"]


def _read(name: str) -> bytes:
    with gzip.open(FIXTURES / name) as f:
        return f.read()


# ---------------------------------------------------------------- find_reference
def test_caption_in_the_annual_report():
    ref = find_reference(
        "Information in response to this Item 1A can be found in this report under Item 1 and"
        " in the 2025 Annual Report to Shareholders under \u201cFinancial Review \u2013 Risk"
        " Factors.\u201d That information is incorporated into this item by reference."
    )
    assert ref == Reference((("Financial Review", "Risk Factors"),), None, annual_report=True)


def test_pages_of_the_annual_report():
    ref = find_reference(
        "Refer to pages 6 through 38 of IBM\u2019s 2025 Annual Report to Stockholders, which are"
        " incorporated herein by reference."
    )
    assert ref == Reference((), (6, 38), annual_report=True)


def test_caption_with_page_and_caption_in_this_report():
    ibm = find_reference(
        "Refer to the section titled \u201cMarket Risk\u201d on page 37 of IBM\u2019s 2025 Annual"
        " Report to Stockholders, which is incorporated herein by reference."
    )
    assert ibm == Reference((("Market Risk",),), (37, 37), annual_report=True)
    own = find_reference(
        "Information in response to this item can be found under the \u201cFinancial Review"
        " \u2013 Risk Factors\u201d section in this Report which information is incorporated by"
        " reference into this item."
    )
    assert own == Reference((("Financial Review", "Risk Factors"),), None, annual_report=False)


def test_list_of_titles():
    ref = find_reference("Summary Financial Data\nOverview\nEarnings Performance\nRisk Factors")
    assert ref is not None and ref.titles
    assert ref.captions[0] == ("Summary Financial Data",)


@pytest.mark.parametrize(
    "text",
    [
        "Not applicable.",
        "Liquidity and capital resources\nPages 29-32\nResults of operations\nPages 18-29\n"
        "Critical accounting estimates\nPages 34-36",  # Intel: a page index, read elsewhere
        "Refer to \u201cRisk Factors\u201d. " + "Our business has risks. " * 40,  # own text
        "We incorporated the company in Delaware in 1968.",  # no caption, no page
    ],
)
def test_not_a_pointer(text):
    assert find_reference(text) is None


# ---------------------------------------------------------------- fill_references, synthetic
ANNUAL_REPORT = "\n".join(
    [
        "Exhibit 13",
        "Financial Review",  # table of contents
        "Overview",
        "4 | Equity Securities",
        "Risk Management",
        "Capital Management",
        "Risk Factors",
        "Controls and Procedures",
        "Financial Statements",
        "This Annual Report contains forward-looking statements. " * 5,
        "Financial Review",
        "Overview",
        "We are a bank. " * 200,
        "Risk Management",
        "We manage risk. " * 50,
        "Asset/Liability Management",
        "Interest rate risk. " * 100,
        "Capital Management",
        "Capital is strong. " * 100,
        "Risk Factors",
        "An investment in the Company involves risk. " * 100,
        "Controls and Procedures",
        "Controls are effective. " * 30,
        "Financial Statements",
        "Consolidated Statement of Income | 2025 | 2024",
    ]
)


def _pointer_10k() -> tuple[str, dict[str, Section]]:
    text = "\n".join(
        [
            "Item 1A. Risk Factors",
            "Information in response to this Item 1A can be found in the 2025 Annual Report to"
            " Shareholders under \u201cFinancial Review \u2013 Risk Factors.\u201d",
            "Item 7. Management's Discussion and Analysis",
            "Information in response to this Item 7 can be found in the 2025 Annual Report to"
            " Shareholders under \u201cFinancial Review.\u201d",
            "Item 7A. Quantitative and Qualitative Disclosures About Market Risk",
            "Information in response to this Item 7A can be found in the 2025 Annual Report to"
            " Shareholders under \u201cFinancial Review \u2013 Risk Management \u2013"
            " Asset/Liability Management.\u201d",
            "Item 9A. Controls and Procedures",
            "Information in response to this Item 9A can be found in the 2025 Annual Report to"
            " Shareholders under \u201cControls and Procedures.\u201d",
        ]
    )
    return text, split_10k(text)


def test_annual_report_captions_fill_the_items():
    text, sections = _pointer_10k()
    exhibit = Document(ANNUAL_REPORT, "wfc-ex13.htm")
    replaced = fill_references(sections, text, POINTER_10K, exhibits=[exhibit])
    assert sorted(replaced) == ["1A", "7", "7A", "9A"]
    risk, mdna, alm = sections["1A"], sections["7"], sections["7A"]
    assert risk.method == "reference" and risk.source == "wfc-ex13.htm"
    # the real heading wins over the table of contents; the span ends at the next item's title
    assert risk.text.startswith("Risk Factors\nAn investment")
    assert "Controls are effective" not in risk.text
    # the Financial Review ends where another item's text (Risk Factors) begins, and loses the
    # subsection Item 7A points to, so nothing is indexed twice
    assert mdna.text.startswith("Financial Review\nOverview\nWe are a bank.")
    assert "Capital is strong." in mdna.text and "An investment" not in mdna.text
    assert alm.text.startswith("Asset/Liability Management") and "Capital is" not in alm.text
    assert "Interest rate risk" not in mdna.text
    assert sections["9A"].text.startswith("Controls and Procedures\nControls are effective.")
    assert mdna.title == "Management's Discussion and Analysis"  # the item keeps its title


def test_annual_report_pointer_without_the_exhibit_is_left_alone():
    text, sections = _pointer_10k()
    before = dict(sections)
    assert fill_references(sections, text, POINTER_10K, exhibits=[]) == []
    assert sections == before


def _paged(numbers_on_top: bool) -> str:
    lines = ["Contents", "Management Discussion | 6", "Market Risk | 9"]
    for page in range(1, 15):
        body = [
            "Management Discussion" if page == 6 else "",
            "Market Risk" if page == 9 else "",
            f"Text of page {page}. " * 20,
        ]
        body = [line for line in body if line]
        lines += [str(page), *body] if numbers_on_top else [*body, str(page)]
    return "\n".join(lines)


@pytest.mark.parametrize("numbers_on_top", [True, False])
def test_pages_with_numbers_heading_or_ending_the_page(numbers_on_top):
    text = "\n".join(
        [
            "Item 7. Management's Discussion and Analysis",
            "Refer to pages 6 through 10 of the 2025 Annual Report to Stockholders, which are"
            " incorporated herein by reference.",
            "Item 7A. Quantitative and Qualitative Disclosures About Market Risk",
            "Refer to the section titled \u201cMarket Risk\u201d on page 9 of the 2025 Annual"
            " Report to Stockholders, which is incorporated herein by reference.",
        ]
    )
    sections = split_10k(text)
    exhibit = Document(_paged(numbers_on_top), "ibm-ex13.htm")
    assert sorted(fill_references(sections, text, POINTER_10K, exhibits=[exhibit])) == [
        "7",
        "7A",
    ]
    mdna, market = sections["7"].text, sections["7A"].text
    assert mdna.startswith("Management Discussion\nText of page 6.")
    assert "Text of page 10." in mdna and "Text of page 11." not in mdna
    assert "Text of page 5." not in mdna
    assert market.startswith("Market Risk\nText of page 9.") and "page 10" not in market
    assert "Text of page 9." not in mdna  # 7A's page is cut out of 7
    assert not any(line.isdigit() for line in mdna.split("\n"))  # page numbers dropped


def test_pointers_within_the_filing_only_for_guessed_items():
    text = "\n".join(
        [
            "Item 3. Legal Proceedings",
            "Refer to \u201cLegal Actions\u201d in this Report, which is incorporated herein.",
            "Item 7. Management's Discussion and Analysis",
            "Information in response to this item can be found under the \u201cFinancial"
            " Review\u201d section in this Report which information is incorporated by reference.",
            "Item 8. Financial Statements",
            "Financial Review",
            "Results were good. " * 200,
            "Legal Actions",
            "We are party to lawsuits. " * 50,
        ]
    )
    sections = split_10k(text)
    assert fill_references(sections, text, POINTER_10K, own_items={"7"}) == ["7"]
    assert sections["7"].source is None and sections["7"].text.startswith("Financial Review")
    assert sections["3"].method == "heading"  # "see Note 12" stays as the filing has it


def test_10q_list_of_titles_skips_its_own_table_of_contents():
    text = "\n".join(
        [
            "Item 1. | Financial Statements",
            "Item 2. | Management's Discussion and Analysis (Financial Review)",
            "Summary Financial Data",
            "Overview",
            "Risk Factors",
            "Item 4. | Controls and Procedures",
            "PART II | Other Information",
            "Item 1A. | Risk Factors",
            "FINANCIAL REVIEW",
            "Summary Financial Data",
            "Quarter ended | Sep 30, 2026",
            "Net income | 5,000",
            "Overview",
            "We earned more. " * 300,
            "Risk Factors",
            "See the risk factors in our 2025 Form 10-K. " * 3,
            "Controls and Procedures",
            "Controls are effective. " * 20,
        ]
    )
    s = split_10q(text, pointer_items=POINTER_10Q)
    assert s["I-2"].method == "reference"
    assert s["I-2"].text.startswith("Summary Financial Data\nQuarter ended")
    assert "We earned more." in s["I-2"].text and "See the risk factors" not in s["I-2"].text


# ---------------------------------------------------------------- real filings
def test_wells_fargo_10k_from_its_annual_report():
    text = html_to_text(_read("WFC-10k.htm.gz"))
    exhibit = Document(html_to_text(_read("WFC-10k-ex13.htm.gz"), keep_page_numbers=True),
                       "wfc-20251231.htm")  # fmt: skip
    without = split_10k(text, pointer_items=POINTER_10K)
    assert without["1A"].char_count < 2000 and without["7"].char_count < 2000

    s = split_10k(text, pointer_items=POINTER_10K, exhibits=[exhibit])
    risk, mdna = s["1A"], s["7"]
    assert {risk.method, mdna.method} == {"reference"}
    assert risk.source == mdna.source == "wfc-20251231.htm"
    assert risk.text.startswith("Risk Factors\nAn investment in the Company involves risk")
    assert 60_000 < risk.char_count < 150_000
    assert "Disclosure Controls and Procedures" not in risk.text
    assert mdna.text.startswith("Financial Review\nOverview")
    assert mdna.char_count > 100_000 and "An investment in the Company involves" not in mdna.text
    assert s["7A"].text.startswith("Asset/Liability Management")
    assert s["7A"].text[:2000] not in mdna.text  # cut out of the Financial Review
    assert s["9A"].text.startswith("Controls and Procedures")


def test_ibm_10k_from_its_annual_report_pages():
    text = html_to_text(_read("IBM-10k.htm.gz"))
    exhibit = Document(html_to_text(_read("IBM-10k-ex13.htm.gz"), keep_page_numbers=True),
                       "ibm-20251231_d2.htm")  # fmt: skip
    s = split_10k(text, pointer_items=POINTER_10K, exhibits=[exhibit])
    assert s["1A"].method == "heading" and s["1A"].char_count > 20_000  # in the 10-K itself
    mdna = s["7"]
    assert mdna.method == "reference" and mdna.source == "ibm-20251231_d2.htm"
    assert mdna.text.startswith("Management Discussion")  # page 6, numbers head IBM's pages
    assert mdna.char_count > 100_000
    assert "Management Responsibility for Financial Information" not in mdna.text  # page 39
    assert s["7A"].text.startswith("Market Risk") and s["7A"].text[:500] not in mdna.text


def test_wells_fargo_10q_lists_its_mdna_subsections():
    text = html_to_text(_read("WFC-10q.htm.gz"))
    assert split_10q(text)["I-2"].char_count < 2000
    s = split_10q(text, pointer_items=POINTER_10Q)
    assert s["I-2"].method == "reference" and s["I-2"].source is None
    assert s["I-2"].text.startswith("Summary Financial Data")
    assert s["I-2"].char_count > 150_000


def _fixtures(name: str, suffix: str) -> list[str]:
    return sorted(json.loads((FIXTURES / name).read_text()))


@pytest.mark.parametrize(
    ("ticker", "form"),
    [(t, "10-K") for t in _fixtures("expected.json", "10k")]
    + [(t, "10-Q") for t in _fixtures("expected_10q.json", "10q")],
)
def test_other_filings_parse_as_before(ticker, form):
    """Following references changes nothing for filings that don't point elsewhere."""
    raw = _read(f"{ticker}-{'10q' if form == '10-Q' else '10k'}.htm.gz")
    text = html_to_text(raw)
    items = POINTER_10Q if form == "10-Q" else POINTER_10K
    plain = split_filing(form, text)
    followed = split_filing(form, text, pointer_items=items)
    assert {k: v.text_hash for k, v in followed.items()} == {
        k: v.text_hash for k, v in plain.items()
    }


# ---------------------------------------------------------------- html_to_text, exhibits
def test_page_numbers_kept_on_request():
    html = "<p>Text</p><p>27</p><p>More</p>"
    assert html_to_text(html) == "Text\nMore"
    assert html_to_text(html, keep_page_numbers=True) == "Text\n27\nMore"


def test_annual_report_docs_from_the_filing_index():
    assert annual_report_docs(_read("WFC-10k-index.htm.gz")) == ["wfc-20251231.htm"]
    html = (
        '<table class="tableFile" summary="Document Format Files">'
        "<tr><th>Seq</th><th>Description</th><th>Document</th><th>Type</th><th>Size</th></tr>"
        '<tr><td>1</td><td>10-K</td><td><a href="/Archives/x/k.htm">k.htm</a></td>'
        "<td>10-K</td><td>1</td></tr>"
        '<tr><td>5</td><td>PART 1</td><td><a href="/ix?doc=/Archives/x/ar1.htm">ar1.htm</a>'
        "</td><td>EX-13.1</td><td>1</td></tr>"
        '<tr><td>6</td><td>PART 2</td><td><a href="/Archives/x/ar2.htm">ar2.htm</a></td>'
        "<td>EX-13.2</td><td>1</td></tr>"
        '<tr><td>7</td><td>SUBS</td><td><a href="/Archives/x/ex21.htm">ex21.htm</a></td>'
        "<td>EX-21</td><td>1</td></tr></table>"
    )
    assert annual_report_docs(html) == ["ar1.htm", "ar2.htm"]
    assert annual_report_docs("<html><body>no table</body></html>") == []
