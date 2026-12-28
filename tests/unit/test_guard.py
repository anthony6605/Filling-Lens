import pytest

from filinglens.copilot.guard import NOT_ANSWERED, check_answer, cited_ids

CTX = {
    101: "Net sales were $391,035 million in 2025, up 2% from 2024.",
    102: "The Company depends on suppliers in China mainland, India and Vietnam.",
}


def test_valid_answer_passes():
    a = "Apple reported net sales of $391,035 million [c:101]. It uses Asian suppliers [c:102]."
    r = check_answer(a, CTX)
    assert r.passed, r.errors
    assert r.cited_ids == [101, 102]


def test_unknown_citation_fails():
    r = check_answer("Supply risk is high [c:999].", CTX)
    assert not r.passed
    assert "c:999" in r.errors[0]


def test_no_citations_fails_unless_not_answered_reply():
    assert not check_answer("Apple depends on suppliers.", CTX).passed
    assert check_answer(NOT_ANSWERED + " The excerpts cover supply chains.", CTX).passed


def test_number_not_in_cited_chunk_fails():
    r = check_answer("Net sales were $400,000 million [c:101].", CTX)
    assert not r.passed
    assert '"400000"' in r.errors[0]


def test_number_must_come_from_the_chunk_cited_in_that_sentence():
    r = check_answer("Growth was 2% [c:102]. Suppliers are in Asia [c:101].", CTX)
    assert not r.passed


def test_labels_and_years_are_not_facts():
    a = "In Item 1A of its Form 10-K for FY2025, Apple names suppliers [c:102]."
    assert check_answer(a, CTX).passed


def test_grouped_citations_and_commas_in_numbers():
    assert cited_ids("x [c:1, c:2] y [c:2][c:3]") == [1, 2, 3]
    a = "Sales rose 2% to $391,035 million [c:101, c:102]."
    assert check_answer(a, CTX).passed


# ----------------------------------------------------------------------------- phase 2: facts
from decimal import Decimal  # noqa: E402

from filinglens.copilot.guard import cited_fact_refs, parse_numbers  # noqa: E402
from filinglens.copilot.numbers import NumberFact  # noqa: E402


def _fact(ref, value, unit):
    return NumberFact(ref, "MSFT", "Microsoft", "m", "label", 2026, Decimal(value), unit, "", "")


FACTS = {
    "f:MSFT:revenue:FY2026": _fact("f:MSFT:revenue:FY2026", "331839000000", "USD"),
    "f:MSFT:operating_margin:FY2026": _fact("f:MSFT:operating_margin:FY2026", "46.7808", "percent"),
    "f:MSFT:operating_margin_yoy:FY2026": _fact(
        "f:MSFT:operating_margin_yoy:FY2026", "1.1588", "points"
    ),
    "f:MSFT:gross_margin_yoy:FY2026": _fact("f:MSFT:gross_margin_yoy:FY2026", "-0.8796", "points"),
}


@pytest.mark.parametrize(
    "sentence",
    [
        "Revenue was $331.8 billion [f:MSFT:revenue:FY2026].",
        "Revenue was $331,839 million [f:MSFT:revenue:FY2026].",
        "Revenue was $332 billion [f:MSFT:revenue:FY2026].",
        "Revenue was $331.84B [f:MSFT:revenue:FY2026].",
        "Revenue (in millions) was 331,839 [f:MSFT:revenue:FY2026].",
        "Operating margin was 46.8% [f:MSFT:operating_margin:FY2026].",
        "Operating margin was 46.78 percent [f:MSFT:operating_margin:FY2026].",
        "It rose 1.2 percentage points in FY2026 [f:MSFT:operating_margin_yoy:FY2026].",
        "Gross margin fell 0.9 percentage points [f:MSFT:gross_margin_yoy:FY2026].",
        "Gross margin changed by -0.9 points [f:MSFT:gross_margin_yoy:FY2026].",
        "Operating margin rose about 116 basis points [f:MSFT:operating_margin_yoy:FY2026].",
    ],
)
def test_numbers_matching_a_cited_fact_pass_in_any_format(sentence):
    r = check_answer(sentence, {}, facts=FACTS)
    assert r.passed, r.errors


