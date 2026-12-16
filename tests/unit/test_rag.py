from __future__ import annotations

import pytest
from qdrant_client import QdrantClient

from app.core.scopes import normalize_scope, normalize_scopes, scope_of, scope_tree
from app.rag import HashingEmbedder, KnowledgeStore, chunk_markdown
from app.rag.store import normalize_source

DOC = """---
tags: [adr]
---
# ADR-9: Caching

Intro paragraph.

## Rules

- Always bound caches with `maxsize`.

```python
# not a heading
```

### Exceptions

None.
"""


def _store() -> KnowledgeStore:
    return KnowledgeStore(QdrantClient(location=":memory:"), HashingEmbedder())


def test_chunker_splits_by_heading_with_paths() -> None:
    chunks = chunk_markdown("ADR-9.md", DOC)
    assert [c.heading for c in chunks] == [
        "ADR-9: Caching",
        "ADR-9: Caching > Rules",
        "ADR-9: Caching > Rules > Exceptions",
    ]
    assert "# not a heading" in chunks[1].text  # headings inside code fences are body text
    assert all(c.source == "ADR-9.md" for c in chunks)


def test_chunker_splits_long_sections() -> None:
    body = "\n\n".join(f"Paragraph {i} " + "word " * 60 for i in range(10))
    chunks = chunk_markdown("long.md", f"## Big\n\n{body}", max_chars=800)
    assert len(chunks) > 3
    assert all(len(c.text) <= 800 for c in chunks)


def test_search_returns_one_citation_per_section() -> None:
    store = _store()
    body = "\n\n".join(f"Retry budget rule {i}: " + "retry backoff jitter " * 15 for i in range(8))
    store.ingest({"ADR-7.md": f"# ADR-7\n\n## Retries\n\n{body}\n\n## Timeouts\n\nretry timeouts"})
    hits = store.search("retry backoff jitter budget", k=5, min_score=0.0)
    keys = [(c.source, c.heading) for c in hits]
    assert len(keys) == len(set(keys)) == 2  # the split "Retries" section is cited once
    assert hits == sorted(hits, key=lambda c: -c.score)


def test_hashing_embedder_is_deterministic_and_normalised() -> None:
    emb = HashingEmbedder()
    a, b = emb.embed_query("retry flaky calls"), emb.embed_query("retry flaky calls")
    assert a == b and len(a) == 384
    assert abs(sum(v * v for v in a) - 1.0) < 1e-6


def test_ingest_search_and_citations() -> None:
    store = _store()
    report = store.ingest({"ADR-9.md": DOC, "notes/other.md": "# Pizza\n\nMargherita with basil."})
    assert [d.source for d in report.documents] == ["ADR-9.md", "notes/other.md"]
    hits = store.search("bound caches maxsize", k=3)
    assert hits and hits[0].source == "ADR-9.md"
    assert hits[0].heading.endswith("Rules")
    assert store.search("quantum chromodynamics lattice", k=3) == []


def test_reingest_is_idempotent_and_replaces_old_chunks() -> None:
    store = _store()
    store.ingest({"ADR-9.md": DOC})
    first = store.count()
    store.ingest({"ADR-9.md": DOC})
    assert store.count() == first
    store.ingest({"ADR-9.md": "# ADR-9\n\nShort now."})
    assert store.count() == 1
    assert store.list_documents() == ["ADR-9.md"]


def test_ingest_redacts_pii_and_rejects_bad_paths() -> None:
    store = _store()
    report = store.ingest(
        {"team.md": "# Team\n\nOwner: alice@example.com", "../etc/passwd.md": "# x\n\ny", "a.txt": "z"}
    )
    assert report.documents[0].redactions == {"email": 1}
    assert sorted(report.skipped) == ["../etc/passwd.md", "a.txt"]
    text = store.get_document("team.md") or ""
    assert "alice@example.com" not in text and "[REDACTED_EMAIL]" in text


def test_normalize_source() -> None:
    assert normalize_source("\\kb\\ADR-1.md") == "kb/ADR-1.md"
    assert normalize_source("./x/../y.md") is None
    assert normalize_source("readme.txt") is None


