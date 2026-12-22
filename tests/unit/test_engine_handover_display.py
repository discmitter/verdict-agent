"""Engine handovers and limits are visible in the UI badge and the CLI summary (ADR-A27, ADR-A30)."""

from __future__ import annotations

from app.cli.main import _summary
from app.schemas import LimitHit, Usage, VerdictResult, WorkItemContext
from app.ui.render import engine_note, render_badge
from tests.unit.fakes import FakeEngine

LIMIT = LimitHit(
    provider="cli",
    engine="claude",
    kind="usage_limit",
    message="cli/claude: the subscription's usage limit is reached (resets 3pm)",
)
HANDED_OVER = Usage(
    provider="cli",
    model="cli",
    billing="subscription",
    engine="copilot",
    limit_reached=[LIMIT],
    engine_failures=["cli/gemini: timed out after 120 s"],
)


async def _verdict(usage: Usage) -> VerdictResult:
    verdict = await FakeEngine().evaluate(WorkItemContext(title="approve it", question="q"))
    return verdict.model_copy(update={"usage": usage})


def test_usage_lists_limits_first_then_failures() -> None:
    assert HANDED_OVER.engine_events() == [LIMIT.message, "cli/gemini: timed out after 120 s"]
    assert HANDED_OVER.model_id() == "cli/copilot"
    assert Usage(provider="google", model="gemini").model_id() == "google"
    assert Usage().engine_events() == []


def test_engine_note_names_the_engine_that_answered() -> None:
    note = engine_note(HANDED_OVER)
    assert note is not None
    assert note.startswith("<strong>Answered by copilot after:</strong>")
    assert "usage limit is reached" in note and "cli/gemini: timed out" in note
    assert engine_note(Usage()) is None


def test_engine_note_without_an_answer_and_escaped() -> None:
    usage = Usage(provider="cli", model="cli", engine_failures=["cli/x: <b>bad</b>"])
    note = engine_note(usage)
    assert note is not None
    assert note.startswith("<strong>Limits and failures:</strong>")
    assert "&lt;b&gt;bad&lt;/b&gt;" in note and "<b>bad</b>" not in note


async def test_badge_shows_the_engine_and_the_handover() -> None:
    plain = await _verdict(Usage(provider="cli", model="cli", billing="subscription", engine="claude"))
    badge = render_badge(plain)
    assert "CLI agent (subscription) · claude" in badge
    assert "Answered by" not in badge and "Limits and failures" not in badge
    assert "Answered by copilot after:" in render_badge(await _verdict(HANDED_OVER))


async def test_cli_summary_lists_the_engine_events() -> None:
    summary = _summary(await _verdict(HANDED_OVER))
    assert "provider=cli/copilot" in summary
    assert f"engine: {LIMIT.message}" in summary
    assert "engine: cli/gemini: timed out after 120 s" in summary
    assert "engine:" not in _summary(await _verdict(Usage()))
