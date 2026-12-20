"""Qdrant-backed knowledge store: ingest Markdown (redacted, chunked, embedded) and retrieve citations."""

from __future__ import annotations

import re
import threading
import uuid
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from qdrant_client import QdrantClient
from qdrant_client.http import models as qm

from app.core.config import Settings
from app.core.logging import get_logger
from app.core.redaction import PIIRedactor
from app.core.scopes import is_excluded, scope_of, scope_tree
from app.rag.chunker import chunk_markdown, front_matter
from app.rag.embeddings import Embedder
from app.schemas import Authority, Citation, DocumentStats, IngestedDocument, IngestReport

log = get_logger(__name__)

_ID_NAMESPACE = uuid.UUID("6f1c8a52-2b7e-4c1e-9a55-3d1f0c7b9e10")
_MD_SUFFIXES = (".md", ".markdown")
SNIPPET_CHARS = 600
_TITLE_PREFIX = re.compile(r"^(?:ADR-[\w-]+|RUNBOOK)\s*:\s*", re.IGNORECASE)


def make_qdrant_client(settings: Settings) -> QdrantClient:
    if settings.qdrant_url:
        api_key = settings.qdrant_api_key.get_secret_value() if settings.qdrant_api_key else None
        return QdrantClient(url=settings.qdrant_url, api_key=api_key, timeout=10)
    if settings.qdrant_path == ":memory:":
        return QdrantClient(location=":memory:")
    Path(settings.qdrant_path).mkdir(parents=True, exist_ok=True)
    return QdrantClient(path=settings.qdrant_path)


def normalize_source(path: str) -> str | None:
    """Return a safe relative posix path for a Markdown file, or None if the path is unacceptable."""
    cleaned = path.replace("\\", "/").strip().lstrip("/")
    parts = [p for p in PurePosixPath(cleaned).parts if p not in ("", ".")]
    if not parts or ".." in parts or not parts[-1].lower().endswith(_MD_SUFFIXES):
        return None
    return "/".join(parts)


def document_kind(source: str) -> str:
    name = PurePosixPath(source).name.upper()
    if source.startswith("decisions/") or name.startswith("ADR-HUMAN"):
        return "Human ruling"
    for prefix, kind in (("ADR-", "ADR"), ("RUNBOOK", "Runbook"), ("STANDARD", "Standard")):
        if prefix in name:
            return kind
    return "Doc"


def document_authority(source: str, meta: dict[str, str], context_scopes: Sequence[str] = ()) -> Authority:
    """`authority:` front matter, else `context` inside KNOWLEDGE_CONTEXT_SCOPES, else `rule`.

    An unrecognised value counts as `context`: a typo must not turn background into a basis for decisions.
    """
    declared = meta.get("authority", "").strip().lower()
    if declared == "rule":
        return "rule"
    if declared == "context":
        return "context"
    if declared:
        log.warning("unknown_document_authority", source=source, authority=declared[:40])
        return "context"
    tree = scope_tree(scope_of(source))
    return "context" if any(s in tree for s in context_scopes) else "rule"


def document_title(source: str, first_heading: str) -> str:
    """H1 of the document without an 'ADR-001: ' / 'RUNBOOK: ' prefix; falls back to the file stem."""
    title = first_heading.split(" > ")[0].strip()
    title = _TITLE_PREFIX.sub("", title).strip()
    return title or PurePosixPath(source).stem


def dedupe_citations(citations: list[Citation]) -> list[Citation]:
    """One citation per (source, heading), keeping the best-scoring chunk; sorted by score, descending."""
    best: dict[tuple[str, str], Citation] = {}
    for c in citations:
        key = (c.source, c.heading)
        if key not in best or c.score > best[key].score:
            best[key] = c
    return sorted(best.values(), key=lambda c: -c.score)


def scope_filter(scopes: Sequence[str]) -> qm.Filter | None:
    """Qdrant filter for documents visible from any of `scopes`; None (no filter) when no scope is given.

    Payload per chunk: `scope` (its folder) and `scope_tree` (that folder and its ancestors). Chunks stored
    before scopes existed have neither field and count as company-wide.
    """
    if not scopes:
        return None
    ancestors = sorted({a for s in scopes for a in scope_tree(s)[:-1]})
    should: list[qm.Condition] = [
        qm.IsEmptyCondition(is_empty=qm.PayloadField(key="scope_tree")),  # company-wide
        qm.FieldCondition(key="scope_tree", match=qm.MatchAny(any=list(scopes))),  # the scope and below
    ]
    if ancestors:
        should.append(qm.FieldCondition(key="scope", match=qm.MatchAny(any=ancestors)))  # folders above
    return qm.Filter(should=should)


