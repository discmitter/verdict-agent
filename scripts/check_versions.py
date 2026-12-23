"""Check that every copy of the release version equals the one in .release-please-manifest.json.

    uv run python scripts/check_versions.py                  # CI, via tests/unit/test_version_sync.py
    uv run python scripts/check_versions.py --expect 0.2.0   # the release workflow, against the new tag

The manifest is the single source of truth. Other files carry copies because each tool reads its own file
(pyproject.toml for Python, plugin.json for Claude Code and Copilot CLI, apm.yml for APM, docs for people).
release-please rewrites the copies listed under `extra-files` in release-please-config.json when it opens a
release PR; the release workflow's sync step rewrites uv.lock and the generated reference pages. This
script fails when:

- a copy differs from the manifest;
- a file pins one of our artifacts (`…/verdict-agent@v<version>`, `ghcr.io/…/verdict-agent:<version>`,
  `verdict-agent==<version>`) on a line release-please will not rewrite: the file is not registered, or the
  line has no `x-release-please-version` marker, is outside a marker block, or is not addressed by a
  registered jsonpath;
- release-please would rewrite the wrong number on a marked line (the first version-like string on a
  marked line must be ours, so `127.0.0.1:7860` before the pin breaks it);
- a git install of the package names no ref (`git+…/verdict-agent` alone tracks `main` silently);
- a registered extra file is missing or holds no version.

Standard library only, so it runs before `uv sync`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ".release-please-manifest.json"
CONFIG = "release-please-config.json"

# The regex release-please's Generic and GenericJson updaters use: they replace the first match on a line.
UPDATER_VERSION = re.compile(r"\d+\.\d+\.\d+(-[\w.]+)?(\+[-\w.]+)?")
_V = r"(?P<v>\d+\.\d+\.\d+(?:-[\w.]+)?)"
PIN_PATTERNS = (
    re.compile(r"github\.com/discmitter/verdict-agent@v" + _V),  # uvx / uv tool install from a tag
    re.compile(r"discmitter/verdict-agent#v" + _V),  # apm install owner/repo#tag
    re.compile(r"ghcr\.io/discmitter/verdict-agent:" + _V),  # container image
    re.compile(r"(?<![\w/-])verdict-agent(?:==|@)" + _V),  # a package index pin
    re.compile(r"git checkout v" + _V),  # a release checkout in the docs
)
UNPINNED_GIT = re.compile(r"git\+https://github\.com/discmitter/verdict-agent(?![\w.@/-])")
# Rewritten by the release workflow's sync step (uv lock + gen_docs.py), not by release-please.
SYNCED = frozenset({"uv.lock", "site/openapi.json", "site/src/content/docs/reference/cli.md"})
# History, not instructions.
IGNORED = frozenset({"CHANGELOG.md"})
INLINE_MARKER = "x-release-please-version"
BLOCK_START = "x-release-please-start-version"
BLOCK_END = "x-release-please-end"


@dataclass(frozen=True)
class Pin:
    path: str
    line: int  # 1-based
    version: str
    start: int  # column of the version in the line
    token: str  # the whole pin, e.g. "github.com/discmitter/verdict-agent@v<version>"


def manifest_version(root: Path = ROOT) -> str:
    return str(json.loads((root / MANIFEST).read_text(encoding="utf-8"))["."])


def release_config(root: Path = ROOT) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((root / CONFIG).read_text(encoding="utf-8"))
    return data


def extra_files(config: dict[str, Any]) -> dict[str, list[dict[str, str]]]:
    """Registered extra files by path; a bare string entry is a generic one."""
    entries: dict[str, list[dict[str, str]]] = {}
    for item in config["packages"]["."].get("extra-files", []):
        entry = {"type": "generic", "path": item} if isinstance(item, str) else dict(item)
        entries.setdefault(entry["path"], []).append(entry)
    return entries


def declared_versions(root: Path = ROOT) -> dict[str, str | None]:
    """Version fields of the manifests that declare one (not pins inside text)."""
    out: dict[str, str | None] = {}
    out["pyproject.toml"] = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ].get("version")
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    out["uv.lock"] = next(
        (p.get("version") for p in lock.get("package", []) if p.get("name") == "verdict-agent"), None
    )
    for path in (".claude-plugin/plugin.json", "plugins/verdict-agent-gate/.claude-plugin/plugin.json"):
        out[path] = json.loads((root / path).read_text(encoding="utf-8")).get("version")
    match = re.search(r"(?m)^version:\s*(\S+)", (root / "apm.yml").read_text(encoding="utf-8"))
    out["apm.yml"] = match.group(1) if match else None
    out["site/openapi.json"] = json.loads((root / "site/openapi.json").read_text(encoding="utf-8"))["info"][
        "version"
    ]
    return out


def tracked_files(root: Path = ROOT) -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", "-z"],  # noqa: S607 - git from PATH, as in CI and every checkout
        cwd=root,
        capture_output=True,
        check=True,
        text=True,
        encoding="utf-8",
    )
    return [p for p in result.stdout.split("\0") if p]


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return None


def find_pins(path: str, content: str) -> list[Pin]:
    pins = []
    for number, line in enumerate(content.splitlines(), start=1):
        for pattern in PIN_PATTERNS:
            for match in pattern.finditer(line):
                pins.append(Pin(path, number, match.group("v"), match.start("v"), match.group(0)))
    return pins


def marked_lines(content: str) -> set[int]:
    """1-based numbers of the lines release-please's Generic updater rewrites."""
    marked: set[int] = set()
    inside = False
    for number, line in enumerate(content.splitlines(), start=1):
        if BLOCK_END in line:
            inside = False
            continue
        if BLOCK_START in line:
            inside = True
            continue
        if inside or INLINE_MARKER in line:
            marked.add(number)
    return marked