def test_document_stats_titles_kinds_and_counts() -> None:
    store = _store()
    store.ingest(
        {
            "ADR-9-caching.md": DOC,
            "RUNBOOK-disk.md": "# RUNBOOK: Disk full\n\nCheck df.\n\n## Fix\n\nRotate logs now.",
            "decisions/ADR-HUMAN-1234.md": "# ADR-HUMAN-1234: Keep v1\n\nHuman ruling.",
            "notes.md": "No heading here.",
        }
    )
    stats = {s.source: s for s in store.document_stats()}
    assert list(stats) == sorted(stats)  # sorted by source, like list_documents()
    adr = stats["ADR-9-caching.md"]
    assert (adr.kind, adr.title, adr.sections, adr.chunks) == ("ADR", "Caching", 3, 3)
    assert adr.words > 5
    assert (stats["RUNBOOK-disk.md"].kind, stats["RUNBOOK-disk.md"].title) == ("Runbook", "Disk full")
    assert stats["decisions/ADR-HUMAN-1234.md"].kind == "Human ruling"
    assert (stats["notes.md"].kind, stats["notes.md"].title) == ("Doc", "notes")
    assert sorted(stats) == store.list_documents()


SCOPED_KB = {
    "STANDARDS.md": "# Standards\n\nCompany-wide coding standards.",
    "payments/ADR-P1.md": "# ADR-P1: Idempotent charges\n\nEvery charge carries an idempotency key.",
    "payments/checkout/RUNBOOK-cart.md": "# RUNBOOK: Cart\n\nRestart the cart service.",
    "payments/decisions/ADR-HUMAN-1.md": "# ADR-HUMAN-1: Keep v1\n\nHuman ruling for payments.",
    "mobile/ADR-M1.md": "# ADR-M1: Offline first\n\nThe app works offline.",
}


def test_normalize_scope_and_scope_of() -> None:
    assert normalize_scope(" Payments\\Checkout/ ") == "payments/checkout"
    assert normalize_scope("payments/decisions") == "payments"
    for bad in ("", "..", "a/../b", "a//b", "decisions", "x;rm", "a/" + "b" * 70):
        with pytest.raises(ValueError):
            normalize_scope(bad)
    assert normalize_scopes(["a", "A/", "b"]) == ["a", "b"]
    assert scope_of("payments/decisions/ADR-HUMAN-1.md") == "payments"
    assert scope_of("decisions/ADR-HUMAN-2.md") == scope_of("ADR-1.md") == ""
    assert scope_tree("a/b/c") == ["a", "a/b", "a/b/c"] and scope_tree("") == []


def test_scopes_see_their_subtree_and_the_folders_above() -> None:
    store = _store()
    store.ingest(SCOPED_KB)
    assert store.list_documents() == sorted(SCOPED_KB)  # no scope: the whole knowledge base
    payments = {"STANDARDS.md", "payments/ADR-P1.md", "payments/checkout/RUNBOOK-cart.md"}
    payments.add("payments/decisions/ADR-HUMAN-1.md")
    assert set(store.list_documents(scopes=["payments"])) == payments
    checkout = set(store.list_documents(scopes=["payments/checkout"]))
    assert checkout == payments  # the parent scope, its rulings and the company-wide docs are visible
    both = set(store.list_documents(scopes=["mobile", "payments/checkout"]))
    assert both == payments | {"mobile/ADR-M1.md"}
    hits = store.search("idempotency key charge", k=10, min_score=0.0, scopes=["mobile"])
    assert {c.source for c in hits} <= {"STANDARDS.md", "mobile/ADR-M1.md"}
    assert store.scope_exists("payments") and store.scope_exists("payments/checkout")
    assert not store.scope_exists("pay") and not store.scope_exists("mobile/ios")
    scopes = {s.source: s.scope for s in store.document_stats()}
    assert scopes["payments/decisions/ADR-HUMAN-1.md"] == "payments" and scopes["STANDARDS.md"] == ""
