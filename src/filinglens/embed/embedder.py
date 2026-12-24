"""Local sentence embeddings (default BAAI/bge-small-en-v1.5, 384 dims, CPU).

Passages are embedded as-is; queries get the model's search instruction prefix. Vectors are
L2-normalised, so cosine similarity = inner product.
"""

from __future__ import annotations

import threading
from functools import lru_cache
from typing import Protocol

import numpy as np

from filinglens.config import load_yaml


class Embedder(Protocol):
    dim: int

    def count_tokens(self, texts: list[str]) -> list[int]: ...
    def embed_passages(self, texts: list[str]) -> np.ndarray: ...
    def embed_query(self, text: str) -> np.ndarray: ...


class SentenceTransformerEmbedder:
    def __init__(self, model_name: str, dim: int, query_instruction: str = "") -> None:
        self.model_name = model_name
        self.dim = dim
        self.query_instruction = query_instruction
        self._model = None
        self._lock = threading.Lock()

    @property
    def model(self):
        with self._lock:
            if self._model is None:
                from sentence_transformers import SentenceTransformer

                self._model = SentenceTransformer(self.model_name, device="cpu")
                got = self._model.get_embedding_dimension()
                if got != self.dim:
                    raise ValueError(f"{self.model_name} has {got} dims, config says {self.dim}")
            return self._model

    def count_tokens(self, texts: list[str]) -> list[int]:
        if not texts:
            return []
        enc = self.model.tokenizer(texts, add_special_tokens=False)["input_ids"]
        return [len(ids) for ids in enc]

    def embed_passages(self, texts: list[str], batch_size: int = 32) -> np.ndarray:
        return self.model.encode(
            texts,
            batch_size=batch_size,
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=False,
        )

    def embed_query(self, text: str) -> np.ndarray:
        return self.model.encode(
            [self.query_instruction + text],
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=False,
        )[0]


@lru_cache
def get_embedder() -> SentenceTransformerEmbedder:
    cfg = load_yaml("pipeline.yaml")
    return SentenceTransformerEmbedder(
        cfg["embedding_model"], int(cfg["embedding_dim"]), cfg.get("query_instruction", "")
    )
