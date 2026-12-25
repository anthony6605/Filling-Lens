"""Change detector: paragraph diff, risk matching, number moves (no database, no LLM)."""

from decimal import Decimal

from filinglens.changes.number_moves import find_moves
from filinglens.changes.risk_matching import RiskRef, match_risks
from filinglens.changes.section_diff import (
    diff_paragraphs,
    normalize,
    similarity,
    split_paragraphs,
    stats,
)
from filinglens.copilot.numbers import NumberFact
from tests.fakes import HashEmbedder

SUPPLY = (
    "The Company depends on component and product manufacturing and logistical services "
    "provided by outsourcing partners, many of which are located outside of the U.S."
)
TAX = (
    "The Company is subject to changes in tax rates, the adoption of new U.S. or "
    "international tax legislation and exposure to additional tax liabilities."
)
CYBER = (
    "The Company experiences cybersecurity incidents and unauthorized access to its "
    "systems and data, which can harm its reputation and results of operations."
)
TARIFF = (
    "New tariffs announced on imports to the United States have increased the cost of "
    "certain products and components and may continue to affect gross margins materially."
)


def test_split_keeps_lines_long_enough_to_compare():
    text = f"Risk Factors\n{SUPPLY}\n\nShort heading\n{TAX}\n"
    assert split_paragraphs(text, min_chars=80) == [SUPPLY, TAX]


def test_normalize_masks_numbers_and_quotes():
    a = "In fiscal 2025 the Company\u2019s net sales were $391.0 billion."
    b = "In fiscal 2026 the Company's net sales were $416.2 billion."
    assert normalize(a) == normalize(b)
    assert similarity(a, b) == 1.0


def test_diff_labels_each_paragraph():
    reworded_tax = TAX.replace("exposure to additional", "exposure to new and additional")
    old = [SUPPLY, TAX, CYBER]
    new = [CYBER, SUPPLY, reworded_tax, TARIFF]  # cyber moved up, tax reworded, tariff added
    changes = diff_paragraphs(old, new)
    by_new = {c.new_index: c for c in changes if c.new_index is not None}
    assert by_new[0].change_type == "same" and by_new[0].old_index == 2  # moved, unchanged
    assert by_new[1].change_type == "same"
    assert by_new[2].change_type == "same" and by_new[2].similarity < 1  # small edit
    assert by_new[3].change_type == "added"
    assert stats(changes) == {"same": 3, "rewritten": 0, "added": 1, "removed": 0}


def test_diff_finds_rewritten_and_removed():
    rewritten = (
        "The Company depends on outsourcing partners for manufacturing and logistics; "
        "many are located in Asia, and the Company's operations could be disrupted."
    )
    changes = diff_paragraphs([SUPPLY, TAX], [rewritten], same=0.9, rewritten=0.3)
    kinds = sorted(c.change_type for c in changes)
    assert kinds == ["removed", "rewritten"]
    rw = next(c for c in changes if c.change_type == "rewritten")
    assert rw.old_text == SUPPLY and 0.3 <= rw.similarity < 0.9


def test_year_rollover_is_not_a_change():
    old = [f"As of September 27, 2025, the Company had 166,000 employees. {SUPPLY}"]
    new = [f"As of September 26, 2026, the Company had 168,000 employees. {SUPPLY}"]
    assert stats(diff_paragraphs(old, new))["same"] == 1


# ----------------------------------------------------------------------------- risks
def _risk(i, title, summary, category="other"):
    return RiskRef(i, title, summary, category)


def test_match_risks_new_removed_rewritten_unchanged():
    prior = [
        _risk(1, "Supply chain disruption", "Suppliers and contract manufacturers in Asia"),
        _risk(2, "Tax law changes", "New tax legislation and audits could raise taxes"),
        _risk(3, "Pandemic risk", "Public health crises could close stores and factories"),
    ]
    current = [
        _risk(11, "Supply chain disruption", "Suppliers and contract manufacturers in Asia"),
        _risk(
            12, "Changes in tax laws and rates", "New tax legislation and audits could raise taxes"
        ),
        _risk(13, "Artificial intelligence regulation", "Evolving AI rules could limit features"),
    ]
    out = match_risks(current, prior, HashEmbedder().embed_passages, threshold=0.6)
    kinds = {(m.risk_id, m.prior_risk_id): m.change_type for m in out}
    assert kinds[(11, 1)] == "unchanged"
    assert kinds[(12, 2)] == "rewritten"  # same risk, retitled
    assert kinds[(13, None)] == "new"
    assert kinds[(None, 3)] == "removed"


