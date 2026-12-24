import pytest

from filinglens.copilot.scope import Company, find_companies, find_years

COMPANIES = {
    "AAPL": Company("AAPL", "Apple Inc.", ("0000320193",)),
    "META": Company("META", "Meta Platforms, Inc.", ("0001326801",)),
    "JNJ": Company("JNJ", "JOHNSON & JOHNSON", ("0000200406",)),
    "XOM": Company("XOM", "ExxonMobil Holdings Corp", ("0002115436", "0000034088")),
    "GOOGL": Company("GOOGL", "Alphabet Inc.", ("0001652044",)),
}


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("What does Apple say about supply-chain risk?", ["AAPL"]),
        ("Compare AAPL and Google on AI", ["AAPL", "GOOGL"]),
        ("How does Johnson & Johnson describe talc litigation?", ["JNJ"]),
        ("What does J&J say about talc?", ["JNJ"]),
        ("Exxon's climate risks", ["XOM"]),
        ("What does Facebook's parent say about regulation?", ["META"]),
        ("What is the meta point here?", []),  # lower-case word, not the ticker or alias
        ("What are the risks?", []),
    ],
)
def test_find_companies(question, expected):
    assert find_companies(question, COMPANIES) == expected


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("revenue in FY2025", [2025]),
        ("fiscal year 2024 and fiscal 2026", [2024, 2026]),
        ("FY25 margins", [2025]),
        ("in 2025 vs 2024", [2025, 2024]),
        ("latest 10-K", []),
    ],
)
def test_find_years(question, expected):
    assert find_years(question) == expected
