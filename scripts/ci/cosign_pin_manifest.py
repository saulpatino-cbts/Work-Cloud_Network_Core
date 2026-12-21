"""The cosign release every CNA repository pins, recorded once (CORE #257).

`CLAUDE.md` contract item 5: the cosign release (`COSIGN_VERSION`) is pinned in
**eight** workflow files across three repositories -- two here, three in each
appliance -- and "nothing compares the three repositories against each other".
The AWS appliance's `320-publish-portal` pin once drifted a release behind while
every guard stayed green. AWS #159 answered the same shape for its shared files
with an offline manifest; this is the core's equivalent for the cosign pin.

WHAT THIS CATCHES, AND WHAT IT CANNOT
-------------------------------------
`verify_local()` (run by `tests/unit/test_cosign_pin_manifest.py`, which
`300-test-codebase` gates) checks that every core file in `PIN_SITES` carries
`COSIGN_VERSION` equal to `COSIGN_RELEASE`, and that no other core workflow
carries a pin. So a bump here is a red build until `COSIGN_RELEASE` moves too:
a one-line, reviewable diff that names the six appliance files the same bump
must reach.

It is NOT a parity check. Nothing that runs inside this repository can see the
appliances' bytes, and CI deliberately does not read them (a scheduled fetch is
`370-registry-cleanup`'s lesson: a check with no working notification path reads
as coverage and is not). Parity is a one-command local step for whoever holds
the checkouts:

    python scripts/ci/cosign_pin_manifest.py \\
        --sibling ../Work-Cloud_Network_AWS_Appliance \\
        --sibling ../Work-Cloud_Network_Azure_Appliance

It reads each sibling's `origin/main` (`--sibling-ref` overrides), not its
working tree, refuses a path that is not a git repository or whose remotes do
not name the appliance its files belong to, and exits non-zero unless every pin
in every listed file equals `COSIGN_RELEASE`.

CHANGING THE PIN
----------------
1. Bump `COSIGN_VERSION` in all eight files in `PIN_SITES` (three pull requests).
2. Move `COSIGN_RELEASE` below in the same core pull request.
3. Run the `--sibling` command above against both appliances once their pull
   requests merge.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"

# The release all eight files agree on. Verified 2026-12-21 by reading each
# appliance's `main`: every pin was v3.1.6.
COSIGN_RELEASE = "v3.1.6"

CORE = "Work-Cloud_Network_Core"
AWS = "Work-Cloud_Network_AWS_Appliance"
AZURE = "Work-Cloud_Network_Azure_Appliance"

_APPLIANCE_PINS = (
    ".github/workflows/210-deploy.yml",
    ".github/workflows/220-fast-redeploy.yml",
    ".github/workflows/320-publish-portal.yml",
)

# (repository, path) for every file that carries the pin. Count files.
PIN_SITES: tuple[tuple[str, str], ...] = (
    (CORE, ".github/workflows/200-build-images.yml"),
    (CORE, ".github/workflows/390-scan-images.yml"),
    *((AWS, path) for path in _APPLIANCE_PINS),
    *((AZURE, path) for path in _APPLIANCE_PINS),
)

# Every `COSIGN_VERSION:` key, at any indentation: the AWS 320 pin that drifted
# sat in a job's `env`, not the workflow's.
_PIN = re.compile(r"^\s*COSIGN_VERSION:\s*[\"']?([^\s\"'#]+)", re.MULTILINE)


def pins_in(text: str) -> list[str]:
    return _PIN.findall(text)


def check_file(label: str, text: str) -> list[str]:
    """Problems with one file's pins; empty when every pin equals COSIGN_RELEASE."""
    found = pins_in(text)
    if not found:
        return [f"{label}: carries no COSIGN_VERSION pin, but PIN_SITES lists it"]
    return [
        f"{label}: COSIGN_VERSION is {value}, manifest records {COSIGN_RELEASE}"
        for value in found
        if value != COSIGN_RELEASE
    ]


def verify_local(workflows: Path = WORKFLOWS) -> list[str]:
    """Problems with this repository's own pins against the manifest."""
    problems: list[str] = []
    listed = {Path(path).name for repo, path in PIN_SITES if repo == CORE}
    pinned = {p.name for p in workflows.glob("*.yml") if pins_in(p.read_text(encoding="utf-8"))}
    for name in sorted(pinned - listed):
        problems.append(f"{name}: carries a COSIGN_VERSION pin that PIN_SITES does not list")
    for name in sorted(listed):
        path = workflows / name
        if not path.is_file():
            problems.append(f"{name}: listed in PIN_SITES but missing")
            continue
        problems.extend(check_file(name, path.read_text(encoding="utf-8")))
    return problems


def _git(sibling: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(sibling), *args], check=True, capture_output=True, text=True
    ).stdout


def verify_sibling(sibling: Path, ref: str = "origin/main") -> list[str]:
    """Problems with one appliance checkout's pins, read from `ref`, not the tree."""
    if not sibling.is_dir():
        return [f"{sibling}: no such directory"]
    try:
        remotes = _git(sibling, "remote", "-v")
    except (subprocess.CalledProcessError, OSError):
        return [f"{sibling}: not a git repository"]
    repos = [repo for repo in (AWS, AZURE) if re.search(rf"/{re.escape(repo)}(\.git)?\s", remotes)]
    if len(repos) != 1:
        return [f"{sibling}: its remotes name neither appliance (or both); refusing to guess"]
    repo = repos[0]
    problems: list[str] = []
    for site_repo, path in PIN_SITES:
        if site_repo != repo:
            continue
        try:
            text = _git(sibling, "show", f"{ref}:{path}")
        except subprocess.CalledProcessError:
            problems.append(f"{repo}:{path}: not found at {ref}")
            continue
        problems.extend(check_file(f"{repo}:{path}@{ref}", text))
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--sibling", action="append", default=[], type=Path)
    parser.add_argument("--sibling-ref", default="origin/main")
    args = parser.parse_args(argv)

    problems = verify_local()
    for sibling in args.sibling:
        problems.extend(verify_sibling(sibling, args.sibling_ref))
    for problem in problems:
        print(f"::error::{problem}")
    if problems:
        return 1
    checked = "this repository" + (f" and {len(args.sibling)} sibling(s)" if args.sibling else "")
    print(f"COSIGN_VERSION is {COSIGN_RELEASE} in every PIN_SITES file of {checked}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
