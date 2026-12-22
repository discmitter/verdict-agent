"""CLI exit-code contract (0=APPROVED 1=REJECTED 2=ESCALATED 3=error), offline with FakeEngine."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from app.cli import main as cli
from tests.unit.fakes import FakeEngine

runner = CliRunner()
EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> FakeEngine:
    fake = FakeEngine()
    monkeypatch.setattr(cli, "get_engine", lambda seed=None: fake)
    return fake


def _work_item(tmp_path: Path, title: str) -> Path:
    path = tmp_path / "item.json"
    path.write_text(json.dumps({"title": title, "question": "q?", "options": ["a", "b"]}), encoding="utf-8")
    return path


@pytest.mark.parametrize(("title", "code"), [("approve it", 0), ("reject it", 1), ("risky", 2)])
def test_evaluate_exit_codes(engine: FakeEngine, tmp_path: Path, title: str, code: int) -> None:
    result = runner.invoke(cli.app, ["evaluate", str(_work_item(tmp_path, title))])
    assert result.exit_code == code, result.output
    assert engine.evaluate_calls == 1


def test_evaluate_json_output(engine: FakeEngine, tmp_path: Path) -> None:
    result = runner.invoke(cli.app, ["evaluate", str(_work_item(tmp_path, "approve it")), "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["decision"] == "APPROVED"


def test_evaluate_invalid_input_is_error(engine: FakeEngine, tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert runner.invoke(cli.app, ["evaluate", str(bad)]).exit_code == 3
    assert runner.invoke(cli.app, ["evaluate", str(tmp_path / "missing.json")]).exit_code == 3
    assert engine.evaluate_calls == 0


def test_evaluate_unreachable_server_is_error(engine: FakeEngine, tmp_path: Path) -> None:
    item = _work_item(tmp_path, "approve it")
    result = runner.invoke(cli.app, ["evaluate", str(item), "--url", "http://127.0.0.1:9"])
    assert result.exit_code == 3


def test_evaluate_server_starting_is_error_with_retry_hint(
    engine: FakeEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def starting(*args: object, **kwargs: object) -> httpx.Response:
        return httpx.Response(503, json={"detail": "Engine is starting"}, headers={"Retry-After": "10"})

    monkeypatch.setattr(cli.httpx, "post", starting)
    monkeypatch.setattr(cli.httpx, "get", starting)  # GET /config fails too: the checks are skipped
    item = _work_item(tmp_path, "approve it")
    result = runner.invoke(cli.app, ["evaluate", str(item), "--url", "http://127.0.0.1:7860"])
    assert result.exit_code == 3
    assert "HTTP 503: Engine is starting (retry after 10 s)" in result.stderr
    assert engine.evaluate_calls == 0


def test_usage_error_maps_to_error_code_not_escalated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.argv", ["verdict", "evaluate"])  # missing FILE argument
    with pytest.raises(SystemExit) as exc:
        cli.app()
    assert exc.value.code == 3


def test_examples_are_valid_and_ingest_runs(engine: FakeEngine) -> None:
    for name in ("pr_decision.json", "pr_breaking_change.json", "incident.json", "injection.json"):
        assert runner.invoke(cli.app, ["evaluate", str(EXAMPLES / name)]).exit_code in (0, 1, 2)
    result = runner.invoke(cli.app, ["ingest", str(Path(__file__).resolve().parents[2] / "knowledge")])
    assert result.exit_code in (0, 3)  # 3 only if the seed KB is absent in this checkout


def test_local_engine_logs_never_reach_stdout(tmp_path: Path) -> None:
    """Real CLI in a subprocess: `verdict evaluate --json | jq` must get pure JSON on stdout."""
    env = {
        **os.environ,
        "LLM_PROVIDER": "heuristic",
        "EMBEDDING_BACKEND": "hashing",
        "QDRANT_PATH": ":memory:",
        "DATA_DIR": ":memory:",
        "LOG_LEVEL": "INFO",
    }
    proc = subprocess.run(  # noqa: S603 - fixed argv, test-only
        [sys.executable, "-m", "app.cli.main", "evaluate", str(EXAMPLES / "pr_decision.json"), "--json"],
        capture_output=True,
        text=True,
        env=env,
        cwd=Path(__file__).resolve().parents[2],
        timeout=120,
        check=False,
    )
    assert proc.returncode in (0, 1, 2), proc.stderr[-2000:]
    assert json.loads(proc.stdout)["decision"] in {"APPROVED", "REJECTED", "ESCALATED"}
    assert "verdict_completed" in proc.stderr  # logs still emitted, on stderr


def test_evaluate_scope_overrides_the_file(engine: FakeEngine, tmp_path: Path) -> None:
    item = _work_item(tmp_path, "approve it")
    result = runner.invoke(cli.app, ["evaluate", str(item), "--scope", "Payments", "--scope", "mobile"])
    assert result.exit_code == 0 and engine.last_ctx is not None
    assert engine.last_ctx.scopes == ["payments", "mobile"]
    assert runner.invoke(cli.app, ["evaluate", str(item), "--scope", "../x"]).exit_code == 3


def test_ingest_into_a_scope_keeps_sub_folders(engine: FakeEngine, tmp_path: Path) -> None:
    (tmp_path / "checkout").mkdir()
    (tmp_path / "ADR-P1.md").write_text("# P1", encoding="utf-8")
    (tmp_path / "checkout" / "RUNBOOK-cart.md").write_text("# Cart", encoding="utf-8")
    assert runner.invoke(cli.app, ["ingest", str(tmp_path), "--scope", "payments"]).exit_code == 0
    assert {"payments/ADR-P1.md", "payments/checkout/RUNBOOK-cart.md"} <= set(engine.documents)
    groups = cli._by_folder({"ADR-P1.md": "a", "checkout/RUNBOOK-cart.md": "b", "checkout/x.md": "c"})
    assert groups == {"": [("ADR-P1.md", "a")], "checkout": [("RUNBOOK-cart.md", "b"), ("x.md", "c")]}


def test_reindex_prints_the_counts_and_passes_prune(engine: FakeEngine) -> None:
    result = runner.invoke(cli.app, ["reindex", "--prune"])
    assert result.exit_code == 0, result.output
    assert "added 1, updated 0, unchanged 1, pruned 1" in result.stdout and "old.md" in result.stdout
    assert engine.reindex_calls == [True]
    as_json = runner.invoke(cli.app, ["reindex", "--json"])
    assert json.loads(as_json.stdout)["unchanged"] == 1 and engine.reindex_calls == [True, False]


def test_reindex_errors_exit_3(engine: FakeEngine) -> None:
    engine.knowledge_dir_missing = True
    assert runner.invoke(cli.app, ["reindex"]).exit_code == 3
    assert runner.invoke(cli.app, ["reindex", "--url", "http://127.0.0.1:9"]).exit_code == 3


@pytest.fixture
def posted(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Captures httpx.post kwargs and fails the request, so no server is needed."""
    calls: list[dict[str, Any]] = []

    def fake_post(url: str, **kwargs: Any) -> httpx.Response:
        calls.append(kwargs)
        raise httpx.ConnectError("offline")

    def fake_get(url: str, **kwargs: Any) -> httpx.Response:  # GET /config: best effort, skipped offline
        raise httpx.ConnectError("offline")

    monkeypatch.delenv("VERDICT_CLIENT_TIMEOUT_S", raising=False)
    monkeypatch.setattr(cli.httpx, "post", fake_post)
    monkeypatch.setattr(cli.httpx, "get", fake_get)
    return calls