class KnowledgeStore:
    def __init__(
        self,
        client: QdrantClient,
        embedder: Embedder,
        redactor: PIIRedactor | None = None,
        context_scopes: Sequence[str] = (),
    ) -> None:
        self._client = client
        self._embedder = embedder
        self._redactor = redactor or PIIRedactor()
        self._context_scopes = list(context_scopes)  # documents there default to the `context` layer
        self._lock = threading.RLock()
        self.collection = f"knowledge_{embedder.name}_{embedder.dim}"
        self._ensure_collection()

    @property
    def min_score(self) -> float:
        return self._embedder.min_score

    def _ensure_collection(self) -> None:
        with self._lock:
            if not self._client.collection_exists(self.collection):
                self._client.create_collection(
                    self.collection,
                    vectors_config=qm.VectorParams(size=self._embedder.dim, distance=qm.Distance.COSINE),
                )

    @staticmethod
    def _source_filter(source: str) -> qm.Filter:  # deletes on re-ingest
        return qm.Filter(must=[qm.FieldCondition(key="source", match=qm.MatchValue(value=source))])

    @staticmethod
    def _filter(
        source: str | None = None,
        scopes: Sequence[str] = (),
        exclude: Sequence[str] = (),
        layer: Authority | None = None,
    ) -> qm.Filter | None:
        by_scope = scope_filter(scopes)
        must: list[qm.Condition] = []
        must_not: list[qm.Condition] = []
        if source is not None:
            must.append(qm.FieldCondition(key="source", match=qm.MatchValue(value=source)))
        if exclude:
            must_not.append(qm.FieldCondition(key="source", match=qm.MatchAny(any=list(exclude))))
        background = qm.FieldCondition(key="authority", match=qm.MatchValue(value="context"))
        if layer == "context":
            must.append(background)
        elif layer == "rule":
            must_not.append(background)  # chunks stored before layers existed have no field: rules
        if not must and not must_not:
            return by_scope
        return qm.Filter(
            must=must or None, should=by_scope.should if by_scope else None, must_not=must_not or None
        )

    # ---- ingestion -------------------------------------------------------------------------------
    def ingest(self, files: dict[str, str]) -> IngestReport:
        report = IngestReport()
        for raw_path, content in files.items():
            source = normalize_source(raw_path)
            if source is None:
                report.skipped.append(raw_path)
                continue
            doc = self._ingest_one(source, content)
            if doc is None:
                report.skipped.append(raw_path)
            else:
                report.documents.append(doc)
        return report

    def _ingest_one(self, source: str, content: str) -> IngestedDocument | None:
        redacted = self._redactor.redact(content)
        chunks = chunk_markdown(source, redacted.text)
        if not chunks:
            return None
        authority = document_authority(source, front_matter(content), self._context_scopes)
        vectors = self._embedder.embed_documents([c.embedding_text for c in chunks])
        scope = scope_of(source)
        points = [
            qm.PointStruct(
                id=str(uuid.uuid5(_ID_NAMESPACE, f"{source}#{c.index}")),
                vector=vec,
                payload={
                    "source": source,
                    "scope": scope,
                    "scope_tree": scope_tree(scope),
                    "authority": authority,
                    "heading": c.heading,
                    "text": c.text,
                    "index": c.index,
                },
            )
            for c, vec in zip(chunks, vectors, strict=True)
        ]
        with self._lock:
            self._client.delete(
                self.collection, points_selector=qm.FilterSelector(filter=self._source_filter(source))
            )
            self._client.upsert(self.collection, points=points)
        return IngestedDocument(
            source=source, chunks=len(chunks), redactions=redacted.counts, authority=authority
        )

    def ingest_directory(self, directory: str | Path) -> IngestReport:
        root = Path(directory)
        if not root.is_dir():
            return IngestReport()
        files = {
            p.relative_to(root).as_posix(): p.read_text(encoding="utf-8")
            for p in sorted(root.rglob("*"))
            if p.is_file() and p.suffix.lower() in _MD_SUFFIXES
        }
        return self.ingest(files)

    # ---- retrieval -------------------------------------------------------------------------------
    def search(
        self,
        query: str,
        k: int = 5,
        *,
        min_score: float | None = None,
        source: str | None = None,
        scopes: Sequence[str] = (),
        exclude: Sequence[str] = (),
        layer: Authority | None = None,
    ) -> list[Citation]:
        """Top-k citations; `scopes` limits them to what those scopes see (see app.rag.scopes).

        `exclude` lists exact document paths (resolve glob patterns once per request with `matching_sources`).
        `layer` restricts the search to rules or to background; None searches both (retrieval inspector).
        """
        if not query.strip():
            return []
        vector = self._embedder.embed_query(self._redactor.redact(query).text)
        threshold = self.min_score if min_score is None else min_score
        with self._lock:
            response = self._client.query_points(
                self.collection,
                query=vector,
                limit=k * 3,  # over-fetch: long sections are split into several chunks under one heading
                score_threshold=threshold,
                query_filter=self._filter(source, scopes, exclude, layer),
                with_payload=True,
            )
        return dedupe_citations([self._citation(p.payload or {}, p.score) for p in response.points])[:k]

    @staticmethod
    def _citation(payload: dict[str, Any], score: float) -> Citation:
        return Citation(
            source=str(payload.get("source", "")),
            heading=str(payload.get("heading", "")),
            snippet=str(payload.get("text", ""))[:SNIPPET_CHARS],
            score=round(float(score), 4),
            authority="context" if payload.get("authority") == "context" else "rule",
        )

    def _scroll(
        self, source: str | None = None, scopes: Sequence[str] = (), layer: Authority | None = None
    ) -> list[dict[str, Any]]:
        payloads: list[dict[str, Any]] = []
        offset: Any = None
        with self._lock:
            while True:
                points, offset = self._client.scroll(
                    self.collection,
                    scroll_filter=self._filter(source, scopes, layer=layer),
                    limit=256,
                    offset=offset,
                    with_payload=True,
                    with_vectors=False,
                )
                payloads.extend(p.payload or {} for p in points)
                if offset is None:
                    return payloads

    def list_documents(self, scopes: Sequence[str] = (), layer: Authority | None = None) -> list[str]:
        return sorted({str(p.get("source")) for p in self._scroll(scopes=scopes, layer=layer)})

    def matching_sources(self, patterns: Sequence[str]) -> list[str]:
        """Stored document paths matching any of the (normalized) glob patterns."""
        if not patterns:
            return []
        return [s for s in self.list_documents() if is_excluded(s, patterns)]

    def scope_exists(self, scope: str) -> bool:
        """True when at least one document lives in `scope` or below it."""
        condition = qm.FieldCondition(key="scope_tree", match=qm.MatchValue(value=scope))
        with self._lock:
            return self._client.count(self.collection, count_filter=qm.Filter(must=[condition])).count > 0

    def document_stats(self) -> list[DocumentStats]:
        """Per-document title, kind, section/chunk/word counts from one scroll over the stored payloads."""
        by_source: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for payload in self._scroll():
            by_source[str(payload.get("source", ""))].append(payload)
        stats = []
        for source, payloads in sorted(by_source.items()):
            payloads.sort(key=lambda p: int(p.get("index", 0)))
            headings = [str(p.get("heading", "")) for p in payloads]
            stats.append(
                DocumentStats(
                    source=source,
                    scope=scope_of(source),
                    authority="context" if payloads[0].get("authority") == "context" else "rule",
                    title=document_title(source, headings[0]),
                    kind=document_kind(source),
                    sections=len(set(headings)),
                    chunks=len(payloads),
                    words=sum(len(str(p.get("text", "")).split()) for p in payloads),
                )
            )
        return stats

    def get_sections(self, source: str) -> list[tuple[str, str]]:
        """(heading_path, text) pairs of a document in original order."""
        payloads = sorted(self._scroll(source), key=lambda p: int(p.get("index", 0)))
        return [(str(p.get("heading", "")), str(p.get("text", ""))) for p in payloads]

    def get_document(self, source: str) -> str | None:
        sections = self.get_sections(source)
        if not sections:
            return None
        return "\n\n".join(f"## {h.split(' > ')[-1]}\n{t}" if h else t for h, t in sections)

    def count(self) -> int:
        with self._lock:
            return self._client.count(self.collection).count
