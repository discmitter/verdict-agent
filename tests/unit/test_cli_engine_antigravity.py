"""Antigravity CLI engine (ADR-A14, amendment 2026-12-28). Fixtures follow the documented stream-json events
(https://antigravity.google/docs/cli/headless); a fake runner stands in for every process. Offline."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from app.core.cli_engines import (
    ENGINES,
    INSTRUCTION,
    AntigravityCliEngine,
    ProcessResult,
    is_limit_error,
)
from app.core.config import CliEngineSettings, Settings
from app.core.llm import VerdictDraft
from app.schemas import Decision
from tests.unit.test_cli_provider import GOOD, INSTALLED, TENACITY, FakeRunner, cli_engine

SCHEMA = VerdictDraft.model_json_schema()
CID = "c3b66b04-872b-4fbe-a3a4-058a026ef20a"
USAGE = {
    "input_tokens": 10418,
    "output_tokens": 589,
    "thinking_tokens": 551,
    "cache_read_tokens": 8113,
    "total_tokens": 11007,
}


def stream(
    response: str = GOOD, *, status: str = "SUCCESS", init: dict[str, Any] | None = None, **extra: Any
) -> str:
    """A stream-json run as documented: one `init`, `step_update`s, one `result` (same shape as `json`)."""
    events = [
        {
            "event": "init",
            "conversation_id": CID,
            "init": {"cwd": "/home/u/verdict-cli-x", "tools": [], **(init or {})},
        },
        {"event": "step_update", "step_update": {"conversation_id": CID, "step_index": 0, "state": "DONE"}},
        {
            "event": "step_update",
            "step_update": {
                "step_index": 3,
                "state": "DONE",
                "step_type": "agent_response",
                "text_delta": "x",
            },
        },
        {
            "event": "result",
            "result": {
                "conversation_id": CID,
                "status": status,
                "response": response,
                "duration_seconds": 6.88,
                "num_turns": 1,
                "usage": USAGE,
                **extra,
            },
        },
    ]
    return "\n".join(json.dumps(e) for e in events) + "\n"


def _guard(argv: list[str]) -> dict[str, Any]:
    settings: dict[str, Any] = json.loads(argv[argv.index("--settings") + 1])
    return settings


def test_antigravity_is_registered_under_its_engine_name() -> None:
    assert ENGINES["antigravity"] is AntigravityCliEngine
    assert AntigravityCliEngine().command == "agy"


def test_request_goes_over_stdin_as_one_user_event_never_argv() -> None:
    engine = AntigravityCliEngine()
    argv = engine.argv("agy", SCHEMA)
    assert argv[:5] == ["agy", "--input-format", "stream-json", "--output-format", "stream-json"]
    assert not {"-p", "--print", "--prompt"} & set(argv)  # a -p prompt is dropped in stream-json mode
    line = engine.stdin("the redacted request")
    assert line.endswith("\n") and line.count("\n") == 1  # one NDJSON line; closing stdin ends the session
    event = json.loads(line)
    assert event["event"] == "user"
    content = event["message"]["content"]
    assert content.startswith(INSTRUCTION) and content.endswith("the redacted request")


def test_every_tool_is_denied_and_the_plan_is_billed_even_with_custom_args() -> None:
    for engine in (AntigravityCliEngine(), AntigravityCliEngine(CliEngineSettings(args=["--custom"]))):
        guard = _guard(engine.argv("agy", SCHEMA))
        deny = set(guard["permissions"]["deny"])
        assert {"command(*)", "read_file(*)", "write_file(*)", "mcp(*)", "read_url(*)"} <= deny
        assert guard["modelProvider"] == ""  # not the metered Gemini API, whatever settings.json says


def test_model_and_effort_flags() -> None:
    argv = AntigravityCliEngine(CliEngineSettings(model="gemini-helium-high", effort="low")).argv(
        "agy", SCHEMA
    )
    assert argv[-4:] == ["--model", "gemini-helium-high", "--effort", "low"]


def test_env_hides_the_gemini_api_key_and_marks_the_recursion() -> None:
    env = AntigravityCliEngine().env({"PATH": "/bin", "GEMINI_API_KEY": "x", "GOOGLE_API_KEY": "y"})
    assert env == {"PATH": "/bin", "VERDICT_ENGINE_CALL": "1"}


def test_result_event_is_parsed() -> None:
    reply = AntigravityCliEngine().parse(ProcessResult(0, stream(), ""))
    assert reply.error is None and reply.text == GOOD
    assert (reply.input_tokens, reply.output_tokens) == (10418, 589)  # cache reads and thinking included
    assert reply.model is None  # the envelope names no model unless one is set


def test_model_comes_from_settings_or_the_init_event() -> None:
    out = stream(init={"model": "gemini-4-hydrogen-medium"})
    assert AntigravityCliEngine().parse(ProcessResult(0, out, "")).model == "gemini-4-hydrogen-medium"
    pinned = AntigravityCliEngine(CliEngineSettings(model="gemini-helium-high"))
    assert pinned.parse(ProcessResult(0, stream(), "")).model == "gemini-helium-high"


def test_structured_output_wins_over_the_response_text() -> None:
    out = stream("not json", structured_output=json.loads(GOOD))
    assert json.loads(AntigravityCliEngine().parse(ProcessResult(0, out, "")).text) == json.loads(GOOD)


def test_error_status_carries_the_clis_message() -> None:
    error = 'invalid model selection (--model "nope"): model nope is not recognized'
    reply = AntigravityCliEngine().parse(ProcessResult(1, stream("", status="ERROR", error=error), ""))
    assert reply.error == error


def test_a_turn_that_did_not_finish_is_a_failure_even_with_exit_zero() -> None:
    reply = AntigravityCliEngine().parse(ProcessResult(0, stream("", status="WAITING"), ""))
    assert reply.error == "status WAITING"


def test_an_exhausted_plan_is_recognised() -> None:
    error = (
        "RESOURCE_EXHAUSTED: You have exhausted your capacity on this model. Your quota will reset after 2h."
    )
    reply = AntigravityCliEngine().parse(ProcessResult(1, stream("", status="ERROR", error=error), ""))
    assert reply.error is not None and is_limit_error(reply.error)


def test_json_envelope_from_an_args_override_is_parsed() -> None:
    envelope = json.dumps({"conversation_id": CID, "status": "SUCCESS", "response": GOOD, "usage": USAGE})
    reply = AntigravityCliEngine().parse(ProcessResult(0, envelope, ""))
    assert reply.error is None and reply.text == GOOD and reply.input_tokens == 10418


def test_no_result_event_falls_back_to_the_process_failure() -> None:
    reply = AntigravityCliEngine().parse(ProcessResult(1, "", "authentication required"))
    assert reply.error == "authentication required"


async def test_antigravity_engine_answers_a_verdict(settings_factory: Callable[..., Settings]) -> None:
    runner = FakeRunner(stream())
    engine = cli_engine(settings_factory, runner, engine=AntigravityCliEngine(INSTALLED))
    v = await engine.evaluate(TENACITY)
    assert v.decision == Decision.APPROVED and v.usage.engine == "antigravity"
    assert v.usage.billing == "subscription" and v.usage.input_tokens == 10418
    call = runner.calls[0]
    request = json.loads(call["stdin"])["message"]["content"]
    assert "<untrusted_context>" in request and "ops@example.com" not in request  # redacted, on stdin
    assert not any("untrusted_context" in arg for arg in call["argv"])
