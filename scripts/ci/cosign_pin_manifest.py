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
`300-test-codebase` gates) reads every core workflow as YAML and checks that
each file in `PIN_SITES` carries `COSIGN_VERSION` equal to `COSIGN_RELEASE`,
at any depth, and that no other workflow carries a pin or a literal
`cosign-release:`. So a bump here is a red build until `COSIGN_RELEASE` moves too:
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

It reads each sibling's last-fetched `origin/main` (`--sibling-ref` overrides),
not its working tree, and prints the commit it read: it does not fetch, so fetch
first. It refuses a path that is not a git repository or whose `origin` is not
exactly `saulpatino-cbts/<appliance>`, and exits non-zero unless every listed
file pins `COSIGN_RELEASE`, no other workflow pins at all, and no
`cosign-release:` input bypasses the pin with a literal.

CHANGING THE PIN
----------------
1. Bump `COSIGN_VERSION` in all eight files in `PIN_SITES` (three pull requests).
2. Move `COSIGN_RELEASE` below in the same core pull request.
3. Run the `--sibling` command above against both appliances once their pull
   requests merge.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"

# The release all eight files agree on. Verified 2026-12-21 by reading each
# appliance's `main`: every pin was v3.1.6.
COSIGN_RELEASE = "v3.1.6"

OWNER = "saulpatino-cbts"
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

# The only acceptable `cosign-release:` input: anything else installs a cosign
# that no COSIGN_VERSION pin records.
_INSTALLER_INPUT = "${{ env.COSIGN_VERSION }}"
_WORKFLOW_SUFFIXES = (".yml", ".yaml")


def _walk(node: Any, key: str) -> list[Any]:
    found: list[Any] = []
    if isinstance(node, dict):
        for k, v in node.items():
            if k == key:
                found.append(v)
            found.extend(_walk(v, key))
    elif isinstance(node, list):
        for item in node:
            found.extend(_walk(item, key))
    return found


def _steps(node: Any) -> list[dict]:
    """Every mapping with a `uses:` key, at any depth."""
    found: list[dict] = []
    if isinstance(node, dict):
        if "uses" in node:
            found.append(node)
        for v in node.values():
            found.extend(_steps(v))
    elif isinstance(node, list):
        for item in node:
            found.extend(_steps(item))
    return found


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that refuses a repeated key: PyYAML otherwise keeps the last one,
    so `COSIGN_VERSION: v2.0.0` followed by `COSIGN_VERSION: v3.1.6` would read as
    agreeing."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict:
        seen: set[Any] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)  # type: ignore[arg-type]
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f"duplicate key {key!r}", key_node.start_mark
                )
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def scan(label: str, text: str) -> tuple[list[str], list[str]]:
    """(COSIGN_VERSION values, problems) for one workflow, read as YAML.

    Every `COSIGN_VERSION` key at any depth counts: the AWS 320 pin that drifted
    sat in a job's `env`, not the workflow's. Every `sigstore/cosign-installer`
    step must take `cosign-release: ${{ env.COSIGN_VERSION }}`: a literal, or no
    input at all (the action's own default), bypasses the pin altogether.
    """
    try:
        document = yaml.load(text, Loader=_UniqueKeyLoader)  # noqa: S506 - a SafeLoader subclass
    except yaml.YAMLError as error:
        return [], [f"{label}: not valid YAML ({error}); cannot read its pins"]
    pins = [str(value) for value in _walk(document, "COSIGN_VERSION")]
    problems = [
        f"{label}: cosign-release is {value!r}, not {_INSTALLER_INPUT}"
        for value in _walk(document, "cosign-release")
        if value != _INSTALLER_INPUT
    ]
    for step in _steps(document):
        uses = step.get("uses")
        with_ = step.get("with")
        if (
            isinstance(uses, str)
            and uses.startswith("sigstore/cosign-installer@")
            and not (isinstance(with_, dict) and "cosign-release" in with_)
        ):
            problems.append(
                f"{label}: {uses} has no cosign-release input, so it installs its own default"
            )
    return pins, problems