@pytest.mark.parametrize(
    ("sentence", "why"),
    [
        ("Revenue was $335.0 billion [f:MSFT:revenue:FY2026].", "wrong value"),
        ("Revenue was $331.9 billion [f:MSFT:revenue:FY2026].", "rounded wrongly"),
        ("Operating margin was 47.8% [f:MSFT:operating_margin:FY2026].", "wrong value"),
        ("Operating margin rose 1.2% [f:MSFT:operating_margin_yoy:FY2026].", "% is not points"),
        ("Gross margin rose by +0.9 points... no: -1.9 [f:MSFT:gross_margin_yoy:FY2026].", "sign"),
        ("Revenue grew 18% [f:MSFT:revenue:FY2026].", "a computed growth rate"),
    ],
)
def test_numbers_not_matching_the_cited_facts_fail(sentence, why):
    assert not check_answer(sentence, {}, facts=FACTS).passed, why


def test_number_from_an_uncited_fact_asks_for_the_citation():
    r = check_answer(
        "Revenue was $331.8 billion and margin 46.8% [f:MSFT:revenue:FY2026].", {}, facts=FACTS
    )
    assert not r.passed
    assert "f:MSFT:operating_margin:FY2026" in r.errors[0]


def test_unknown_fact_ref_fails_and_facts_count_as_citations():
    r = check_answer("Revenue rose [f:MSFT:revenue:FY2019].", {}, facts=FACTS)
    assert not r.passed and "f:MSFT:revenue:FY2019" in r.errors[0]
    ok = check_answer("Revenue rose [f:MSFT:revenue:FY2026].", {}, facts=FACTS)
    assert ok.passed and ok.cited_facts == ["f:MSFT:revenue:FY2026"]


def test_facts_and_chunks_together():
    a = (
        "Revenue was $331.8 billion [f:MSFT:revenue:FY2026]. "
        "Apple's net sales were $391,035 million [c:101][f:MSFT:revenue:FY2026]."
    )
    assert check_answer(a, CTX, facts=FACTS).passed


def test_window_and_years_are_labels_in_fact_refs_and_text():
    refs = cited_fact_refs("x [f:MSFT:operating_margin_change:FY2024-FY2026][c:5]")
    assert refs == ["f:MSFT:operating_margin_change:FY2024-FY2026"]
    a = (
        "From 2024 to 2026, in Q3 and fiscal 2025, margin was 46.8%"
        " [f:MSFT:operating_margin:FY2026]."
    )
    assert check_answer(a, {}, facts=FACTS).passed


def test_numbered_list_markers_are_not_numbers():
    a = (
        "1. Revenue was $331.8 billion [f:MSFT:revenue:FY2026].\n"
        "2) Margin was 46.8% [f:MSFT:operating_margin:FY2026]."
    )
    assert check_answer(a, {}, facts=FACTS).passed


def test_parse_numbers_units_and_precision():
    [n] = parse_numbers("$331.8 billion")
    assert (n.unit, n.value, n.half_ulp) == ("usd", Decimal("331.8e9"), Decimal("0.05e9"))
    [p] = parse_numbers("46.8%")
    assert (p.unit, p.value) == ("percent", Decimal("46.8"))
    [b] = parse_numbers("120 bps")
    assert (b.unit, b.value) == ("points", Decimal("1.2"))


@pytest.mark.parametrize(
    "period",
    [
        "the fiscal year ended June 30, 2026",
        "January 1 to December 31, 2025",
        "the year ended 28 September 2026",
        "the period 2025-07-01 to 2026-06-30",
        "Sept. 27, 2025",
    ],
)
def test_dates_are_labels_not_numbers(period):
    a = f"For {period}, operating margin was 46.8% [f:MSFT:operating_margin:FY2026]."
    r = check_answer(a, {}, facts=FACTS)
    assert r.passed, r.errors


def test_a_wrong_number_next_to_a_date_still_fails():
    a = (
        "For the year ended June 30, 2026, operating margin was 30%"
        " [f:MSFT:operating_margin:FY2026]."
    )
    assert not check_answer(a, {}, facts=FACTS).passed


def test_quarter_fact_ids_and_risk_counts():
    from decimal import Decimal

    from filinglens.copilot.numbers import NumberFact

    def fact(ref, value, unit):
        return NumberFact(ref, "MSFT", "Microsoft", "m", "M", 2027, Decimal(value), unit, "", "")

    facts = {
        "f:MSFT:revenue:FY2027Q1": fact("f:MSFT:revenue:FY2027Q1", "92279000000", "USD"),
        "f:MSFT:revenue_change:FY2025Q1-FY2027Q1": fact(
            "f:MSFT:revenue_change:FY2025Q1-FY2027Q1", "40.2", "percent"
        ),
        "f:MSFT:new_risk_count:FY2026": fact("f:MSFT:new_risk_count:FY2026", "3", "count"),
    }
    a = (
        "Revenue was $92.3 billion in Q1 [f:MSFT:revenue:FY2027Q1], up 40.2% over two years "
        "[f:MSFT:revenue_change:FY2025Q1-FY2027Q1]. The 10-K added 3 new risk factors "
        "[f:MSFT:new_risk_count:FY2026]."
    )
    r = check_answer(a, {}, facts)
    assert r.passed, r.errors
    assert r.cited_facts == list(facts)
    assert not check_answer("It added 4 risk factors [f:MSFT:new_risk_count:FY2026].", {},
                            facts).passed  # fmt: skip


