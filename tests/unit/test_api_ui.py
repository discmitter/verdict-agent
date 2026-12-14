"""Gradio control-plane smoke tests (no server, FakeEngine)."""

from __future__ import annotations

import gradio as gr

from app.schemas import WorkItemContext
from app.ui.blocks import PRESETS, build_ui, load_preset, render_badge, render_verdict
from tests.unit.fakes import FakeEngine


def test_ui_builds_with_fake_engine() -> None:
    engine = FakeEngine()
    assert isinstance(build_ui(lambda: engine), gr.Blocks)


def test_presets_load_into_valid_work_items() -> None:
    for filename in PRESETS.values():
        mode, title, question, context, options = load_preset(filename)
        WorkItemContext(
            mode=mode, title=title, question=question, context=context, options=options.splitlines()
        )


async def test_render_verdict_and_badge_escape_html() -> None:
    engine = FakeEngine()
    verdict = await engine.evaluate(
        WorkItemContext(title="<script>x</script>", question="q", options=["<b>"])
    )
    badge = render_badge(verdict)
    assert "ESCALATED" in badge
    assert "<script>" not in badge
    outputs = render_verdict(verdict)
    assert outputs[3] == [["ADR-001-tech-stack.md", "Libraries", 0.9]]
    assert outputs[-1]["id"] == verdict.id