def check_file(label: str, text: str, *, listed: bool) -> list[str]:
    """Problems with one file; a listed file must pin COSIGN_RELEASE, an unlisted one must not pin."""
    pins, problems = scan(label, text)
    if not listed:
        if pins:
            problems.append(f"{label}: carries a COSIGN_VERSION pin that PIN_SITES does not list")
        return problems
    if not pins:
        problems.append(f"{label}: carries no COSIGN_VERSION pin, but PIN_SITES lists it")
    problems.extend(
        f"{label}: COSIGN_VERSION is {value}, manifest records {COSIGN_RELEASE}"
        for value in pins
        if value != COSIGN_RELEASE
    )
    return problems


def _listed(repo: str) -> set[str]:
    return {path for site_repo, path in PIN_SITES if site_repo == repo}


def verify_local(workflows: Path = WORKFLOWS) -> list[str]:
    """Problems with this repository's own workflows against the manifest."""
    listed = {Path(path).name for path in _listed(CORE)}
    present = {p.name: p for p in workflows.iterdir() if p.suffix in _WORKFLOW_SUFFIXES}
    problems = [
        f"{name}: listed in PIN_SITES but missing" for name in sorted(listed - set(present))
    ]
    for name in sorted(present):
        text = present[name].read_text(encoding="utf-8")
        problems.extend(check_file(name, text, listed=name in listed))
    return problems


def _git(checkout: Path, *args: str) -> str:
    # An inherited GIT_DIR (inside a hook, say) would point `-C` at another repository.
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"}
    }
    return subprocess.run(
        ["git", "-C", str(checkout), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    ).stdout


def sibling_repository(origin_url: str) -> str | None:
    """The appliance an `origin` URL names, exact owner and name, https or ssh."""
    for repo in (AWS, AZURE):
        if re.fullmatch(
            rf"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/){OWNER}/{repo}(?:\.git)?/?",
            origin_url,
        ):
            return repo
    return None


def verify_sibling(sibling: Path, ref: str = "origin/main") -> tuple[list[str], str]:
    """(problems, the revision read) for one appliance checkout.

    Reads `ref` (by default the last-fetched `origin/main`), never the working
    tree, and checks every workflow at that ref: the listed files must pin
    COSIGN_RELEASE and no other file may pin at all. Identity comes from the
    `origin` remote only, exact owner and name. It does not fetch: fetch first.
    """
    if not sibling.is_dir():
        return [f"{sibling}: no such directory"], ""
    try:
        origin = _git(sibling, "remote", "get-url", "origin").strip()
    except (subprocess.CalledProcessError, OSError):
        return [f"{sibling}: not a git repository with an `origin` remote"], ""
    repo = sibling_repository(origin)
    if repo is None:
        return [
            f"{sibling}: origin {origin!r} is not {OWNER}/{AWS} or {OWNER}/{AZURE}; refusing"
        ], ""
    try:
        revision = _git(sibling, "log", "-1", "--format=%H %cI", f"{ref}^{{commit}}", "--").strip()
    except subprocess.CalledProcessError:
        return [f"{sibling}: ref {ref!r} does not resolve to a commit"], ""
    try:
        listing = _git(sibling, "ls-tree", "--name-only", f"{ref}:.github/workflows")
    except subprocess.CalledProcessError:
        return [f"{repo}: no .github/workflows at {ref}"], f"{repo} {ref} = {revision}"
    names = listing.splitlines()
    present = {f".github/workflows/{name}" for name in names if name.endswith(_WORKFLOW_SUFFIXES)}
    listed = _listed(repo)
    problems = [f"{repo}:{path}: not found at {ref}" for path in sorted(listed - present)]
    for path in sorted(present):
        try:
            text = _git(sibling, "show", f"{ref}:{path}")
        except subprocess.CalledProcessError:
            problems.append(f"{repo}:{path}: cannot be read at {ref}")
            continue
        problems.extend(check_file(f"{repo}:{path}@{ref}", text, listed=path in listed))
    return problems, f"{repo} {ref} = {revision}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--sibling", action="append", default=[], type=Path)
    parser.add_argument("--sibling-ref", default="origin/main")
    args = parser.parse_args(argv)

    problems = verify_local()
    for sibling in args.sibling:
        found, revision = verify_sibling(sibling, args.sibling_ref)
        if revision:
            print(f"read {revision}")
        problems.extend(found)
    for problem in problems:
        print(f"::error::{problem}")
    if problems:
        return 1
    checked = "this repository" + (f" and {len(args.sibling)} sibling(s)" if args.sibling else "")
    print(
        f"COSIGN_VERSION is {COSIGN_RELEASE} in every PIN_SITES file of {checked}, and pinned nowhere else."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
