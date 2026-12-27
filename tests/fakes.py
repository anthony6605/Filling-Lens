"""Test doubles shared by unit and integration tests. Nothing here touches the network."""

from __future__ import annotations

import hashlib
import json
import re
from types import SimpleNamespace

import numpy as np


class HashEmbedder:
    """Deterministic bag-of-words embedder: shared words -> similar vectors."""

    dim = 384

    def count_tokens(self, texts):
        return [len(t.split()) for t in texts]

    def _vec(self, text):
        v = np.zeros(self.dim)
        for w in re.findall(r"[a-z]+", text.lower()):
            v[int(hashlib.md5(w.encode()).hexdigest(), 16) % self.dim] += 1.0  # noqa: S324
        n = np.linalg.norm(v)
        return v / n if n else v

    def embed_passages(self, texts):
        return np.array([self._vec(t) for t in texts])

    def embed_query(self, text):
        return self._vec(text)


class FakeSdk:
    """Stands in for anthropic.Anthropic(): returns queued replies, records requests."""

    def __init__(self, replies, *, input_tokens=1000, output_tokens=200, stop_reason="end_turn"):
        self.replies = list(replies)
        self.requests = []
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.stop_reason = stop_reason
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **params):
        self.requests.append(params)
        text = self.replies.pop(0)
        return SimpleNamespace(
            content=[
                SimpleNamespace(type="thinking", thinking=""),
                SimpleNamespace(type="text", text=text),
            ],
            usage=SimpleNamespace(
                input_tokens=self.input_tokens,
                output_tokens=self.output_tokens,
                cache_creation_input_tokens=0,
                cache_read_input_tokens=0,
            ),
            stop_reason=self.stop_reason,
        )


def route_reply(
    route, tickers, *, metrics=(), fiscal_years=(), last_n_years=None, items=(), forms=(),
    fiscal_quarters=(), what_changed=False,
):  # fmt: skip
    """The router's structured-output JSON, as the API would return it."""
    return json.dumps(
        {
            "route": route,
            "tickers": list(tickers),
            "fiscal_years": list(fiscal_years),
            "last_n_years": last_n_years,
            "metrics": list(metrics),
            "items": list(items),
            "forms": list(forms),
            "fiscal_quarters": list(fiscal_quarters),
            "what_changed": what_changed,
        }
    )


class FakeBatchSdk(FakeSdk):
    """FakeSdk plus messages.batches: each batch answers its requests from `replies` (by
    order), after `polls` status checks. `fail` lists request indexes that error."""

    def __init__(self, replies, *, polls=1, fail=(), stop_reasons=None, **kw):
        super().__init__(replies, **kw)
        self.polls, self.fail = polls, set(fail)
        self.stop_reasons = stop_reasons or {}
        self.batches: dict[str, dict] = {}
        self.messages.batches = SimpleNamespace(
            create=self._b_create, retrieve=self._b_retrieve, results=self._b_results
        )
        self._n = 0

    def _b_create(self, *, requests):
        bid = f"msgbatch_{len(self.batches) + 1:03d}"
        self.batches[bid] = {"requests": list(requests), "checks": 0}
        return SimpleNamespace(id=bid, processing_status="in_progress")

    def _b_retrieve(self, bid):
        b = self.batches[bid]
        b["checks"] += 1
        done = b["checks"] > self.polls
        counts = SimpleNamespace(processing=0 if done else len(b["requests"]), succeeded=0)
        return SimpleNamespace(
            id=bid, processing_status="ended" if done else "in_progress", request_counts=counts
        )

    def _b_results(self, bid):
        for req in self.batches[bid]["requests"]:
            i = self._n
            self._n += 1
            if i in self.fail:
                err = SimpleNamespace(error=SimpleNamespace(type="overloaded_error"))
                yield SimpleNamespace(
                    custom_id=req["custom_id"], result=SimpleNamespace(type="errored", error=err)
                )
                continue
            self.requests.append(req["params"])
            msg = SimpleNamespace(
                model=req["params"]["model"],
                content=[SimpleNamespace(type="text", text=self.replies.pop(0))],
                usage=SimpleNamespace(
                    input_tokens=self.input_tokens, output_tokens=self.output_tokens,
                    cache_creation_input_tokens=0, cache_read_input_tokens=0,
                ),
                stop_reason=self.stop_reasons.get(i, self.stop_reason),
            )  # fmt: skip
            yield SimpleNamespace(
                custom_id=req["custom_id"], result=SimpleNamespace(type="succeeded", message=msg)
            )