_PATH_TOKEN = re.compile(r"\.([A-Za-z_][\w-]*)|\[(\d+)\]|\['([^']+)'\]")


def json_values(data: Any, jsonpath: str) -> list[Any]:
    """The value at a simple JSONPath (`$.a.b[0]['c-d']`), the subset release-please configs here use."""
    if not jsonpath.startswith("$"):
        raise ValueError(f"unsupported jsonpath: {jsonpath}")
    rest, node = jsonpath[1:], data
    while rest:
        match = _PATH_TOKEN.match(rest)
        if not match:
            raise ValueError(f"unsupported jsonpath: {jsonpath}")
        key, index, quoted = match.groups()
        try:
            node = node[int(index)] if index is not None else node[key if key is not None else quoted]
        except (KeyError, IndexError, TypeError):
            return []
        rest = rest[match.end() :]
    return [node]


VERSION_FIELD = re.compile(r"^\s*version:\s*" + _V + r"\b")


def _first_version_is_ours(line: str, pins_on_line: list[Pin]) -> bool:
    """The number release-please rewrites on a marked line is a pin of ours or a `version:` field."""
    first = UPDATER_VERSION.search(line)
    if first is None:
        return False
    field = VERSION_FIELD.match(line)
    return any(p.start == first.start() for p in pins_on_line) or (
        field is not None and field.start("v") == first.start()
    )


def problems(root: Path = ROOT, files: list[str] | None = None) -> list[str]:
    version = manifest_version(root)
    config = release_config(root)
    registered = extra_files(config)
    found: list[str] = []

    for path, value in declared_versions(root).items():
        if value != version:
            found.append(f"{path}: version {value!r}, manifest says {version!r}")

    for path, entries in registered.items():
        content = _read_text(root / path)
        if content is None:
            found.append(f"{CONFIG}: extra file {path} does not exist")
            continue
        if not UPDATER_VERSION.search(content):
            found.append(f"{CONFIG}: extra file {path} holds no version; remove it from extra-files")
        if path.endswith(".json"):
            data = json.loads(content)
            for entry in entries:
                if entry.get("type") == "json" and not any(
                    isinstance(v, str) and UPDATER_VERSION.search(v)
                    for v in json_values(data, entry["jsonpath"])
                ):
                    found.append(f"{CONFIG}: {path} {entry['jsonpath']} holds no version")

    for path in files if files is not None else tracked_files(root):
        if path in IGNORED or path in (CONFIG, MANIFEST):
            continue
        content = _read_text(root / path)
        if content is None:
            continue
        for number, line in enumerate(content.splitlines(), start=1):
            if UNPINNED_GIT.search(line):
                found.append(
                    f"{path}:{number}: git install of verdict-agent without a ref; pin the release "
                    f"(`…/verdict-agent@v{version}`, registered in {CONFIG}) or say `@main` explicitly"
                )
        pins = find_pins(path, content)
        if not pins:
            continue
        for pin in pins:
            if pin.version != version:
                found.append(f"{path}:{pin.line}: pins {pin.version}, manifest says {version}")
        if path in SYNCED:
            continue
        file_entries = registered.get(path)
        if not file_entries:
            found.append(
                f"{path}:{pins[0].line}: pins verdict-agent {pins[0].version} but is not in {CONFIG} "
                "extra-files; register it so release-please updates it"
            )
            continue
        if path.endswith(".json") and all(e.get("type") == "json" for e in file_entries):
            data = json.loads(content)
            addressed = [
                v for e in file_entries for v in json_values(data, e["jsonpath"]) if isinstance(v, str)
            ]
            # Compare counts: the same pin text can appear both at a registered path and elsewhere.
            covered = sum(len(find_pins(path, value)) for value in addressed)
            if covered < len(pins):
                found.append(
                    f"{path}: {len(pins) - covered} of {len(pins)} pins are not at a registered jsonpath "
                    f"in {CONFIG}"
                )
            continue
        marked = marked_lines(content)
        by_line: dict[int, list[Pin]] = {}
        for pin in pins:
            by_line.setdefault(pin.line, []).append(pin)
        for number, line_pins in by_line.items():
            if number not in marked:
                found.append(
                    f"{path}:{number}: pin without a release-please marker (`{INLINE_MARKER}` on the line or "
                    f"inside `{BLOCK_START}` … `{BLOCK_END}`)"
                )
            elif len(line_pins) > 1:
                found.append(f"{path}:{number}: two pins on one line; release-please rewrites only the first")
        lines = content.splitlines()
        for number in sorted(marked):
            first = UPDATER_VERSION.search(lines[number - 1])
            if first and not _first_version_is_ours(lines[number - 1], by_line.get(number, [])):
                found.append(
                    f"{path}:{number}: release-please would rewrite {first.group(0)!r} here (the first "
                    "version-like string on a marked line); move it or the marker"
                )
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument(
        "--expect", help="Also require the manifest to hold this version (e.g. from the tag)."
    )
    args = parser.parse_args()
    found = problems()
    if args.expect is not None and manifest_version() != args.expect.removeprefix("v"):
        found.insert(0, f"{MANIFEST}: {manifest_version()!r}, the release is {args.expect!r}")
    for line in found:
        print(f"::error::{line}" if "GITHUB_ACTIONS" in os.environ else line)
    if not found:
        print(f"all copies of the version are {manifest_version()}")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
