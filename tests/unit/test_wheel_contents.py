"""The wheel must carry every file the installed app reads outside Python modules."""

from __future__ import annotations

import tomllib
from pathlib import Path

from app.ui.samples import SAMPLES

ROOT = Path(__file__).resolve().parents[2]


def test_every_ui_sample_is_packaged_in_the_wheel() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    force_include = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    for sample in SAMPLES:
        assert force_include.get(f"examples/{sample.filename}") == f"app/ui/examples/{sample.filename}", (
            f"examples/{sample.filename} is a UI sample but is not force-included in the wheel"
        )
    for source in force_include:
        assert (ROOT / source).is_file(), f"force-include names a missing file: {source}"
