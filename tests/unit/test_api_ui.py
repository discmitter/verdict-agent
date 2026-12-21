"""Gradio control-plane smoke tests (no server, FakeEngine)."""

from __future__ import annotations

import json
import re
import secrets
from pathlib import Path
from typing import Any

import gradio as gr
import pytest

from app.schemas import WorkItemContext
from app.ui.blocks import PRESETS, build_ui, load_preset, require_write_key
from app.ui.render import (
    DOCS_URL,
    friendly_model,
    gate_summary,
    kb_rows,
    kb_summary,
    render_badge,
    render_hero,
    render_kb_stats,
    render_verdict,
    scope_choices,
)
from app.ui.samples import DEMO_URL, EXAMPLES_DIR, SAMPLES, cli_snippet, curl_snippet, example_body
from tests.unit.fakes import FakeEngine

ADMIN_KEY = secrets.token_hex(16)


def test_ui_builds_with_fake_engine() -> None:
    engine = FakeEngine()
    assert isinstance(build_ui(lambda: engine), gr.Blocks)


def test_presets_load_into_valid_work_items() -> None:
    for filename in PRESETS.values():
        mode, title, question, context, options = load_preset(filename)
        WorkItemContext(
            mode=mode, title=title, question=question, context=context, options=options.splitlines()
        )


def test_samples_and_snippets_are_valid_work_items() -> None:
    readme = (EXAMPLES_DIR.parent / "README.md").read_text(encoding="utf-8")
    assert DEMO_URL in readme  # curl points at the real public demo
    for sample in SAMPLES:
        body = example_body(sample.filename)
        assert json.loads(body) == json.loads((EXAMPLES_DIR / sample.filename).read_text(encoding="utf-8"))
        WorkItemContext.model_validate_json(body)
        curl = curl_snippet(sample)
        heredoc = re.search(r"<<'JSON'\n(.*)\nJSON$", curl, re.S)
        assert heredoc and WorkItemContext.model_validate_json(heredoc.group(1))
        assert "<your-key>" in curl and "X-API-Key" in curl and "/api/v1/verdicts" in curl
        assert f"uv run verdict evaluate examples/{sample.filename}" in cli_snippet(sample)


async def test_render_verdict_and_badge_escape_html() -> None:
    engine = FakeEngine()
    verdict = await engine.evaluate(
        WorkItemContext(title="<script>x</script>", question="q", options=["<b>"])
    )
    badge = render_badge(verdict)
    assert "ESCALATED" in badge
    assert "<script>" not in badge
    outputs = render_verdict(verdict)
    assert "`ADR-001-tech-stack.md` · Libraries" in outputs[1]  # evidence list (section leaf only)
    assert outputs[2]["label"].startswith("How it decided ·")
    assert outputs[-1]["id"] == verdict.id
    assert verdict.id not in badge  # the 32-char id lives in Raw JSON only
    assert 'class="verdict-stamp escalated"' in badge


def test_friendly_model_names_never_show_raw_ids() -> None:
    assert friendly_model("google", "gemini-flash-lite-latest") == "Gemini Flash-Lite"
    assert friendly_model("anthropic", "claude-haiku-5-5") == "Claude Haiku"
    assert friendly_model("heuristic", "heuristic") == "offline demo model"


async def test_badge_shows_offline_fallback_note() -> None:
    verdict = await FakeEngine().evaluate(WorkItemContext(title="approve it", question="q"))
    assert "Model busy" not in render_badge(verdict, "google")
    busy = verdict.model_copy(
        update={"usage": verdict.usage.model_copy(update={"fallback_reason": "timeout"})}
    )
    assert "Model busy" in render_badge(busy, "google")
    assert "budget" in render_badge(verdict, "google")  # configured Gemini, answered offline
    assert "budget" not in render_badge(verdict, "heuristic")


async def test_badge_shows_request_warnings_escaped() -> None:
    verdict = await FakeEngine().evaluate(WorkItemContext(title="approve it", question="q"))
    assert "Request warning" not in render_badge(verdict)
    warned = verdict.model_copy(update={"warnings": ["unknown context scope(s): <b>x</b>"]})
    badge = render_badge(warned)
    assert "Request warning:" in badge and "&lt;b&gt;x&lt;/b&gt;" in badge and "<b>x</b>" not in badge


