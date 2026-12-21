"""The published images' licence label agrees with the repository (board CORE #184).

`Dockerfile` labelled the CLI image `Proprietary` while `LICENSE` is Apache-2.0, so a
scanner reading the OCI label and a reader of the repository were told opposite things.
The label is now an SPDX expression: Apache-2.0 for the code, plus a `LicenseRef-` for
the CBTS-licensed Aeonik font the image also carries. This pins the label, the licence
file and the font's presence together, so none of the three can move alone.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXPECTED = "Apache-2.0 AND LicenseRef-CBTS-Aeonik"
DOCKERFILES = sorted(p for p in ROOT.rglob("Dockerfile") if "node_modules" not in p.parts)
LABEL = re.compile(r'org\.opencontainers\.image\.licenses="([^"]*)"')


def test_every_licence_label_is_the_one_statement() -> None:
    labels = {
        str(path.relative_to(ROOT)): LABEL.findall(path.read_text(encoding="utf-8"))
        for path in DOCKERFILES
    }
    assert labels["Dockerfile"] == [EXPECTED]
    for path, found in labels.items():
        assert all(value == EXPECTED for value in found), (path, found)


def test_the_label_names_the_licence_the_repository_grants() -> None:
    licence = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "Apache License" in licence and "Version 2.0, January 2004" in licence
    assert EXPECTED.startswith("Apache-2.0 ")


def test_the_font_the_label_carves_out_is_still_shipped() -> None:
    # If the font leaves the package, the LicenseRef should leave the label with it.
    assert (
        ROOT / "cna" / "report_engine" / "templates" / "assets" / "fonts" / "Aeonik-Regular.ttf"
    ).is_file()
