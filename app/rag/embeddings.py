"""Embedding backends: fastembed (bge-small, local ONNX) and a deterministic offline hashing embedder."""

from __future__ import annotations

import hashlib
import math
import re
import threading
from typing import Any, Protocol

_TOKEN = re.compile(r"[a-z0-9]+")
_STOPWORDS_WORDS = (
    "a an and are as at be by can do does for from has have how i in is it its of on or our should so "
    "that the their then there these this to was we what when which will with without you your into "
    "not no any all us use using used"
)
STOPWORDS = frozenset(_STOPWORDS_WORDS.split())


def stem(token: str) -> str:
    """Tiny suffix stripper so 'retries', 'retrying' and 'retry' share a bucket."""
    for suffix, repl in (("ies", "y"), ("ing", ""), ("ed", ""), ("es", ""), ("s", "")):
        if token.endswith(suffix) and len(token) - len(suffix) >= 3:
            return token[: -len(suffix)] + repl
    return token


def tokenize(text: str) -> list[str]:
    return [stem(t) for t in _TOKEN.findall(text.lower()) if t not in STOPWORDS and len(t) > 1]


class Embedder(Protocol):
    name: str
    dim: int
    min_score: float  # retrieval score threshold appropriate for this backend

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


class HashingEmbedder:
    """Deterministic bag-of-words feature hashing (signed, sublinear tf, L2-normalised). Offline, no model."""

    name = "hashing"
    min_score = 0.16

    def __init__(self, dim: int = 384) -> None:
        self.dim = dim

    def _vector(self, text: str) -> list[float]:
        counts: dict[str, int] = {}
        for tok in tokenize(text):
            counts[tok] = counts.get(tok, 0) + 1
        vec = [0.0] * self.dim
        for tok, n in counts.items():
            digest = hashlib.blake2b(tok.encode(), digest_size=8).digest()
            idx = int.from_bytes(digest[:4], "little") % self.dim
            sign = 1.0 if digest[4] & 1 else -1.0
            vec[idx] += sign * (1.0 + math.log(n))
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._vector(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vector(text)


class FastEmbedEmbedder:
    """BAAI/bge-small-en-v1.5 via fastembed (ONNX, CPU). The model is downloaded/loaded on first use."""

    name = "fastembed"
    dim = 384
    # Calibrated on the seed KB with the real model (eval gate runs with VERDICT_EVAL_EMBEDDING=fastembed):
    # on-topic queries score 0.68-0.91, off-topic ones ("choose a CSS framework") 0.52-0.61. bge-small
    # cosine scores are compressed into ~0.5-0.9, so 0.55 let off-topic questions count as "grounded".
    min_score = 0.65

    def __init__(self, model_name: str = "BAAI/bge-small-en-v1.5") -> None:
        self._model_name = model_name
        self._model: Any = None
        self._lock = threading.Lock()

    def _get(self) -> Any:
        with self._lock:
            if self._model is None:
                from fastembed import TextEmbedding

                self._model = TextEmbedding(model_name=self._model_name)
            return self._model

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [vec.tolist() for vec in self._get().embed(texts)]

    def embed_query(self, text: str) -> list[float]:
        return next(iter(self._get().query_embed(text))).tolist()


def make_embedder(backend: str) -> Embedder:
    return HashingEmbedder() if backend == "hashing" else FastEmbedEmbedder()