@pytest.mark.parametrize(
    ("args", "env", "read_s"),
    [
        ([], {}, 400.0),  # default: above a 360 s server deadline
        (["--timeout", "600"], {}, 600.0),
        ([], {"VERDICT_CLIENT_TIMEOUT_S": "500"}, 500.0),
        (["--timeout", "90"], {"VERDICT_CLIENT_TIMEOUT_S": "500"}, 90.0),  # the option wins
    ],
)
def test_remote_timeout_from_option_or_env(
    posted: list[dict[str, Any]], tmp_path: Path, args: list[str], env: dict[str, str], read_s: float
) -> None:
    item = _work_item(tmp_path, "approve it")
    (tmp_path / "ADR-1.md").write_text("# One", encoding="utf-8")
    base = ["--url", "http://verdict.example", *args]
    assert runner.invoke(cli.app, ["evaluate", str(item), *base], env=env).exit_code == 3
    assert runner.invoke(cli.app, ["ingest", str(tmp_path), *base], env=env).exit_code == 3
    assert len(posted) == 2
    for call in posted:
        timeout = call["timeout"]
        assert isinstance(timeout, httpx.Timeout)
        assert (timeout.read, timeout.write, timeout.connect) == (read_s, read_s, 10.0)


@pytest.mark.parametrize(
    ("args", "env"), [(["--timeout", "0"], {}), ([], {"VERDICT_CLIENT_TIMEOUT_S": "soon"})]
)
def test_invalid_timeout_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch,
    posted: list[dict[str, Any]],
    tmp_path: Path,
    args: list[str],
    env: dict[str, str],
) -> None:
    item = _work_item(tmp_path, "approve it")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    argv = ["verdict", "evaluate", str(item), "--url", "http://verdict.example", *args]
    monkeypatch.setattr("sys.argv", argv)
    with pytest.raises(SystemExit) as exc:
        cli.app()
    assert exc.value.code == 3 and not posted


def test_mcp_passes_the_timeout_to_the_remote_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.mcp.server as mcp_server

    seen: list[tuple[str | None, str | None, float]] = []
    monkeypatch.delenv("VERDICT_CLIENT_TIMEOUT_S", raising=False)
    monkeypatch.setattr(mcp_server, "run_stdio", lambda url, key, timeout: seen.append((url, key, timeout)))
    args = ["mcp", "--url", "http://verdict.example", "--api-key", "k"]
    assert runner.invoke(cli.app, args, env={"VERDICT_CLIENT_TIMEOUT_S": "450"}).exit_code == 0
    assert runner.invoke(cli.app, [*args, "--timeout", "700"]).exit_code == 0
    assert seen == [("http://verdict.example", "k", 450.0), ("http://verdict.example", "k", 700.0)]


def test_feedback_command(engine: FakeEngine, tmp_path: Path) -> None:
    result = runner.invoke(cli.app, ["evaluate", str(_work_item(tmp_path, "approve it")), "--json"])
    verdict_id = json.loads(result.stdout)["id"]
    ok = runner.invoke(cli.app, ["feedback", verdict_id, "override", "--option", "1", "--note", "kept a"])
    assert ok.exit_code == 0, ok.output
    assert "override" in ok.stdout and "option: b" in ok.stdout
    feedback = engine.verdicts[verdict_id].feedback
    assert feedback is not None and feedback.note == "kept a"
    assert runner.invoke(cli.app, ["feedback", verdict_id, "maybe"]).exit_code == 3
    assert runner.invoke(cli.app, ["feedback", verdict_id, "agree", "--option", "2"]).exit_code == 3
    assert runner.invoke(cli.app, ["feedback", "unknown", "agree"]).exit_code == 3