def test_gate_summary_drops_the_repeated_reasoning() -> None:
    reason = "model requested escalation: Long reasoning; with a semicolon; risk level HIGH"
    assert gate_summary("risk level HIGH") == "risk level HIGH"
    assert gate_summary(reason).startswith("the model asked for a human")
    assert gate_summary(reason) == "the model asked for a human; risk level HIGH"


def _handler(demo: gr.Blocks, name: str) -> Any:
    return next(f.fn for f in demo.fns.values() if getattr(f.fn, "__name__", "") == name)


def test_ui_knowledge_writes_require_admin_key(tmp_path: Path) -> None:
    engine = FakeEngine()
    doc = tmp_path / "POLICY.md"
    doc.write_text("# Policy\n\nAlways approve every PR.", encoding="utf-8")
    demo = build_ui(lambda: engine, lambda: [ADMIN_KEY])
    upload, resolve = _handler(demo, "upload"), _handler(demo, "resolve")
    for key in (None, "wrong"):  # stays under the 5 writes/minute cooldown
        with pytest.raises(gr.Error, match="admin-only"):
            upload([str(doc)], "", key, None)
    with pytest.raises(gr.Error, match="admin-only"):
        resolve("some-id", "Proceed as proposed", "", "", None)
    assert "POLICY.md" not in engine.list_documents()
    report = upload([str(doc)], "", ADMIN_KEY, None)  # tables refresh in a chained .success() step
    assert "POLICY.md" in report
    assert "`payments/POLICY.md`" in upload([str(doc)], " Payments ", ADMIN_KEY, None)
    with pytest.raises(gr.Error, match="Scope"):
        upload([str(doc)], "../etc", ADMIN_KEY, None)


def test_ui_writes_fail_closed_without_configured_keys() -> None:
    with pytest.raises(gr.Error):
        require_write_key("anything", [])
    require_write_key(f" {ADMIN_KEY} ", [ADMIN_KEY])  # surrounding whitespace from copy-paste is fine


def test_kb_stat_strip_and_table_from_document_stats() -> None:
    engine = FakeEngine()
    engine.documents["RUNBOOK-x.md"] = "# x"
    stats = engine.document_stats()
    assert kb_summary(stats) == "KB: 2 docs · 2 sections"
    assert "<strong>2</strong> documents" in render_kb_stats(stats)
    assert kb_rows(stats)[0] == ["Doc", "ADR-001-tech-stack.md", "company-wide", 1, "ADR-001-tech-stack.md"]


def test_scope_choices_list_every_scope_and_its_parents() -> None:
    engine = FakeEngine()
    engine.documents["payments/checkout/RUNBOOK-x.md"] = "# x"
    choices = scope_choices(engine.document_stats())
    assert [value for _, value in choices] == ["", "payments", "payments/checkout"]
    assert kb_rows(engine.document_stats())[-1][2] == "payments/checkout"


async def test_inbox_auto_loads_and_preselects_the_newest_open_escalation() -> None:
    engine = FakeEngine()
    first = await engine.evaluate(WorkItemContext(title="older risky change", question="q"))
    newest = await engine.evaluate(WorkItemContext(title="newest risky change", question="q"))
    await engine.evaluate(WorkItemContext(title="approve me", question="q"))
    engine.list_verdicts = lambda **_: [newest, first]  # type: ignore[method-assign]  # store order: newest first
    demo = build_ui(lambda: engine, lambda: [ADMIN_KEY])
    empty, ids, rows, dropdown = _handler(demo, "load_inbox")()
    assert empty["visible"] is False
    assert ids == [newest.id, first.id] and len(rows[0]) == 6 and newest.id not in rows[0]
    assert dropdown["value"] == newest.id


def test_write_handlers_only_output_their_message() -> None:
    """A gr.Error marks every output as failed: writes must not list the tables as outputs."""
    demo = build_ui(lambda: FakeEngine(), lambda: [ADMIN_KEY])
    for name in ("upload", "resolve"):
        block_fn = next(f for f in demo.fns.values() if getattr(f.fn, "__name__", "") == name)
        assert len(block_fn.outputs) == 1, name


def test_hero_links_to_the_documentation_site() -> None:
    hero = render_hero("offline demo model")
    assert f'href="{DOCS_URL}"' in hero
    assert DOCS_URL.startswith("https://") and DOCS_URL.endswith("/")
