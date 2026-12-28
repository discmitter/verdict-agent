"""Qdrant-backed knowledge store: ingest Markdown (redacted, chunked, embedded) and retrieve citations."""

from __future__ import annotations

import hashlib
import re
import threading
import unicodedata
import uuid
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from time import perf_counter
from typing import Any

from qdrant_client import QdrantClient
from qdrant_client.http import models as qm

from app.core.config import Settings
from app.core.injection import detect_injection
from app.core.logging import get_logger
from app.core.redaction import PIIRedactor
from app.core.scopes import is_excluded, scope_of, scope_tree
from app.rag import lexical
from app.rag.chunker import Chunk, chunk_markdown, front_matter
from app.rag.embeddings import Embedder
from app.schemas import Authority, Citation, DocumentStats, IngestedDocument, IngestReport, IngestStatus

log = get_logger(__name__)

_ID_NAMESPACE = uuid.UUID("6f1c8a52-2b7e-4c1e-9a55-3d1f0c7b9e10")
_MD_SUFFIXES = (".md", ".markdown")
SNIPPET_CHARS = 600
SEARCH_ROUNDS = 3  # with per_source: queries per search, each without the documents already at their cap
_TITLE_PREFIX = re.compile(r"^(?:ADR-[\w-]+|RUNBOOK)\s*:\s*", re.IGNORECASE)
# Part of every content hash. Bump it when chunking or the chunk payload changes: every document is then
# re-embedded once on the next ingest instead of keeping chunks in the old format.
INGEST_FORMAT = "1"
# Who wrote a document into the index. A directory re-index prunes only the documents it wrote itself.
ORIGIN_UPLOAD = "upload"  # API, UI and `verdict ingest`
ORIGIN_KNOWLEDGE = "knowledge"  # KNOWLEDGE_DIR (seed on startup, `verdict reindex`)
ORIGIN_RULING = "ruling"  # human rulings written by `resolve` (DATA_DIR/decisions)
# Writers the operator controls: their `authority: rule` front matter may promote a document inside a
# context scope. Uploads (and any origin not listed) cannot (ADR-A38).
TRUSTED_ORIGINS = frozenset({ORIGIN_KNOWLEDGE, ORIGIN_RULING})
# Chunk payload key: the injection markers found at ingest. Non-empty: never retrieved (ADR-A38).
INJECTION_MARKERS = "injection_markers"
PROMOTION_IGNORED = (
    "`authority: rule` ignored: an upload inside KNOWLEDGE_CONTEXT_SCOPES stays context; "
    "put the document in KNOWLEDGE_DIR to make it a rule"
)
# Collection layout. v2 (ADR-A25): a named dense vector plus a sparse BM25 vector for hybrid retrieval.
# An index in the old layout (one unnamed dense vector) is copied into the new collection on start,
# vectors reused and sparse vectors computed from the stored text, so uploads and rulings survive.
COLLECTION_LAYOUT = "v2"
DENSE = "dense"
SPARSE = "sparse"
_MIGRATE_BATCH = 256
_STATE_KEYS = ["source", "content_hash", "origin"]


def make_qdrant_client(settings: Settings) -> QdrantClient:
    if settings.qdrant_url:
        api_key = settings.qdrant_api_key.get_secret_value() if settings.qdrant_api_key else None
        return QdrantClient(url=settings.qdrant_url, api_key=api_key, timeout=10)
    if settings.qdrant_path == ":memory:":
        return QdrantClient(location=":memory:")
    Path(settings.qdrant_path).mkdir(parents=True, exist_ok=True)
    return QdrantClient(path=settings.qdrant_path)


def normalize_source(path: str) -> str | None:
    """Return a safe relative posix path (NFC) for a Markdown file, or None if the path is unacceptable."""
    cleaned = unicodedata.normalize("NFC", path.replace("\\", "/").strip().lstrip("/"))
    if any(unicodedata.category(c) == "Cc" for c in cleaned):
        return None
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


def declared_authority(meta: dict[str, str]) -> str:
    """The `authority:` front matter value, normalised ("" when absent)."""
    return meta.get("authority", "").strip().lower()


