"""`verdict calibrate`: probe scoring, threshold suggestion, warnings and the CLI contract, offline."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from qdrant_client import QdrantClient
from typer.testing import CliRunner

from app.cli import main as cli
from app.rag.calibrate import (
    Probe,
    build_report,
    evaluate_probe,
    load_probes,
    matches,
    render_text,
    suggest_threshold,
)
from app.rag.embeddings import HashingEmbedder
from app.rag.store import KnowledgeStore
from app.schemas import Citation

runner = CliRunner()

KB = {
    "rules/retries.md": "# Retries\n\nOutbound HTTP clients retry with tenacity and exponential backoff.\n",
    "rules/migrations.md": "# Migrations\n\nDrop a database column in two releases: expand, then contract.\n",
}


def _hit(source: str, score: float) -> Citation:
    return Citation(source=source, heading="h", snippet="s", score=score)


def test_matches_exact_paths_and_globs() -> None:
    assert matches("rules/retries.md", ["rules/retries.md"])
    assert matches("rules/retries.md", ["rules/*.md"])
    assert not matches("rules/retries.md", ["other/*.md", "retries.md"])


def test_evaluate_probe_finds_rank_and_best_expected_score() -> None:
    probe = Probe(question="q", expect=["b.md"])
    result = evaluate_probe(probe, [_hit("a.md", 0.6), _hit("b.md", 0.5), _hit("b.md", 0.4)])
    assert (result.expected_rank, result.expected_score, result.top_score) == (2, 0.5, 0.6)
    missed = evaluate_probe(probe, [_hit("a.md", 0.6)])
    assert missed.expected_rank is None and missed.expected_score is None


def test_separated_distributions_give_the_midpoint() -> None:
    t = suggest_threshold([0.45, 0.6, 0.5], [0.2, 0.25])
    assert (t.method, t.value, t.margin) == ("midpoint", 0.35, 0.2)


def test_overlap_picks_the_best_cut_and_warns() -> None:
    on = Probe(question="on", expect=["a.md"])
    off = Probe(question="off", expect="off_topic")
    results = [
        evaluate_probe(on, [_hit("a.md", 0.3)]),
        evaluate_probe(on, [_hit("a.md", 0.6)]),
        evaluate_probe(on, [_hit("a.md", 0.7)]),
        evaluate_probe(off, [_hit("x.md", 0.4)]),
        evaluate_probe(off, [_hit("x.md", 0.1)]),
    ]
    report = build_report(results, current_threshold=0.5, k=5)
    assert report.suggested.method == "best_cut" and report.suggested.margin == -0.1
    assert report.suggested.value is not None and 0.4 < report.suggested.value < 0.6
    assert any("overlap" in w for w in report.warnings)
    assert report.coverage == pytest.approx(2 / 3, abs=1e-3) and report.leaks == 0.0
    assert report.current_coverage == pytest.approx(2 / 3, abs=1e-3) and report.current_leaks == 0.0


def test_one_sided_probe_sets_still_suggest_and_say_what_is_missing() -> None:
    only_on = suggest_threshold([0.4, 0.5], [])
    assert (only_on.method, only_on.value) == ("below_on_topic", 0.38)
    only_off = suggest_threshold([], [0.2])
    assert (only_off.method, only_off.value) == ("above_off_topic", 0.22)
    report = build_report([evaluate_probe(Probe(question="q", expect=["a.md"]), [_hit("a.md", 0.4)])], 0.3, 5)
    assert any("no off_topic probes" in w for w in report.warnings)


def test_hit_at_k_and_text_rendering() -> None:
    probe = Probe(question="Which retry library?", expect=["a.md"])
    results = [
        evaluate_probe(probe, [_hit("a.md", 0.7)]),
        evaluate_probe(probe, [_hit("z.md", 0.7), _hit("y.md", 0.6), _hit("a.md", 0.5)]),
        evaluate_probe(probe, [_hit("z.md", 0.7)]),
    ]
    report = build_report(results, 0.4, 5)
    assert report.hit_at_1 == pytest.approx(1 / 3, abs=1e-3)
    assert report.hit_at_3 == pytest.approx(2 / 3, abs=1e-3)
    text = render_text(report)
    assert "rank 3, score 0.50" in text and "MISS (not in top 5)" in text and "hit@1 33%" in text


def test_load_probes_rejects_bad_files(tmp_path: Path) -> None:
    path = tmp_path / "p.json"
    path.write_text(json.dumps([{"question": "q", "expect": []}]), encoding="utf-8")
    with pytest.raises(ValueError, match="probe 0"):
        load_probes(path)
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="non-empty JSON list"):
        load_probes(path)
    path.write_text(
        json.dumps([{"question": "q", "expect": "off_topic", "layer": "context"}]), encoding="utf-8"
    )
    assert load_probes(path)[0].layer == "context"


@pytest.fixture
def kb_store(monkeypatch: pytest.MonkeyPatch) -> KnowledgeStore:
    store = KnowledgeStore(QdrantClient(location=":memory:"), HashingEmbedder())
    store.ingest(KB)

    def fake_store(*args: Any) -> tuple[KnowledgeStore, int]:
        return store, 2

    monkeypatch.setattr(cli, "_calibration_store", fake_store)
    return store


def _probes(tmp_path: Path) -> Path:
    path = tmp_path / "probes.json"
    probes = [
        {
            "question": "Should HTTP clients retry with tenacity and exponential backoff?",
            "expect": ["rules/*"],
        },
        {
            "question": "How do we drop a database column, expand then contract?",
            "expect": ["rules/migrations.md"],
        },
        {"question": "Bake sourdough bread at home", "expect": "off_topic"},
    ]
    path.write_text(json.dumps(probes), encoding="utf-8")
    return path


@pytest.mark.usefixtures("kb_store")
def test_cli_json_report_on_a_real_store(tmp_path: Path) -> None:
    result = runner.invoke(cli.app, ["calibrate", "--probes", str(_probes(tmp_path)), "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["hit_at_1"] == 1.0 and report["on_topic"]["count"] == 2
    assert report["suggested"]["value"] is not None
    assert {h["source"] for h in report["probes"][0]["hits"]} <= set(KB)


@pytest.mark.usefixtures("kb_store")
def test_cli_gate_exits_1_below_min_hit_at_1(tmp_path: Path) -> None:
    path = tmp_path / "probes.json"
    path.write_text(
        json.dumps([{"question": "tenacity retries", "expect": ["nowhere.md"]}]), encoding="utf-8"
    )
    assert runner.invoke(cli.app, ["calibrate", "--probes", str(path)]).exit_code == 0
    assert (
        runner.invoke(cli.app, ["calibrate", "--probes", str(path), "--min-hit-at-1", "0.9"]).exit_code == 1
    )


@pytest.mark.usefixtures("kb_store")
def test_cli_errors_exit_3(tmp_path: Path) -> None:
    assert runner.invoke(cli.app, ["calibrate", "--probes", str(tmp_path / "missing.json")]).exit_code == 3
    args = ["calibrate", "--probes", str(_probes(tmp_path)), "--embedding-backend", "nope"]
    assert runner.invoke(cli.app, args).exit_code == 3


def test_in_memory_store_indexes_a_folder(tmp_path: Path) -> None:
    for name, text in KB.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    store, per_source = cli._calibration_store("hashing", None, True, tmp_path)
    assert sorted(store.list_documents()) == sorted(KB) and per_source >= 1