def test_match_risks_one_partner_each():
    prior = [_risk(1, "Cyber attacks", "Hackers could breach systems and steal data")]
    current = [
        _risk(11, "Cyber attacks", "Hackers could breach systems and steal data"),
        _risk(12, "Cyber attacks on vendors", "Hackers could breach systems and steal data"),
    ]
    out = match_risks(current, prior, HashEmbedder().embed_passages, threshold=0.5)
    assert [m.change_type for m in out] == ["unchanged", "new"]


def test_match_risks_with_no_prior_year():
    out = match_risks([_risk(1, "A risk", "Something")], [], HashEmbedder().embed_passages)
    assert [m.change_type for m in out] == ["new"]


# ----------------------------------------------------------------------------- numbers
def _fact(ref, value, unit="percent"):
    metric = ref.split(":")[2]
    fy = int(ref.split(":")[3][2:6])
    return NumberFact(ref, "MSFT", "Microsoft", metric, metric, fy, Decimal(value), unit,
                      f"{value}", f"FY{fy}")  # fmt: skip


def test_number_moves_flag_big_margin_and_growth_changes():
    facts = [
        _fact("f:MSFT:operating_margin:FY2025", "44.6"),
        _fact("f:MSFT:operating_margin:FY2026", "46.8"),
        _fact("f:MSFT:operating_margin_yoy:FY2026", "2.2", "points"),
        _fact("f:MSFT:gross_margin:FY2025", "69.8"),
        _fact("f:MSFT:gross_margin:FY2026", "68.8"),
        _fact("f:MSFT:gross_margin_yoy:FY2026", "-1.0", "points"),  # below 2 points
        _fact("f:MSFT:revenue_growth_yoy:FY2025", "15.0"),
        _fact("f:MSFT:revenue_growth_yoy:FY2026", "27.5"),
    ]
    moves = {m.metric: m for m in find_moves(facts, "MSFT", 2026)}
    assert set(moves) == {"operating_margin", "revenue_growth_yoy"}
    om = moves["operating_margin"]
    assert om.change == Decimal("2.2") and om.fact_refs == [
        "f:MSFT:operating_margin:FY2025",
        "f:MSFT:operating_margin:FY2026",
        "f:MSFT:operating_margin_yoy:FY2026",
    ]
    growth = moves["revenue_growth_yoy"]
    assert growth.change == Decimal("12.5")  # 27.5 - 15.0, computed in code
    delta = growth.facts[-1]
    assert delta.ref == "f:MSFT:revenue_growth_change:FY2025-FY2026"
    assert delta.unit == "points" and delta.display == "+12.5 percentage points"


def test_number_moves_need_both_years():
    facts = [_fact("f:MSFT:operating_margin_yoy:FY2026", "5.0", "points")]
    assert find_moves(facts, "MSFT", 2026) == []


def test_new_risk_already_in_last_years_text_is_not_new():
    from filinglens.changes.risk_matching import RiskMatch, confirm_with_text

    tariffs = _risk(11, "Beginning in the second quarter of 2025, new tariffs were announced", "x")
    ai = _risk(12, "Rapidly evolving laws on artificial intelligence could limit features", "y")
    gone = _risk(3, "The Company has a minority market share in the global smartphone market", "z")
    short = _risk(4, "Reputation", "w")
    matches = [RiskMatch("new", 11, None, 0), RiskMatch("new", 12, None, 0),
               RiskMatch("removed", None, 3, 0), RiskMatch("removed", None, 4, 0)]  # fmt: skip
    prior_text = (
        "Tariffs.\nBeginning in the second quarter of 2024, new tariffs were announced on imports."
    )
    current_text = (
        "The Company has a minority market share in the global smartphone market.\nReputation"
    )
    out = confirm_with_text(matches, [tariffs, ai], [gone, short], current_text, prior_text)
    assert [m.change_type for m in out] == ["unchanged", "new", "unchanged", "removed"]
