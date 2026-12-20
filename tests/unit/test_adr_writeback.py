"""Resolve write-back options: ADR_WRITEBACK and ADR_TEMPLATE_PATH. Offline (heuristic, hashing embedder)."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from pathlib import Path

import pytest

from app.core.config import Settings
from app.graph.markdown import human_adr_fields, load_adr_template
from app.graph.service import GraphVerdictEngine, build_engine
from app.schemas import Decision, EscalationResolution, Mode, RiskLevel, VerdictResult, WorkItemContext

REPO_ROOT = Path(__file__).resolve().parents[2]
BREAKING = WorkItemContext(
    title="Rename customer_id to client_id in /api/v1/orders",
    question="Should we rename field customer_id to client_id in the /api/v1/orders response?",
    options=["Rename the field in v1 now", "Add client_id and introduce /api/v2 with a deprecation"],
)
RULING = EscalationResolution(
    chosen_option="Introduce /api/v2; keep v1 frozen",
    note="Keep v1 frozen per ADR-003. Questions: lead@example.com",
    resolved_by="api-guild",
)


def _escalated(
    settings_factory: Callable[..., Settings], tmp_path: Path, **overrides: object
) -> tuple[GraphVerdictEngine, str]:
    engine = build_engine(
        settings_factory(data_dir=str(tmp_path / "data"), qdrant_path=":memory:", **overrides)
    )
    verdict = asyncio.run(engine.evaluate(BREAKING))  # sync tests: the asserts below touch the disk
    assert verdict.decision == Decision.ESCALATED
    return engine, verdict.id


def test_default_writes_indexes_and_reports_the_path(
    settings_factory: Callable[..., Settings], tmp_path: Path
) -> None:
    engine, verdict_id = _escalated(settings_factory, tmp_path)
    resolved = engine.resolve_escalation(verdict_id, RULING)
    source = f"decisions/ADR-HUMAN-{verdict_id[:8]}.md"
    target = tmp_path / "data" / source
    assert resolved.adr_source == source and source in engine.list_documents()
    assert resolved.adr_path == target.as_posix() and target.is_file()
    assert target.read_text(encoding="utf-8").startswith(f"# ADR-HUMAN-{verdict_id[:8]}: ")
    assert next(d for d in engine.document_stats() if d.source == source).authority == "rule"
    assert engine.get_verdict(verdict_id) == resolved


def test_writeback_off_records_the_ruling_only(
    settings_factory: Callable[..., Settings], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, verdict_id = _escalated(settings_factory, tmp_path, adr_writeback=False)
    documents = engine.list_documents()

    def no_ingest(*_: object, **__: object) -> None:
        raise AssertionError("ADR_WRITEBACK=false must not index anything")

    monkeypatch.setattr(engine.store, "ingest", no_ingest)
    resolved = engine.resolve_escalation(verdict_id, RULING)
    assert resolved.resolution is not None and resolved.resolution.chosen_option == RULING.chosen_option
    assert resolved.adr_source is None and resolved.adr_path is None
    assert resolved.adr_markdown and RULING.chosen_option in resolved.adr_markdown  # rendered, not stored
    assert not (tmp_path / "data" / "decisions").exists()
    assert engine.list_documents() == documents
    assert engine.get_verdict(verdict_id) == resolved


def test_custom_template_shapes_the_written_and_indexed_adr(
    settings_factory: Callable[..., Settings], tmp_path: Path
) -> None:
    template = tmp_path / "adr.md"
    template.write_text(
        "# $adr_id - $title\n\nDecided by $resolver on $date (verdict $verdict_id, scopes: '$scopes').\n\n"
        "## Decision\n\n$decision\n\n## Why\n\n$note\n\n"
        "Cost: $$0. Kept as is: $not_a_field ${also_unknown}.\n\n"
        "Owner: owner@example.com\n",
        encoding="utf-8",
    )
    engine, verdict_id = _escalated(settings_factory, tmp_path, adr_template_path=str(template))
    resolved = engine.resolve_escalation(verdict_id, RULING)
    assert resolved.adr_path is not None
    written = Path(resolved.adr_path).read_text(encoding="utf-8")
    assert written == resolved.adr_markdown
    assert written.startswith(f"# ADR-HUMAN-{verdict_id[:8]} - {BREAKING.title}\n")
    assert f"Decided by api-guild on {RULING.resolved_at.date().isoformat()} (verdict {verdict_id}" in written
    assert "## Decision\n\nIntroduce /api/v2; keep v1 frozen\n" in written
    assert "Cost: $0. Kept as is: $not_a_field ${also_unknown}." in written  # safe_substitute
    assert "lead@example.com" not in written  # the ruling is redacted before it is rendered
    hits = engine.search("Decided by api-guild Owner", k=10)
    indexed = [h for h in hits if h.source == resolved.adr_source]
    assert indexed and all("owner@example.com" not in h.snippet for h in indexed)  # ingest redacts again
    assert next(d for d in engine.document_stats() if d.source == resolved.adr_source).authority == "rule"


def test_example_template_fills_every_placeholder() -> None:
    template = load_adr_template(REPO_ROOT / "examples" / "adr_template.md")
    placeholders = {
        m.group("named") or m.group("braced") for m in template.pattern.finditer(template.template)
    }
    verdict = VerdictResult(
        mode=Mode.PR_DECISION,
        title="t",
        decision=Decision.ESCALATED,
        confidence=0.4,
        risk_level=RiskLevel.HIGH,
        reasoning="r",
    )
    assert placeholders - {None} <= set(human_adr_fields(verdict, RULING, "ADR-HUMAN-x"))


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (None, "cannot be read"),
        ("  \n", "is empty"),
        ("---\nauthority: context\n---\n# $title\n", "declares authority 'context'"),
        (b"\xff\xfe#", "not valid UTF-8"),
    ],
)
def test_bad_template_fails_fast(
    settings_factory: Callable[..., Settings], tmp_path: Path, content: str | bytes | None, message: str
) -> None:
    path = tmp_path / "adr.md"
    if isinstance(content, bytes):
        path.write_bytes(content)
    elif content is not None:
        path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match=re.escape(message)):
        load_adr_template(path)
    with pytest.raises(ValueError, match=re.escape(message)):
        build_engine(settings_factory(adr_template_path=str(path)))


@pytest.mark.parametrize("writeback", [True, False])
def test_escalation_comment_and_ui_say_where_the_ruling_goes(
    settings_factory: Callable[..., Settings], tmp_path: Path, writeback: bool
) -> None:
    from app.ui.blocks import resolve_copy

    engine, verdict_id = _escalated(settings_factory, tmp_path, adr_writeback=writeback)
    comment = engine.get_verdict(verdict_id).pr_comment_markdown  # type: ignore[union-attr]
    title, explanation, note_label = resolve_copy(writeback)
    claims_adr = [
        "stored as an ADR" in comment,
        "writes an ADR" in title,
        "as an ADR" in explanation,
        "ADR" in note_label,
    ]
    assert claims_adr == [writeback] * 4
    if not writeback:
        assert "recorded on the verdict" in comment and "write-back is off" in explanation