def in_context_scope(source: str, context_scopes: Sequence[str]) -> bool:
    tree = scope_tree(scope_of(source))
    return any(s in tree for s in context_scopes)


def document_authority(
    source: str, meta: dict[str, str], context_scopes: Sequence[str] = (), *, trusted: bool = False
) -> Authority:
    """`authority:` front matter, else `context` inside KNOWLEDGE_CONTEXT_SCOPES, else `rule`.

    `authority: context` demotes everywhere. `authority: rule` promotes a document inside a context scope
    only when it is `trusted` (KNOWLEDGE_DIR or a human ruling, see TRUSTED_ORIGINS): an upload there stays
    `context`, so a PR description or review cannot make itself a basis for decisions (ADR-A38). An
    unrecognised value counts as `context`: a typo must not turn background into a basis for decisions.
    """
    declared = declared_authority(meta)
    background = in_context_scope(source, context_scopes)
    if declared == "context":
        return "context"
    if declared and declared != "rule":
        log.warning("unknown_document_authority", source=source, authority=declared[:40])
        return "context"
    if declared == "rule" and (trusted or not background):
        return "rule"
    return "context" if background else "rule"


def document_title(source: str, first_heading: str) -> str:
    """H1 of the document without an 'ADR-001: ' / 'RUNBOOK: ' prefix; falls back to the file stem."""
    title = first_heading.split(" > ")[0].strip()
    title = _TITLE_PREFIX.sub("", title).strip()
    return title or PurePosixPath(source).stem