def test_change_sources_can_be_cited():
    extra = {"r:1": "Tariffs. New tariffs of 25% on imports could raise costs."}
    r = check_answer("Apple added a tariff risk, citing tariffs of 25% [r:1].", CTX, {}, extra)
    assert r.passed, r.errors
    assert r.cited_sources == ["r:1"]
    assert not check_answer("Apple added a tariff risk [r:2].", CTX, {}, extra).passed
    assert not check_answer("Tariffs of 30% [r:1].", CTX, {}, extra).passed


# ----------------------------------------------------------------------------- gaps found
# Each of these used to be marked verified.
from filinglens.copilot.guard import check_report  # noqa: E402


def test_every_factual_sentence_needs_its_own_citation():
    a = "Apple reported net sales of $391,035 million [c:101]. It depends on suppliers in Asia."
    r = check_answer(a, CTX)
    assert not r.passed
    assert r.errors == ['This sentence cites nothing: "It depends on suppliers in Asia."']
    b = "Apple depends on suppliers in China. Net sales were $391,035 million [c:101]."
    assert not check_answer(b, CTX).passed
    report = "Apple added a tariff risk [r:1]. It also rewrote its supply-chain risk."
    assert not check_report(report, {"r:1": "Tariffs."}).passed


@pytest.mark.parametrize(
    "answer",
    [
        "## Supply chain\n\nApple depends on suppliers in China, India and Vietnam [c:102].",
        "**Suppliers**\n- Apple names China, India and Vietnam [c:102].",
        "Apple's 10-K makes these points:\n\n- It depends on Asian suppliers [c:102].",
        "Apple depends on Asian suppliers [c:102]. The excerpts do not say which ones matter most.",
        "Net sales were $391,035 million [c:101]. The filings provided do not break this down"
        " by product.",
        "Apple's net sales were $391,035 million [c:101]. Apple does not report operating"
        " margin in its XBRL data.",
        NOT_ANSWERED + " The excerpts cover Apple's suppliers.",
    ],
)
def test_headings_intros_and_statements_about_the_sources_need_no_citation(answer):
    r = check_answer(answer, CTX)
    assert r.passed, r.errors


UNIT_CTX = {
    201: "The company opened 46 stores in 2025.",
    202: "Gross margin was 46.9%, and international sales grew 12 percent.",
    203: "(In millions) Total net sales 391,035 383,285",
    # Tables as the parser stores them: a unit can sit in the next cell, or only in the
    # first row (a table of percentages of revenue).
    204: "Graphics | 22,459 | 14,304 | 8,155 | 57 | %\nCompute & Networking\n$ | 193,479",
    205: "Revenue | 100.0 | % | 100.0 | %\nCost of revenue | 28.9 | 25.0",
    206: "Our gross profit rate increased 8 and 40 basis points for fiscal 2026 and 2025.",
}


@pytest.mark.parametrize(
    ("sentence", "ok"),
    [
        ("Same-store sales grew 46% [c:201].", False),  # 46 stores is not 46%
        ("It opened 46 stores [c:201].", True),
        ("It had 47 stores [c:202].", False),  # 46.9% is not 47 stores
        ("Gross margin was about 47% [c:202].", True),  # rounded
        ("Gross margin was 46% [c:202].", False),  # 46.9% does not round to 46%
        ("International sales grew 12% [c:202].", True),  # percent and % are the same unit
        ("International sales grew 12 points [c:202].", False),
        ("Net sales were $391,035 million [c:203].", True),  # a table in millions
        ("Net sales were $391.0 billion [c:203].", True),
        ("Net sales were $391,035 [c:203].", True),  # a cell copied from the same table
        ("Net sales were 391,035% [c:203].", False),
        ("Graphics revenue rose 57% [c:204].", True),
        ("Graphics revenue rose 57 points [c:204].", False),
        ("Compute & Networking revenue was $193.5 billion [c:204].", True),
        ("Cost of revenue was 28.9% of revenue [c:205].", True),
        ("The gross profit rate rose 8 basis points [c:206].", True),
        ("The gross profit rate rose 8% [c:206].", False),
    ],
)
def test_a_number_in_a_cited_source_must_have_the_same_unit(sentence, ok):
    r = check_answer(sentence, UNIT_CTX)
    assert r.passed is ok, r.errors


