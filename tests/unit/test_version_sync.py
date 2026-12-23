"""The release version has one source (.release-please-manifest.json); every copy must match it and sit where
release-please rewrites it. See scripts/check_versions.py and docs/ARCHITECTURE.md (ADR-A35)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import check_versions  # noqa: E402

# Built by concatenation so this file does not pin anything itself.
REPO = "github.com/discmitter/" + "verdict-agent"
IMAGE = "ghcr.io/discmitter/" + "verdict-agent"


def test_every_copy_of_the_version_agrees_with_the_manifest() -> None:
    assert check_versions.problems() == []


def test_the_manifest_is_the_only_source_release_please_reads() -> None:
    config = check_versions.release_config()
    assert config["packages"]["."]["package-name"] == "verdict-agent"
    assert config["include-component-in-tag"] is False  # tags are v<version>, which the pins reference
    registered = check_versions.extra_files(config)
    assert {e["jsonpath"] for e in registered[".claude-plugin/plugin.json"]} >= {"$.version"}
    assert registered["plugins/verdict-agent-gate/.claude-plugin/plugin.json"][0]["jsonpath"] == "$.version"


def _tree(tmp_path: Path, version: str = "0.4.0", extra: list[object] | None = None) -> Path:
    """A minimal repository with every declared copy of the version."""
    (tmp_path / ".release-please-manifest.json").write_text(json.dumps({".": version}))
    (tmp_path / "release-please-config.json").write_text(
        json.dumps({"packages": {".": {"package-name": "verdict-agent", "extra-files": extra or []}}})
    )
    (tmp_path / "pyproject.toml").write_text(f'[project]\nname = "verdict-agent"\nversion = "{version}"\n')
    (tmp_path / "uv.lock").write_text(f'[[package]]\nname = "verdict-agent"\nversion = "{version}"\n')
    for path in (".claude-plugin/plugin.json", "plugins/verdict-agent-gate/.claude-plugin/plugin.json"):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(json.dumps({"version": version}))
    (tmp_path / "apm.yml").write_text(
        f"name: verdict-agent\nversion: {version}  # x-release-please-version\n"
    )
    (tmp_path / "site").mkdir()
    (tmp_path / "site/openapi.json").write_text(json.dumps({"info": {"version": version}}))
    return tmp_path


def _problems(root: Path, *files: str) -> list[str]:
    return check_versions.problems(root, files=list(files))


def test_a_clean_tree_passes(tmp_path: Path) -> None:
    assert _problems(_tree(tmp_path)) == []


def test_a_copy_that_differs_from_the_manifest_fails(tmp_path: Path) -> None:
    root = _tree(tmp_path)
    (root / "plugins/verdict-agent-gate/.claude-plugin/plugin.json").write_text(
        json.dumps({"version": "0.3.9"})
    )
    assert any("verdict-agent-gate" in p and "0.3.9" in p for p in _problems(root))


def test_a_pin_in_an_unregistered_file_fails(tmp_path: Path) -> None:
    root = _tree(tmp_path)
    (root / "NOTES.md").write_text(f"uvx --from git+https://{REPO}@v0.4.0 verdict\n")
    assert any(
        "NOTES.md" in p and "not in release-please-config.json" in p for p in _problems(root, "NOTES.md")
    )


def test_a_pin_on_an_unmarked_line_fails(tmp_path: Path) -> None:
    root = _tree(tmp_path, extra=["NOTES.md"])
    (root / "NOTES.md").write_text(f"docker pull {IMAGE}:0.4.0\n")
    assert any("without a release-please marker" in p for p in _problems(root, "NOTES.md"))


def test_marked_lines_and_blocks_pass(tmp_path: Path) -> None:
    root = _tree(tmp_path, extra=["NOTES.md"])
    (root / "NOTES.md").write_text(
        f"docker pull {IMAGE}:0.4.0  # x-release-please-version\n"
        "<!-- x-release-please-start-version -->\n"
        f"uvx --from git+https://{REPO}@v0.4.0 verdict mcp --url http://127.0.0.1:7860\n"
        "<!-- x-release-please-end -->\n"
    )
    assert _problems(root, "NOTES.md") == []


def test_another_version_first_on_a_marked_line_fails(tmp_path: Path) -> None:
    root = _tree(tmp_path, extra=["NOTES.md"])
    (root / "NOTES.md").write_text(
        f"docker run -p 127.0.0.1:7860:7860 {IMAGE}:0.4.0  # x-release-please-version\n"
    )
    assert any("would rewrite '127.0.0'" in p for p in _problems(root, "NOTES.md"))


def test_a_pin_with_the_wrong_version_fails(tmp_path: Path) -> None:
    root = _tree(tmp_path, extra=["NOTES.md"])
    (root / "NOTES.md").write_text(f"docker pull {IMAGE}:0.3.0  # x-release-please-version\n")
    assert any("pins 0.3.0" in p for p in _problems(root, "NOTES.md"))


def test_a_json_pin_must_be_at_a_registered_jsonpath(tmp_path: Path) -> None:
    pin = f"git+https://{REPO}@v0.4.0"
    hooks = {"hooks": [{"command": f"uvx --from {pin} verdict hook"}], "other": f"uvx --from {pin} verdict"}
    entry = {"type": "json", "path": "hooks.json", "jsonpath": "$.hooks[0].command"}
    root = _tree(tmp_path, extra=[entry])
    (root / "hooks.json").write_text(json.dumps(hooks, indent=2))
    found = _problems(root, "hooks.json")
    assert len(found) == 1 and "1 of 2 pins are not at a registered jsonpath" in found[0]


def test_a_git_install_without_a_ref_fails(tmp_path: Path) -> None:
    root = _tree(tmp_path)
    (root / "NOTES.md").write_text(f"uv tool install git+https://{REPO}\n")
    assert any("without a ref" in p for p in _problems(root, "NOTES.md"))
    (root / "NOTES.md").write_text(f"uv tool install git+https://{REPO}@main\n")
    assert _problems(root, "NOTES.md") == []


def test_a_registered_file_that_is_gone_fails(tmp_path: Path) -> None:
    root = _tree(tmp_path, extra=["GONE.md"])
    assert any("GONE.md does not exist" in p for p in _problems(root))


@pytest.mark.parametrize(
    ("path", "expected"),
    [("$.version", ["1"]), ("$.a['b-c'][1]", ["y"]), ("$.a['b-c'][5]", []), ("$.missing.x", [])],
)
def test_json_values_supports_the_paths_in_the_config(path: str, expected: list[str]) -> None:
    assert check_versions.json_values({"version": "1", "a": {"b-c": ["x", "y"]}}, path) == expected