def content_hash(
    redacted_text: str, authority: Authority, collection: str, markers: Sequence[str] = ()
) -> str:
    """Everything that shapes a document's chunks and vectors; a different value means re-embed it.

    The text is the redacted one, so no raw PII is fingerprinted. The authority is included because it comes
    from KNOWLEDGE_CONTEXT_SCOPES and the document's origin as well as from the text: changing that setting,
    or uploading a KNOWLEDGE_DIR file, must re-index the documents it moves between layers. Injection
    markers are included (only when there are any, so unflagged hashes stay as they were) because a new
    marker pattern can flag a stored document without changing its text or layer. The collection names
    the embedding model and dimension.
    """
    digest = hashlib.sha256()
    for part in (INGEST_FORMAT, collection, authority, redacted_text, *markers):
        digest.update(part.encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


@dataclass
class StoredDocument:
    """What the index holds for one source: the content hashes and origins found on its chunks."""

    hashes: set[str] = field(default_factory=set)
    origins: set[str] = field(default_factory=set)

    def is_current(self, digest: str) -> bool:
        # Chunks written before hashing existed have no hash, so they never match and are re-ingested once.
        return self.hashes == {digest}


def dedupe_citations(citations: list[Citation]) -> list[Citation]:
    """One citation per (source, heading), keeping the best-scoring chunk; sorted by score, descending."""
    best: dict[tuple[str, str], Citation] = {}
    for c in citations:
        key = (c.source, c.heading)
        if key not in best or c.score > best[key].score:
            best[key] = c
    return sorted(best.values(), key=lambda c: -c.score)


def cap_per_source(citations: list[Citation], per_source: int | None) -> list[Citation]:
    """Keep order, dropping citations once their document already has `per_source`; None: no cap."""
    if per_source is None:
        return citations
    taken: dict[str, int] = {}
    kept: list[Citation] = []
    for c in citations:
        if taken.get(c.source, 0) < per_source:
            taken[c.source] = taken.get(c.source, 0) + 1
            kept.append(c)
    return kept


def render_document(sections: Sequence[tuple[str, str]]) -> str:
    """A document's stored chunks as Markdown: each section under its leaf heading, in original order."""
    parts: list[str] = []
    previous: str | None = None
    for heading, text in sections:
        new_section = heading and heading != previous  # a long section's later chunks share its heading
        parts.append(f"## {heading.split(' > ')[-1]}\n{text}" if new_section else text)
        previous = heading
    return "\n\n".join(parts)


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
        snippet_chars: int = SNIPPET_CHARS,
        section_chars: int = 0,
        retrieval_mode: str = "hybrid",
        lexical_weight: float = 0.15,
    ) -> None:
        self._client = client
        self._embedder = embedder
        self._redactor = redactor or PIIRedactor()
        self._context_scopes = list(context_scopes)  # documents there default to the `context` layer
        self._snippet_chars = snippet_chars  # one chunk's text per citation (SNIPPET_CHARS)
        self._section_chars = section_chars  # a rule document or section this short is cited whole; 0 = off
        self._lock = threading.RLock()
        self._reindex_lock = threading.Lock()  # one directory re-index at a time
        self._hybrid = retrieval_mode == "hybrid"  # RETRIEVAL_MODE; `dense`: cosine only
        self._lexical_weight = lexical_weight  # HYBRID_LEXICAL_WEIGHT
        self._legacy_collection = f"knowledge_{embedder.name}_{embedder.dim}"
        self.collection = f"{self._legacy_collection}_{COLLECTION_LAYOUT}"
        self._ensure_collection()

    @property
    def min_score(self) -> float:
        return self._embedder.min_score

    def _ensure_collection(self) -> None:
        with self._lock:
            if self._client.collection_exists(self.collection):
                return
            self._client.create_collection(
                self.collection,
                vectors_config={DENSE: qm.VectorParams(size=self._embedder.dim, distance=qm.Distance.COSINE)},
                sparse_vectors_config={SPARSE: qm.SparseVectorParams(modifier=qm.Modifier.IDF)},
            )
            if self._client.collection_exists(self._legacy_collection):
                self._migrate_legacy()

    def _migrate_legacy(self) -> None:
        """Copy an old-layout index: dense vectors reused, sparse vectors computed from the stored text.

        The old collection stays untouched (a rollback still finds it); delete it by hand once settled.
        """
        copied, offset = 0, None
        while True:
            points, offset = self._client.scroll(
                self._legacy_collection,
                limit=_MIGRATE_BATCH,
                offset=offset,
                with_payload=True,
                with_vectors=True,
            )
            batch = [
                qm.PointStruct(
                    id=p.id,
                    vector={DENSE: p.vector, SPARSE: self._sparse(_payload_text(p.payload or {}))},
                    payload=p.payload,
                )
                for p in points
                if isinstance(p.vector, list)
            ]
            if batch:
                self._client.upsert(self.collection, points=batch)
                copied += len(batch)
            if offset is None:
                break
        log.info("collection_migrated", source=self._legacy_collection, target=self.collection, chunks=copied)

    @staticmethod
    def _sparse(text: str) -> qm.SparseVector:
        indices, values = lexical.sparse_document(text)
        return qm.SparseVector(indices=indices, values=values)

    @staticmethod
    def _source_filter(source: str) -> qm.Filter:  # every chunk of one document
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
    def ingest(self, files: dict[str, str], origin: str = ORIGIN_UPLOAD) -> IngestReport:
        """Index documents; one whose content hash is already stored is reported `unchanged`, not embedded."""
        start = perf_counter()
        sources = {raw: normalize_source(raw) for raw in files}
        stored = self._stored_documents([s for s in sources.values() if s])
        report = self._ingest_files(files, sources, stored, origin)
        report.duration_ms = round((perf_counter() - start) * 1000, 2)
        return report

    def _ingest_files(
        self,
        files: dict[str, str],
        sources: dict[str, str | None],
        stored: dict[str, StoredDocument],
        origin: str,
    ) -> IngestReport:
        report = IngestReport()
        for raw_path, content in files.items():
            source = sources[raw_path]
            doc = None if source is None else self._ingest_one(source, content, origin, stored.get(source))
            if doc is None:
                report.skipped.append(raw_path)
            else:
                report.documents.append(doc)
        return report

    def _ingest_one(
        self, source: str, content: str, origin: str, stored: StoredDocument | None
    ) -> IngestedDocument | None:
        redacted = self._redactor.redact(content)
        chunks = chunk_markdown(source, redacted.text)
        if not chunks:
            return None
        authority, warnings = self._authority(source, front_matter(content), origin)
        markers = detect_injection(redacted.text)  # the redacted text is what the chunks store
        if markers:
            authority = "context"  # never a basis, and search never returns it (ADR-A38)
            warnings.append(
                f"prompt-injection markers ({', '.join(markers)}): stored as context, never retrieved"
            )
            log.warning("knowledge_injection_flagged", source=source, origin=origin, markers=markers)
        digest = content_hash(redacted.text, authority, self.collection, markers)
        status: IngestStatus = "added" if stored is None else "updated"
        if stored is not None and stored.is_current(digest):
            if stored.origins != {origin}:
                self._set_origin(source, origin)  # the latest writer owns the document (ADR-A13)
            status = "unchanged"
        else:
            self._write_chunks(source, chunks, authority, digest, origin, markers)
        return IngestedDocument(
            source=source,
            chunks=len(chunks),
            redactions=redacted.counts,
            authority=authority,
            status=status,
            injection_markers=markers,
            warnings=warnings,
        )

    def _authority(self, source: str, meta: dict[str, str], origin: str) -> tuple[Authority, list[str]]:
        """The layer from front matter and KNOWLEDGE_CONTEXT_SCOPES; a warning when a promotion is ignored."""
        authority = document_authority(source, meta, self._context_scopes, trusted=origin in TRUSTED_ORIGINS)
        if authority == "context" and declared_authority(meta) == "rule":
            log.warning("authority_promotion_ignored", source=source, origin=origin)
            return authority, [PROMOTION_IGNORED]
        return authority, []

    def _write_chunks(
        self,
        source: str,
        chunks: Sequence[Chunk],
        authority: Authority,
        digest: str,
        origin: str,
        markers: Sequence[str] = (),
    ) -> None:
        vectors = self._embedder.embed_documents([c.embedding_text for c in chunks])
        scope = scope_of(source)
        points = [
            qm.PointStruct(
                id=str(uuid.uuid5(_ID_NAMESPACE, f"{source}#{c.index}")),
                vector={DENSE: vec, SPARSE: self._sparse(c.embedding_text)},
                payload={
                    "source": source,
                    "scope": scope,
                    "scope_tree": scope_tree(scope),
                    "authority": authority,
                    "heading": c.heading,
                    "text": c.text,
                    "index": c.index,
                    "content_hash": digest,
                    "origin": origin,
                    INJECTION_MARKERS: list(markers),
                },
            )
            for c, vec in zip(chunks, vectors, strict=True)
        ]
        # Upsert first (ids are stable per chunk index), then drop what the new version did not overwrite:
        # leftover chunks of a longer old version, or legacy chunks without a hash. Searches never see the
        # document missing, and a crash in between leaves mixed hashes, which the next ingest re-indexes.
        stale = qm.Filter(
            must=[qm.FieldCondition(key="source", match=qm.MatchValue(value=source))],
            must_not=[qm.FieldCondition(key="content_hash", match=qm.MatchValue(value=digest))],
        )
        with self._lock:
            self._client.upsert(self.collection, points=points)
            self._client.delete(self.collection, points_selector=qm.FilterSelector(filter=stale))

    def _set_origin(self, source: str, origin: str) -> None:
        with self._lock:
            self._client.set_payload(
                self.collection, payload={"origin": origin}, points=self._source_filter(source)
            )

    def _stored_documents(self, sources: Sequence[str] | None = None) -> dict[str, StoredDocument]:
        """Hashes and origins per stored source: of `sources`, or of the whole index when None."""
        if sources is not None and not sources:
            return {}
        flt = None
        if sources is not None:
            match = qm.MatchAny(any=sorted(set(sources)))
            flt = qm.Filter(must=[qm.FieldCondition(key="source", match=match)])
        stored: dict[str, StoredDocument] = defaultdict(StoredDocument)
        for payload in self._scroll_filtered(flt, keys=_STATE_KEYS):
            doc = stored[str(payload.get("source", ""))]
            doc.hashes.add(str(payload.get("content_hash", "")))
            doc.origins.add(str(payload.get("origin", "")))
        return dict(stored)

    def ingest_directory(
        self, directory: str | Path, *, origin: str = ORIGIN_KNOWLEDGE, prune: bool = False
    ) -> IngestReport:
        """Incrementally index every Markdown file under `directory` (sources are paths relative to it).

        `prune` removes the documents this origin wrote earlier whose file is gone (or no longer yields
        chunks). Documents of other origins (uploads, human rulings) are never pruned. Raises
        FileNotFoundError when `directory` is not a directory.
        """
        root = Path(directory)
        if not root.is_dir():
            raise FileNotFoundError(f"knowledge directory not found: {root}")
        with self._reindex_lock:
            start = perf_counter()
            files = _read_markdown_tree(root)
            stored = self._stored_documents()  # the whole index: pruning needs every source of this origin
            sources = {raw: normalize_source(raw) for raw in files}
            report = self._ingest_files(files, sources, stored, origin)
            if prune:
                report.pruned = self._prune(origin, {d.source for d in report.documents}, stored, bool(files))
            report.duration_ms = round((perf_counter() - start) * 1000, 2)
        log.info(
            "knowledge_reindexed",
            origin=origin,
            added=report.added,
            updated=report.updated,
            unchanged=report.unchanged,
            pruned=len(report.pruned),
            skipped=len(report.skipped),
            chunks=report.total_chunks,
            duration_ms=report.duration_ms,
        )
        return report

    def _prune(
        self, origin: str, keep: set[str], stored: dict[str, StoredDocument], has_files: bool
    ) -> list[str]:
        if not has_files:  # an empty or unmounted folder must not wipe the knowledge base
            log.warning("prune_skipped_empty_directory", origin=origin)
            return []
        gone = sorted(s for s, doc in stored.items() if origin in doc.origins and s not in keep)
        if gone:
            # The origin condition keeps a document that was re-uploaded meanwhile (it has another owner now).
            owned = qm.Filter(
                must=[
                    qm.FieldCondition(key="source", match=qm.MatchAny(any=gone)),
                    qm.FieldCondition(key="origin", match=qm.MatchValue(value=origin)),
                ]
            )
            with self._lock:
                self._client.delete(self.collection, points_selector=qm.FilterSelector(filter=owned))
        return gone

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
        per_source: int | None = None,
        flagged: bool = False,
    ) -> list[Citation]:
        """Top-k citations; `scopes` limits them to what those scopes see (see app.rag.scopes).

        `exclude` lists exact document paths (resolve glob patterns once per request with `matching_sources`).
        `layer` restricts the search to rules or to background; None searches both (retrieval inspector).
        `per_source` caps the hits from one document. When documents at their cap fill the whole page of
        results, the search runs again without them, so a long document cannot hide the others.
        Documents flagged with prompt-injection markers at ingest are never returned (ADR-A38); `flagged`
        searches only them instead, for `flagged_matches`.
        """
        if not query.strip():
            return []
        redacted = self._redactor.redact(query).text
        vector = self._embedder.embed_query(redacted)
        terms = lexical.query_terms(redacted) if self._hybrid else {}
        threshold = self.min_score if min_score is None else min_score
        found: list[Citation] = []
        skip = list(exclude)
        for _ in range(SEARCH_ROUNDS):
            flt = _by_flag(self._filter(source, scopes, skip, layer), flagged)
            scored = (
                self._hybrid_candidates(vector, terms, flt, k * 3)
                if terms
                else self._dense_candidates(vector, flt, k * 3, threshold)
            )
            # Nothing at all in common (score 0) is never a hit, even with a threshold of 0, as in dense mode.
            above = [(payload, score) for payload, score in scored if score >= threshold and score > 0]
            found = dedupe_citations(found + [self._citation(payload, score) for payload, score in above])
            kept = cap_per_source(found, per_source)
            if per_source is None or len(kept) >= k or len(above) < k * 3:  # enough, or nothing more
                break
            counts = Counter(c.source for c in kept)
            skip += sorted(s for s, n in counts.items() if n >= per_source and s not in skip)
        return self._whole_short_rules(cap_per_source(found, per_source)[:k])

    def flagged_matches(
        self, query: str, k: int = 3, *, scopes: Sequence[str] = (), exclude: Sequence[str] = ()
    ) -> list[str]:
        """Sources of flagged documents that match `query` above the threshold (they are never retrieved).

        A verdict reports them as a warning, so a poisoned document that would have matched is visible to
        the caller, not only in the ingest result. One count when nothing is flagged, the usual case.
        """
        with self._lock:
            if not self._client.count(self.collection, count_filter=_by_flag(None, flagged=True)).count:
                return []
        hits = self.search(query, k, scopes=scopes, exclude=exclude, flagged=True)
        return list(dict.fromkeys(c.source for c in hits))

    def _dense_candidates(
        self, vector: list[float], flt: qm.Filter | None, limit: int, threshold: float
    ) -> list[tuple[dict[str, Any], float]]:
        """Cosine only (RETRIEVAL_MODE=dense, or a query with no searchable terms)."""
        with self._lock:
            points = self._client.query_points(
                self.collection,
                query=vector,
                using=DENSE,
                limit=limit,  # over-fetch: long sections are split into several chunks under one heading
                score_threshold=threshold,
                query_filter=flt,
                with_payload=True,
            ).points
        return [(p.payload or {}, p.score) for p in points]

    def _hybrid_candidates(
        self, vector: list[float], terms: dict[str, float], flt: qm.Filter | None, limit: int
    ) -> list[tuple[dict[str, Any], float]]:
        """Candidates from both vectors, each scored as cosine + weight x lexical coverage (ADR-A25).

        The dense top-k is fetched without the threshold, because the lexical evidence may lift a chunk over
        it. Sparse hits the dense search did not return get their cosine from a second dense query limited to
        their ids, so every candidate is scored on the same scale and the threshold applies after scoring.
        """
        indices, values = lexical.sparse_query(terms)
        with self._lock:
            dense = self._client.query_points(
                self.collection, query=vector, using=DENSE, limit=limit, query_filter=flt, with_payload=True
            ).points
            sparse = self._client.query_points(
                self.collection,
                query=qm.SparseVector(indices=indices, values=values),
                using=SPARSE,
                limit=limit,
                query_filter=flt,
                with_payload=False,
            ).points
            seen = {p.id for p in dense}
            missing = [p.id for p in sparse if p.id not in seen]
            extra = (
                self._client.query_points(
                    self.collection,
                    query=vector,
                    using=DENSE,
                    limit=len(missing),
                    query_filter=_with_ids(flt, missing),
                    with_payload=True,
                ).points
                if missing
                else []
            )
        scored = [
            (
                p.payload or {},
                lexical.boosted(
                    p.score, lexical.coverage(terms, _payload_text(p.payload or {})), self._lexical_weight
                ),
            )
            for p in [*dense, *extra]
        ]
        return sorted(scored, key=lambda pair: -pair[1])

    def _citation(self, payload: dict[str, Any], score: float) -> Citation:
        return Citation(
            source=str(payload.get("source", "")),
            heading=str(payload.get("heading", "")),
            snippet=str(payload.get("text", ""))[: self._snippet_chars],
            score=round(float(score), 4),
            authority="context" if payload.get("authority") == "context" else "rule",
        )

    def _whole_short_rules(self, hits: list[Citation]) -> list[Citation]:
        """A rule document no longer than SECTION_CHARS is cited whole, once; else a section that fits.

        A chunk cut at SNIPPET_CHARS often drops a rule's rationale or "how to apply". Bounded: at most
        SECTION_CHARS of text per citation. Background (context layer) keeps one chunk per citation.
        """
        if self._section_chars <= 0:
            return hits
        whole: set[str] = set()
        result: list[Citation] = []
        for c in hits:  # best score first: a document cited whole keeps its best-matching citation
            if c.authority != "rule":
                result.append(c)
                continue
            if c.source in whole:
                continue
            sections = self.get_sections(c.source)
            document = render_document(sections)
            if len(document) <= self._section_chars:
                whole.add(c.source)
                result.append(c.model_copy(update={"snippet": document}))
                continue
            section = "\n\n".join(text for heading, text in sections if heading == c.heading)
            if len(c.snippet) < len(section) <= self._section_chars:
                c = c.model_copy(update={"snippet": section})
            result.append(c)
        return result

    def _scroll(
        self, source: str | None = None, scopes: Sequence[str] = (), layer: Authority | None = None
    ) -> list[dict[str, Any]]:
        return self._scroll_filtered(self._filter(source, scopes, layer=layer))

    def _scroll_filtered(self, flt: qm.Filter | None, keys: list[str] | None = None) -> list[dict[str, Any]]:
        """All payloads matching `flt`; `keys` limits the payload fields fetched (None = all of them)."""
        payloads: list[dict[str, Any]] = []
        offset: Any = None
        with self._lock:
            while True:
                points, offset = self._client.scroll(
                    self.collection,
                    scroll_filter=flt,
                    limit=256,
                    offset=offset,
                    with_payload=keys if keys is not None else True,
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

    def scope_exists(self, scope: str, layer: Authority | None = None) -> bool:
        """True when at least one document lives in `scope` or below it (of `layer`, when given)."""
        condition = qm.FieldCondition(key="scope_tree", match=qm.MatchValue(value=scope))
        background = qm.FieldCondition(key="authority", match=qm.MatchValue(value="context"))
        must: list[qm.Condition] = [condition, *([background] if layer == "context" else [])]
        must_not: list[qm.Condition] = [background] if layer == "rule" else []
        count_filter = qm.Filter(must=must, must_not=must_not or None)
        with self._lock:
            return self._client.count(self.collection, count_filter=count_filter).count > 0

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
                    injection_markers=[str(m) for m in payloads[0].get(INJECTION_MARKERS) or []],
                )
            )
        return stats

    def get_sections(self, source: str) -> list[tuple[str, str]]:
        """(heading_path, text) pairs of a document in original order."""
        payloads = sorted(self._scroll(source), key=lambda p: int(p.get("index", 0)))
        return [(str(p.get("heading", "")), str(p.get("text", ""))) for p in payloads]

    def get_document(self, source: str) -> str | None:
        sections = self.get_sections(source)
        return render_document(sections) if sections else None

    def count(self) -> int:
        with self._lock:
            return self._client.count(self.collection).count