@pytest.mark.parametrize(
    ("sentence", "ok"),
    [
        ("Net margin was 46.8% [f:MSFT:operating_margin:FY2026].", False),
        ("Gross margin was 46.8% [f:MSFT:operating_margin:FY2026].", False),
        ("Net interest margin was 46.8% [f:MSFT:operating_margin:FY2026].", False),
        ("Operating margin was 46.8% [f:MSFT:operating_margin:FY2026].", True),
        ("Its margin was 46.8% [f:MSFT:operating_margin:FY2026].", True),  # no metric named
        (
            "Microsoft's operating income gave a 46.8% margin [f:MSFT:operating_margin:FY2026].",
            True,
        ),
        (
            "Revenue was $331.8 billion, and net margin was 46.8% [f:MSFT:revenue:FY2026]"
            "[f:MSFT:operating_margin:FY2026].",
            False,
        ),
        (
            "Revenue was $331.8 billion, and operating margin was 46.8% [f:MSFT:revenue:FY2026]"
            "[f:MSFT:operating_margin:FY2026].",
            True,
        ),
        ("Operating margin rose 1.2 percentage points [f:MSFT:operating_margin_yoy:FY2026].", True),
        ("Net income was $331.8 billion [f:MSFT:revenue:FY2026].", False),
        ("Net sales were $331.8 billion [f:MSFT:revenue:FY2026].", True),
        (
            "Operating income as a percentage of net sales was 46.8%"
            " [f:MSFT:operating_margin:FY2026].",
            True,
        ),
        (
            "Net income as a percentage of revenue was 46.8% [f:MSFT:operating_margin:FY2026].",
            False,
        ),
    ],
)
def test_the_metric_named_must_be_the_cited_facts_metric(sentence, ok):
    r = check_answer(sentence, {}, facts=FACTS)
    assert r.passed is ok, r.errors


def test_a_metric_mismatch_says_what_the_fact_is():
    r = check_answer("Net margin was 46.8% [f:MSFT:operating_margin:FY2026].", {}, facts=FACTS)
    assert r.errors == [
        'The number "46.8" matches f:MSFT:operating_margin:FY2026, but the sentence calls it'
        ' "net margin".'
    ]


@pytest.mark.parametrize(
    "answer",
    [
        "The board appointed Gregory E. Abel to succeed Warren E. Buffett [c:301].",
        "Apple names suppliers in the U.S. and Asia [c:102].",
        "The main change is the deal to acquire Warner Bros. Discovery [c:301].",
    ],
)
def test_abbreviations_do_not_end_a_sentence(answer):
    r = check_answer(answer, CTX | {301: "Gregory E. Abel, Warner Bros. Discovery"})
    assert r.passed, r.errors


LIST_CTX = {
    401: "Net interest income rose on higher Markets net interest income and card balances."
}


def test_a_list_takes_the_citation_of_the_line_that_introduces_it():
    a = (
        "JPMorgan says net interest income rose, driven by [c:401]:\n"
        "- Higher Markets net interest income\n"
        "- Higher revolving balances in Card Services\n"
    )
    assert check_answer(a, LIST_CTX).passed
    nested = (
        "- **Drivers:** it names these [c:401]:\n"
        "  - Higher card balances\n"
        "- **Outlook:** JPMorgan expects more growth.\n"
    )
    r = check_answer(nested, LIST_CTX)  # the outlook item is not under the intro
    assert r.errors == [
        'This sentence cites nothing: "- **Outlook:** JPMorgan expects more growth."'
    ]
    uncited_intro = "JPMorgan names these drivers:\n- Higher card balances\n- Rates [c:401]."
    assert not check_answer(uncited_intro, LIST_CTX).passed


def test_numbers_in_a_list_are_checked_against_the_intro_citation():
    a = "Walmart cites [c:401]:\n- $0.9 billion of higher claims expense"
    r = check_answer(a, LIST_CTX | {402: "claims expense of $0.9 billion"})
    assert r.errors == ['The number "0.9" does not appear in c:401.']
