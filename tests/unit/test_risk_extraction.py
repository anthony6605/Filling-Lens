"""Risk-factor extraction: prompt building, reply validation, retries and splits (fake LLM)."""

import json
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from filinglens.extract.risk_factors import (
    ChunkIn,
    FilingInfo,
    build_message,
    extract_filing,
    parse_reply,
    shorten_title,
    split_parts,
)
from filinglens.llm.schemas import RISK_EXTRACTION_SCHEMA, RiskFactor

INFO = FilingInfo("acc-1", "0000320193", "AAPL", "Apple Inc.", "10-K", 2026)
CHUNKS = [ChunkIn(500 + i, f"chunk text {i} " * 20) for i in range(4)]


def risk(title="Supply chain risk", category="supply_chain", summary=None, ids=(1,)):
    return {
        "title": title,
        "category": category,
        "summary": summary or "Suppliers in Asia could fail to deliver components on time.",
        "chunk_ids": list(ids),
    }


def reply(*risks):
    return json.dumps({"risks": list(risks)})


class FakeLlm:
    """Stands in for LlmClient.complete: queued (text, stop_reason) replies."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def complete(self, task, *, messages, accession_no=None, output_schema=None):
        self.calls.append({"task": task, "messages": messages, "schema": output_schema})
        text, stop = self.replies.pop(0)
        return SimpleNamespace(
            text=text, stop_reason=stop, cost_usd=Decimal("0.001"),
            prompt_version="extract_risks_v1", model="claude-haiku-5-5",
        )  # fmt: skip


def test_schema_follows_structured_output_rules():
    item = RISK_EXTRACTION_SCHEMA["properties"]["risks"]["items"]
    assert RISK_EXTRACTION_SCHEMA["additionalProperties"] is False
    assert item["additionalProperties"] is False
    assert set(item["required"]) == {"title", "category", "summary", "chunk_ids"}
    assert "maxItems" not in json.dumps(RISK_EXTRACTION_SCHEMA)


def test_risk_factor_rules():
    RiskFactor.model_validate(risk())
    RiskFactor.model_validate(risk(summary="word " * 41))  # the prompt's 40, with slack
    with pytest.raises(ValidationError, match="51 words"):
        RiskFactor.model_validate(risk(summary="word " * 51))
    with pytest.raises(ValidationError):
        RiskFactor.model_validate(risk(category="weather"))
    with pytest.raises(ValidationError):
        RiskFactor.model_validate(risk(ids=()))


def test_split_parts_keeps_whole_chunks():
    chunks = [ChunkIn(i, "x" * 100) for i in range(5)]
    assert [len(p) for p in split_parts(chunks, 250)] == [2, 2, 1]
    assert [len(p) for p in split_parts([ChunkIn(1, "x" * 999)], 250)] == [1]


def test_message_numbers_chunks_locally():
    msg = build_message(INFO, CHUNKS[:2])
    assert msg.startswith("Apple Inc. (AAPL), 10-K for FY2026, Item 1A Risk Factors.")
    assert '<chunk id="1">' in msg and '<chunk id="2">' in msg and "500" not in msg


def test_parse_reply_reports_problems():
    risks, errors = parse_reply(reply(risk(), risk(category="weather"), risk(ids=(9,))), 4)
    assert len(risks) == 3
    assert any("category" in e for e in errors)
    assert any("chunk ids [9]" in e for e in errors)
    assert parse_reply("not json", 4)[1][0].startswith("The reply is not valid JSON")
    assert parse_reply(reply(), 4)[1] == ["The reply lists no risk factors."]


def test_long_titles_are_shortened_not_rejected():
    long = "The Company faces risks " + "and more risks " * 40
    assert len(shorten_title(long)) <= 300 and shorten_title(long).endswith("...")
    risks, errors = parse_reply(reply(risk(title=long)), 4)
    assert errors == [] and len(risks[0]["title"]) <= 300


def test_extract_maps_local_ids_to_chunk_ids():
    llm = FakeLlm([(reply(risk(ids=(1, 3))), "end_turn")])
    out = extract_filing(llm, INFO, CHUNKS, max_chars=10_000)
    assert out.failed is None and out.errors == []
    assert out.risks[0]["chunk_ids"] == [500, 502]
    assert llm.calls[0]["schema"] is RISK_EXTRACTION_SCHEMA
    assert out.n_calls == 1 and out.cost_usd == Decimal("0.001")


def test_extract_retries_once_with_the_errors():
    bad = reply(risk(summary="word " * 60))
    llm = FakeLlm([(bad, "end_turn"), (reply(risk()), "end_turn")])
    out = extract_filing(llm, INFO, CHUNKS, max_chars=10_000)
    assert out.n_calls == 2 and out.errors == [] and len(out.risks) == 1
    retry = llm.calls[1]["messages"][-1]["content"]
    assert "failed these checks" in retry and "60 words" in retry


def test_extract_keeps_second_reply_problems_for_the_audit():
    bad = reply(risk(ids=(7,)))
    out = extract_filing(FakeLlm([(bad, "end_turn"), (bad, "end_turn")]), INFO, CHUNKS,
                         max_chars=10_000)  # fmt: skip
    assert out.failed is None and out.errors  # stored; the audit rejects it
    assert out.risks[0]["chunk_ids"] == [0]  # no such chunk


def test_extract_splits_a_reply_cut_off_by_max_tokens():
    llm = FakeLlm([
        ("{\"risks\": [", "max_tokens"),
        (reply(risk("A risk")), "end_turn"),
        (reply(risk("B risk"), risk("A risk")), "end_turn"),  # overlap: A again
    ])  # fmt: skip
    out = extract_filing(llm, INFO, CHUNKS, max_chars=10_000)
    assert [r["title"] for r in out.risks] == ["A risk", "B risk"]
    assert "(first half)" in llm.calls[1]["messages"][0]["content"]
    assert out.risks[1]["chunk_ids"] == [502]  # local id 1 of the second half


def test_extract_fails_on_refusal():
    out = extract_filing(FakeLlm([("", "refusal")]), INFO, CHUNKS, max_chars=10_000)
    assert out.failed == "stop_reason refusal"


def test_batch_requests_are_exactly_what_extraction_sends():
    """A batched reply is only used if its cache key matches the step's own first request."""
    from filinglens.config import REPO_ROOT, Settings
    from filinglens.extract.risk_factors import first_requests
    from filinglens.llm.client import LlmClient
    from filinglens.llm.pricing import load_llm_config

    real = LlmClient(Settings(_env_file=None), load_llm_config(REPO_ROOT / "config"), sdk=object())

    class Recorder(FakeLlm):
        prepare = real.prepare

        def complete(self, task, *, messages, accession_no=None, output_schema=None):
            self.sent.append(real.prepare(task, messages=messages, output_schema=output_schema,
                                          accession_no=accession_no).req_hash)  # fmt: skip
            return super().complete(task, messages=messages, accession_no=accession_no,
                                    output_schema=output_schema)  # fmt: skip

    max_chars = len(CHUNKS[0].text) * 2 + 10  # two parts of two chunks
    llm = Recorder([(reply(risk()), "end_turn"), (reply(risk("Other risk")), "end_turn")])
    llm.sent = []
    extract_filing(llm, INFO, CHUNKS, max_chars=max_chars)
    batched = [r.req_hash for r in first_requests(real, INFO, CHUNKS, max_chars=max_chars)]
    assert len(batched) == 2 and batched == llm.sent
