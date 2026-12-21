"""Every published image states one licence, the repository's own (board CORE #184).

The CLI image was labelled `Proprietary` while `LICENSE` is Apache-2.0, and the API, web
and migrator images carried no label at all, so a scanner reading the OCI label and a
reader of the repository were told different things. Each shipped stage now carries
`org.opencontainers.image.licenses="Apache-2.0"`.

That statement is true only while nothing else ships. The CLI, API and web images used to
carry the CBTS Aeonik font, whose right to be redistributed from a public repository and
its images could not be verified, so the font files were removed and the stacks fall back
to installed fonts. A font file, `@font-face` rule or `next/font/local` import coming back
fails here: add it only with its licence verified, and its own SPDX term on the labels.

This reads the Dockerfiles and the tree; it does not prove what `docker inspect` reports
on a published image.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from tests.unit.test_image_security_upgrade import SHIPPED_STAGES

ROOT = Path(__file__).resolve().parents[2]
CODE = "Apache-2.0"
EXPECTED = {(path, stage): CODE for path, stages in SHIPPED_STAGES.items() for stage in stages}
LABEL = re.compile(r"org\.opencontainers\.image\.licenses=(\"[^\"]*\"|'[^']*'|\S+)")
FONT_SUFFIXES = {".ttf", ".otf", ".woff", ".woff2", ".eot", ".ttc"}
# Generated, vendored or tool directories: none of them is copied from this tree into an image.
NOT_SOURCE = {
    ".git",
    "node_modules",
    ".next",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
}
# The sources whose content is built into an image.
SHIPPED_SOURCES = (ROOT / "cna", ROOT / "apps")
FONT_LOADER = re.compile(r"@font-face\s*\{|from\s+[\"']next/font/local[\"']")


def source_files(*roots: Path):
    for root in roots:
        for directory, subdirectories, files in os.walk(root):
            subdirectories[:] = [d for d in subdirectories if d not in NOT_SOURCE]
            for name in files:
                yield Path(directory, name)


def stage_labels(dockerfile: str) -> dict[str, list[str]]:
    """Licence label values per stage name, in file order."""
    labels: dict[str, list[str]] = {}
    current = None
    for line in (ROOT / dockerfile).read_text(encoding="utf-8").splitlines():
        stage = re.match(r"FROM\s+\S+(?:\s+AS\s+(\S+))?", line, re.IGNORECASE)
        if stage:
            current = stage.group(1) or "<unnamed>"
            labels.setdefault(current, [])
        elif current is not None and not line.lstrip().startswith("#"):
            labels[current].extend(v.strip("\"'") for v in LABEL.findall(line))
    return labels


def test_every_shipped_stage_is_labelled() -> None:
    assert EXPECTED, "SHIPPED_STAGES is empty"
    assert {path for path, _ in EXPECTED} == {
        "Dockerfile",
        "apps/cna-api/Dockerfile",
        "apps/cna-web/Dockerfile",
    }


@pytest.mark.parametrize(("dockerfile", "stage"), sorted(EXPECTED))
def test_each_shipped_stage_states_its_licence_once(dockerfile: str, stage: str) -> None:
    assert stage_labels(dockerfile)[stage] == [EXPECTED[(dockerfile, stage)]]


@pytest.mark.parametrize("dockerfile", sorted({path for path, _ in EXPECTED}))
def test_no_other_stage_carries_a_licence_label(dockerfile: str) -> None:
    shipped = {stage for path, stage in EXPECTED if path == dockerfile}
    stray = {
        stage: values
        for stage, values in stage_labels(dockerfile).items()
        if values and stage not in shipped
    }
    assert not stray


def test_the_label_is_the_licence_the_repository_grants() -> None:
    licence = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "Apache License" in licence and "Version 2.0, January 2004" in licence


def test_no_font_file_is_in_the_tree() -> None:
    fonts = sorted(
        str(path.relative_to(ROOT))
        for path in source_files(ROOT)
        if path.suffix.lower() in FONT_SUFFIXES
    )
    assert fonts == [], f"font files whose licence the image label does not state: {fonts}"


def test_no_shipped_source_loads_a_bundled_font() -> None:
    loaders = sorted(
        str(path.relative_to(ROOT))
        for path in source_files(*SHIPPED_SOURCES)
        if path.suffix in {".css", ".ts", ".tsx", ".js", ".mjs", ".html", ".j2"}
        and FONT_LOADER.search(path.read_text(encoding="utf-8", errors="ignore"))
    )
    assert loaders == [], f"these load a font file the label does not cover: {loaders}"
