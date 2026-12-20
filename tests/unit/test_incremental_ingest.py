"""Incremental ingest and prune (ADR-A13). Offline: hashing embedder, in-memory Qdrant."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
from qdrant_client import QdrantClient

from app.core.config import Settings
from app.graph.service import build_engine
from app.rag import HashingEmbedder, KnowledgeStore
from app.rag.store import ORIGIN_RULING

ADR = "# ADR-1: Retries\n\n## Rule\n\nUse tenacity with exponential backoff for outbound HTTP.\n"
RUNBOOK = "# RUNBOOK: DB pool\n\n## Steps\n\nRaise the pool size, then restart the worker.\n"
PR = "# PR 7: retry helper\n\nAdds a retry helper around the payments client.\n"


class CountingEmbedder(HashingEmbedder):
    """Counts the texts it embeds, so a test can assert that nothing was embedded."""

    def __init__(self) -> None:
        super().__init__()
        self.embedded = 0

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.embedded += len(texts)
        return super().embed_documents(texts)


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _store(
    client: QdrantClient | None = None, context_scopes: Sequence[str] = ()
) -> tuple[KnowledgeStore, CountingEmbedder]:
    embedder = CountingEmbedder()
    store = KnowledgeStore(
        client or QdrantClient(location=":memory:"), embedder, context_scopes=context_scopes
    )
    return store, embedder


@pytest.fixture
def kb(tmp_path: Path) -> Path:
    root = tmp_path / "kb"
    _write(root, {"ADR-1.md": ADR, "ops/RUNBOOK-db.md": RUNBOOK, "proj/prs/pr-7.md": PR})
    return root


def test_second_ingest_without_changes_embeds_nothing(kb: Path) -> None:
    store, embedder = _store()
    first = store.ingest_directory(kb)
    assert (first.added, first.updated, first.unchanged) == (3, 0, 0)
    count, embedded = store.count(), embedder.embedded

    second = store.ingest_directory(kb, prune=True)
    assert embedder.embedded == embedded  # no embedding work at all
    assert (second.added, second.updated, second.unchanged, second.pruned) == (0, 0, 3, [])
    assert store.count() == count
    assert second.total_chunks == first.total_chunks and second.duration_ms >= 0


def test_modified_file_is_reindexed_and_its_old_chunks_are_gone(kb: Path) -> None:
    store, embedder = _store()
    store.ingest_directory(kb)
    before = embedder.embedded
    _write(kb, {"ADR-1.md": "# ADR-1: Retries\n\nUse stamina for retries.\n"})  # three sections -> one

    report = store.ingest_directory(kb)
    assert (report.added, report.updated, report.unchanged) == (0, 1, 2)
    assert embedder.embedded == before + 1  # only the changed document's single chunk
    assert store.get_sections("ADR-1.md") == [("ADR-1: Retries", "Use stamina for retries.")]
    assert "tenacity" not in (store.get_document("ADR-1.md") or "")


def test_deleted_file_is_kept_without_prune_and_removed_with_it(kb: Path) -> None:
    store, _ = _store()
    store.ingest_directory(kb)
    (kb / "ops" / "RUNBOOK-db.md").unlink()

    kept = store.ingest_directory(kb)
    assert kept.pruned == [] and "ops/RUNBOOK-db.md" in store.list_documents()

    pruned = store.ingest_directory(kb, prune=True)
    assert pruned.pruned == ["ops/RUNBOOK-db.md"]
    assert store.list_documents() == ["ADR-1.md", "proj/prs/pr-7.md"]
    assert not store.scope_exists("ops")


def test_changing_the_context_scopes_reindexes_the_affected_documents(kb: Path) -> None:
    client = QdrantClient(location=":memory:")
    store, _ = _store(client)
    store.ingest_directory(kb)
    assert store.list_documents(layer="context") == []

    relayered, embedder = _store(client, context_scopes=["proj/prs"])  # restart with KNOWLEDGE_CONTEXT_SCOPES
    report = relayered.ingest_directory(kb)
    assert {d.source: d.status for d in report.documents} == {
        "ADR-1.md": "unchanged",
        "ops/RUNBOOK-db.md": "unchanged",
        "proj/prs/pr-7.md": "updated",
    }
    assert embedder.embedded == 1
    assert relayered.list_documents(layer="context") == ["proj/prs/pr-7.md"]


def test_prune_never_touches_documents_from_outside_the_directory(kb: Path, tmp_path: Path) -> None:
    store, _ = _store()
    store.ingest_directory(kb)
    store.ingest({"payments/ADR-P1.md": "# P1\n\nUploaded through the API.\n"})  # origin: upload
    store.ingest({"decisions/ADR-HUMAN-1.md": "# Ruling\n\nKeep v1 frozen.\n"}, origin=ORIGIN_RULING)
    other = tmp_path / "other"
    _write(other, {"vendor/NOTES.md": "# Vendor\n\nAnother folder.\n"})
    store.ingest_directory(other, origin="other")
    store.ingest({"ADR-1.md": ADR})  # identical re-upload: unchanged, but the upload now owns it

    for name in ("ADR-1.md", "ops/RUNBOOK-db.md", "proj/prs/pr-7.md"):
        (kb / name).unlink()
    _write(kb, {"NEW.md": "# New\n\nThe only file left.\n"})
    report = store.ingest_directory(kb, prune=True)

    assert report.pruned == ["ops/RUNBOOK-db.md", "proj/prs/pr-7.md"]
    assert store.list_documents() == [
        "ADR-1.md",
        "NEW.md",
        "decisions/ADR-HUMAN-1.md",
        "payments/ADR-P1.md",
        "vendor/NOTES.md",
    ]


def test_empty_directory_never_prunes(kb: Path, tmp_path: Path) -> None:
    store, _ = _store()
    store.ingest_directory(kb)
    empty = tmp_path / "empty"
    empty.mkdir()
    assert store.ingest_directory(empty, prune=True).pruned == []
    assert len(store.list_documents()) == 3
    with pytest.raises(FileNotFoundError):
        store.ingest_directory(tmp_path / "missing", prune=True)


def test_legacy_chunks_without_a_hash_are_reindexed_once(kb: Path) -> None:
    client = QdrantClient(location=":memory:")
    store, _ = _store(client)
    store.ingest_directory(kb)
    client.delete_payload(
        store.collection, keys=["content_hash", "origin"], points=store._source_filter("ADR-1.md")
    )

    first = store.ingest_directory(kb)
    assert {d.source for d in first.documents if d.status == "updated"} == {"ADR-1.md"}
    assert store.ingest_directory(kb).unchanged == 3


def test_unchanged_upload_is_not_embedded_again() -> None:
    store, embedder = _store()
    assert store.ingest({"ADR-1.md": ADR}).added == 1
    embedded = embedder.embedded
    report = store.ingest({"ADR-1.md": ADR, "bad/../x.md": ADR})
    assert (report.unchanged, report.skipped) == (1, ["bad/../x.md"])
    assert embedder.embedded == embedded


def test_engine_reindex_prunes_knowledge_dir_but_keeps_rulings(
    kb: Path, settings_factory: Callable[..., Settings]
) -> None:
    engine = build_engine(settings_factory(knowledge_dir=str(kb)))  # the startup seed is incremental too
    engine.store.ingest({"decisions/ADR-HUMAN-2.md": "# Ruling\n\nUse v2.\n"}, origin=ORIGIN_RULING)
    (kb / "ADR-1.md").unlink()

    report = engine.reindex(prune=True)
    assert report.pruned == ["ADR-1.md"] and report.unchanged == 2
    assert "decisions/ADR-HUMAN-2.md" in engine.list_documents()


def test_startup_survives_a_missing_knowledge_dir(
    tmp_path: Path, settings_factory: Callable[..., Settings]
) -> None:
    engine = build_engine(settings_factory(knowledge_dir=str(tmp_path / "missing")))
    assert engine.list_documents() == []
    with pytest.raises(FileNotFoundError):
        engine.reindex()