def _payload_text(payload: dict[str, Any]) -> str:
    """What the lexical side matches: the same file name, heading path and text the dense vector embeds."""
    return f"{payload.get('source', '')}\n{payload.get('heading', '')}\n{payload.get('text', '')}"


def _by_flag(flt: qm.Filter | None, flagged: bool = False) -> qm.Filter:
    """`flt` without documents flagged at ingest, so no search hands their text to a model (ADR-A38);
    with `flagged`, only those documents. Chunks stored before the flag existed have no field: clean.
    """
    clean = qm.IsEmptyCondition(is_empty=qm.PayloadField(key=INJECTION_MARKERS))
    must = _conditions(flt.must if flt else None)
    must_not = _conditions(flt.must_not if flt else None)
    (must_not if flagged else must).append(clean)
    return qm.Filter(must=must or None, should=flt.should if flt else None, must_not=must_not or None)


def _conditions(value: list[qm.Condition] | qm.Condition | None) -> list[qm.Condition]:
    if value is None:
        return []
    return list(value) if isinstance(value, list) else [value]


def _with_ids(flt: qm.Filter | None, ids: Sequence[Any]) -> qm.Filter:
    by_id = qm.HasIdCondition(has_id=list(ids))
    if flt is None:
        return qm.Filter(must=[by_id])
    return qm.Filter(must=[*(flt.must or []), by_id], should=flt.should, must_not=flt.must_not)


def _read_markdown_tree(root: Path) -> dict[str, str]:
    """{posix path relative to root: content} of every Markdown file under `root`."""
    return {
        p.relative_to(root).as_posix(): p.read_text(encoding="utf-8")
        for p in sorted(root.rglob("*"))
        if p.is_file() and p.suffix.lower() in _MD_SUFFIXES
    }
