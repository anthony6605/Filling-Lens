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


def test_labels_and_years_from_question_are_not_facts():
    a = "In Item 1A of its Form 10-K for FY2025, Apple names suppliers [c:102]."
    assert check_answer(a, CTX, question="What did Apple say in FY2025?").passed


def test_grouped_citations_and_commas_in_numbers():
    assert cited_ids("x [c:1, c:2] y [c:2][c:3]") == [1, 2, 3]
    a = "Sales rose 2% to $391,035 million [c:101, c:102]."
    assert check_answer(a, CTX).passed
