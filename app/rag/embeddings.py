"""Embedding backends: fastembed (local ONNX models) and a deterministic offline hashing embedder."""

from __future__ import annotations

import hashlib
import math
import re
import threading
from dataclasses import dataclass
from typing import Any, Protocol

from app.core.config import DEFAULT_EMBEDDING_MODEL

# Unicode-aware: letters and digits of any script, so "zależność" stays one token instead of "zale" + "no".
_TOKEN = re.compile(r"[^\W_]+")
# English only. Other languages still match on exact word forms; they just keep their function words.
_STOPWORDS_WORDS = (
    "a an and are as at be by can do does for from has have how i in is it its of on or our should so "
    "that the their then there these this to was we what when which will with without you your into "
    "not no any all us use using used"
)
STOPWORDS = frozenset(_STOPWORDS_WORDS.split())
_SLUG = re.compile(r"[^a-z0-9]+")


def stem(token: str) -> str:
    """Tiny English suffix stripper so 'retries', 'retrying' and 'retry' share a bucket."""
    for suffix, repl in (("ies", "y"), ("ing", ""), ("ed", ""), ("es", ""), ("s", "")):
        if token.endswith(suffix) and len(token) - len(suffix) >= 3:
            return token[: -len(suffix)] + repl
    return token


def tokenize(text: str) -> list[str]:
    return [stem(t) for t in _TOKEN.findall(text.lower()) if t not in STOPWORDS and len(t) > 1]


class Embedder(Protocol):
    name: str  # part of the Qdrant collection name: vectors from different models must never mix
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


@dataclass(frozen=True)
class EmbeddingModel:
    """A fastembed model with a retrieval threshold measured on this project's knowledge base."""

    name: str
    dim: int
    min_score: float
    languages: str
    # Set for models fastembed does not ship: registered as a custom ONNX model (mean pooling, normalised).
    hf_repo: str | None = None
    model_file: str = "onnx/model.onnx"


# Cosine scores are model-specific, so each threshold is measured, never copied: on-topic queries must clear
# it and off-topic ones ("choose a CSS framework") must not. See docs/ARCHITECTURE.md (ADR-A11).
KNOWN_MODELS: dict[str, EmbeddingModel] = {
    m.name: m
    for m in (
        # Seed KB: on-topic 0.68-0.91, off-topic 0.52-0.61. bge-small compresses scores into ~0.5-0.9.
        # English only: off-topic Polish queries score 0.64-0.74, so no threshold works for other languages.
        EmbeddingModel("BAAI/bge-small-en-v1.5", 384, 0.65, "English"),
        # Hybrid retrieval (ADR-A25, the default), INT8, all eval sets plus examples/probes.json (43 on-topic,
        # 15 off-topic questions; ADR-A26): on-topic 0.40-0.83, off-topic at most 0.305. 0.35 sits in the
        # middle of that gap; 0.30 grounds an off-topic question. With RETRIEVAL_MODE=dense, 0.35 keeps 91% of
        # the on-topic questions (0.40: 84%) and still grounds no off-topic one. fp16, ~800 MB peak app RSS.
        EmbeddingModel(
            "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2", 384, 0.35, "~50 languages"
        ),
        # Same model, INT8 weights (112 MB instead of 224 MB): scores within ~0.03 of fp16, same threshold.
        EmbeddingModel(
            "paraphrase-multilingual-MiniLM-L12-v2-int8",
            384,
            0.35,
            "~50 languages",
            hf_repo="Xenova/paraphrase-multilingual-MiniLM-L12-v2",
            model_file="onnx/model_int8.onnx",
        ),
    )
}


def model_slug(model_name: str) -> str:
    """Collection-safe form of a model name: 'BAAI/bge-small-en-v1.5' -> 'baai-bge-small-en-v1-5'."""
    return _SLUG.sub("-", model_name.lower()).strip("-")


class FastEmbedEmbedder:
    """A fastembed model (ONNX, CPU). The model is downloaded/loaded on first use."""

    def __init__(self, model_name: str = DEFAULT_EMBEDDING_MODEL, min_score: float | None = None) -> None:
        known = KNOWN_MODELS.get(model_name)
        if known is None and min_score is None:
            raise ValueError(
                f"No measured retrieval threshold for embedding model {model_name!r}; "
                f"set EMBEDDING_MIN_SCORE or use one of {sorted(KNOWN_MODELS)}"
            )
        self.name = f"fastembed-{model_slug(model_name)}"
        self.dim = known.dim if known else _supported_dim(model_name)
        self.min_score = min_score if min_score is not None else known.min_score  # type: ignore[union-attr]
        self._model_name = model_name
        self._custom = known if known and known.hf_repo else None
        self._model: Any = None
        self._lock = threading.Lock()

    def _get(self) -> Any:
        with self._lock:
            if self._model is None:
                from fastembed import TextEmbedding

                if self._custom:
                    _register_custom(self._custom)
                # The ORT arena keeps the peak activation memory of the largest batch for the process lifetime
                # (+100-180 MB measured); without it memory follows the actual batch.
                self._model = TextEmbedding(model_name=self._model_name, enable_cpu_mem_arena=False)
            return self._model

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [vec.tolist() for vec in self._get().embed(texts)]

    def embed_query(self, text: str) -> list[float]:
        return next(iter(self._get().query_embed(text))).tolist()


_custom_lock = threading.Lock()


def _register_custom(model: EmbeddingModel) -> None:
    """Register a model fastembed does not ship (idempotent: fastembed's registry is process-wide)."""
    from fastembed import TextEmbedding
    from fastembed.common.model_description import ModelSource, PoolingType

    with _custom_lock:
        if any(m["model"].lower() == model.name.lower() for m in TextEmbedding.list_supported_models()):
            return
        TextEmbedding.add_custom_model(
            model.name,
            pooling=PoolingType.MEAN,
            normalization=True,
            sources=ModelSource(hf=model.hf_repo),
            dim=model.dim,
            model_file=model.model_file,
        )


def _supported_dim(model_name: str) -> int:
    """Vector size of a model fastembed supports but we have not calibrated (no download needed)."""
    from fastembed import TextEmbedding

    for spec in TextEmbedding.list_supported_models():
        if spec["model"].lower() == model_name.lower():
            return int(spec["dim"])
    raise ValueError(f"fastembed does not support embedding model {model_name!r}")


def make_embedder(
    backend: str, model_name: str = DEFAULT_EMBEDDING_MODEL, min_score: float | None = None
) -> Embedder:
    if backend == "hashing":
        hashing = HashingEmbedder()
        if min_score is not None:
            hashing.min_score = min_score
        return hashing
    return FastEmbedEmbedder(model_name, min_score)
