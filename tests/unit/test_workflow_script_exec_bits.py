"""A script a workflow runs by path must be executable in git.

CORE #262. `scripts/ci/retry_image_build.sh` was committed `100644` and every
publishing build in `200-build-images.yml` invoked it by bare path, so the
runner found the file, refused to execute it, and the job died with exit code
126 before a single image was built. Nothing in CI could catch it: no gate runs
`200`, and on Windows the working tree carries no mode bit to notice.

The failure was safe -- `tag-images`, `publish-build-manifest` and
`notify-appliances` all skipped, so no unsigned digest was tagged and neither
appliance saw a new image -- but publishing stayed broken until the mode was
fixed. This guard reads the mode git records, not the mode on disk, because the
first is what the runner checks out and the second does not survive Windows.

A script invoked as `bash x.sh` or `python3 x.py` needs no exec bit: the
interpreter is named, so the mode is irrelevant. Only a bare path is checked.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))

#: A repository script path appearing anywhere on a line.
SCRIPT_PATH = re.compile(r"(?P<path>(?:\./)?scripts/[\w./-]+\.(?:sh|py))\b")
#: The same path, but named as an argument to an interpreter ON THE SAME LINE.
#: `bash x.sh`, `python3 x.py`, `source x.sh`, `. x.sh` need no exec bit.
#:
#: Matching is done per line and never across a newline. An earlier version of
#: this guard used `\s+` and allowed the `.` alternative (the `source` builtin)
#: to match the `.` that ends a `docker buildx build ... .` command, swallowing
#: the invocation on the NEXT line -- so the guard passed while the very script
#: it was written for sat at mode 100644. A guard that cannot fail is worse than
#: no guard, so the non-vacuity test below names the script explicitly.
INTERPRETED = re.compile(
    r"(?:\b(?:bash|sh|python3?|source)|(?<![\w.])\.)"
    r"[^\S\n]+(?:-\S+[^\S\n]+)*"
    r"(?:\./)?scripts/[\w./-]+\.(?:sh|py)\b"
)


def recorded_modes() -> dict[str, str]:
    """Mode git has recorded for every tracked file -- not the mode on disk."""
    out = subprocess.run(
        ["git", "ls-files", "-s"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    modes = {}
    for line in out.splitlines():
        if not line.strip():
            continue
        meta, _, path = line.partition("\t")
        modes[path.strip()] = meta.split()[0]
    return modes


def bare_invocations(text: str) -> set[str]:
    """Paths a workflow runs directly, i.e. relying on the file's exec bit.

    Comments are stripped first: a path named in a comment is documentation,
    not an invocation. Each line is considered on its own.
    """
    found = set()
    for raw in text.splitlines():
        line = re.sub(r"(?<!\$)#.*$", "", raw)
        if not SCRIPT_PATH.search(line):
            continue
        if INTERPRETED.search(line):
            continue
        for match in SCRIPT_PATH.finditer(line):
            found.add(match.group("path").removeprefix("./"))
    return found


def test_the_scan_finds_something() -> None:
    """Non-vacuity: if the regex stops matching, every other test here passes emptily."""
    found = set()
    for workflow in WORKFLOWS:
        found |= bare_invocations(workflow.read_text(encoding="utf-8"))
    # Named explicitly: the first version of this guard matched nothing in
    # 200-build-images.yml and still passed, because a generic "found anything"
    # check was satisfied by a different file (CORE #262).
    for expected in ("scripts/ci/retry_image_build.sh", "scripts/ci/sign_image.sh"):
        assert expected in found, (
            f"{expected} is invoked by bare path in a workflow but this guard no longer "
            f"sees it, so its mode is not being checked. Found instead: {sorted(found)}"
        )


@pytest.mark.parametrize("workflow", WORKFLOWS, ids=lambda p: p.name)
def test_every_bare_script_invocation_is_executable(workflow: Path) -> None:
    modes = recorded_modes()
    problems = []
    for path in sorted(bare_invocations(workflow.read_text(encoding="utf-8"))):
        mode = modes.get(path)
        if mode is None:
            problems.append(f"{path}: invoked by {workflow.name} but not tracked by git")
        elif mode != "100755":
            problems.append(
                f"{path}: {workflow.name} runs it by bare path but git records mode {mode}; "
                "the runner will fail with exit code 126 (CORE #262)"
            )
    assert not problems, "\n".join(problems)
