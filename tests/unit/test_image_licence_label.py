"""Every published image states one licence, and it agrees with the repository (board CORE #184).

The CLI image was labelled `Proprietary` while `LICENSE` is Apache-2.0, and the API, web
and migrator images carried no label at all, so a scanner reading the OCI label and a
reader of the repository were told different things. Each shipped stage now carries an
SPDX expression: Apache-2.0 for the code, plus `LicenseRef-CBTS-Aeonik` in every image
that also carries the CBTS-licensed Aeonik font, which Apache-2.0 does not cover.

This pins the labels, the licence file and the font's presence together. It reads the
Dockerfiles; it does not prove what `docker inspect` reports on a published image.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.unit.test_image_security_upgrade import SHIPPED_STAGES

ROOT = Path(__file__).resolve().parents[2]
CODE = "Apache-2.0"
WITH_FONT = f"{CODE} AND LicenseRef-CBTS-Aeonik"
CLI_FONT = ROOT / "cna" / "report_engine" / "templates" / "assets" / "fonts" / "Aeonik-Regular.ttf"
WEB_FONT = ROOT / "apps" / "cna-web" / "app" / "fonts" / "Aeonik-Regular.ttf"

# (Dockerfile, shipped stage) -> the licence statement, and the font file that justifies it.
EXPECTED: dict[tuple[str, str], tuple[str, Path | None]] = {
    ("Dockerfile", "final"): (WITH_FONT, CLI_FONT),
    ("apps/cna-api/Dockerfile", "final"): (WITH_FONT, CLI_FONT),
    ("apps/cna-web/Dockerfile", "runner"): (WITH_FONT, WEB_FONT),
    ("apps/cna-web/Dockerfile", "migrator"): (CODE, None),
}
LABEL = re.compile(r"org\.opencontainers\.image\.licenses=(\"[^\"]*\"|'[^']*'|\S+)")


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


def test_every_shipped_stage_is_covered() -> None:
    shipped = {(path, stage) for path, stages in SHIPPED_STAGES.items() for stage in stages}
    assert set(EXPECTED) == shipped


@pytest.mark.parametrize(("dockerfile", "stage"), sorted(EXPECTED))
def test_each_shipped_stage_states_its_licence_once(dockerfile: str, stage: str) -> None:
    assert stage_labels(dockerfile)[stage] == [EXPECTED[(dockerfile, stage)][0]]


@pytest.mark.parametrize("dockerfile", sorted({path for path, _ in EXPECTED}))
def test_no_other_stage_carries_a_licence_label(dockerfile: str) -> None:
    shipped = {stage for path, stage in EXPECTED if path == dockerfile}
    stray = {
        stage: values
        for stage, values in stage_labels(dockerfile).items()
        if values and stage not in shipped
    }
    assert not stray


def test_the_code_licence_is_the_one_the_repository_grants() -> None:
    licence = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "Apache License" in licence and "Version 2.0, January 2004" in licence
    assert all(value.split(" AND ")[0] == CODE for value, _ in EXPECTED.values())


@pytest.mark.parametrize(
    "font",
    sorted({font for _, font in EXPECTED.values() if font}),
    ids=lambda p: p.parent.parent.name,
)
def test_each_font_the_labels_carve_out_is_still_shipped(font: Path) -> None:
    # If the font leaves the tree, the LicenseRef should leave the label with it.
    assert font.is_file()
    for ignore in (ROOT / ".dockerignore", ROOT / "apps" / "cna-web" / ".dockerignore"):
        if ignore.is_file():
            patterns = ignore.read_text(encoding="utf-8").splitlines()
            assert not [p for p in patterns if "ttf" in p or "fonts" in p], ignore
