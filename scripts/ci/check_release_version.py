#!/usr/bin/env python3
"""Refuse a release tag that does not match the tree it points at.

Workflow 310 publishes for every pushed `v*.*.*` tag. Without this check a tag
on any commit, on any branch, naming any version, builds and pushes an image
labelled with that version. This script runs in 310's `preflight` job, before
any registry credential exists, and fails closed unless all of these hold:

1. The tag is strict SemVer: `vMAJOR.MINOR.PATCH` with an optional
   `-alpha.N`, `-beta.N` or `-rc.N` pre-release. Anything else is refused
   rather than guessed at, because each form must map to exactly one PEP 440
   version.
2. `pyproject.toml` `[project] version` is that version in canonical PEP 440
   form (`1.2.0`, `1.2.0a1`, `1.2.0b0`, `1.2.0rc2`), and the fallback literal in
   `cna/__init__.py` is the same string.
3. `apps/cna-web/package.json` `version`, and both root versions recorded in
   `apps/cna-web/package-lock.json`, equal the tag's SemVer string.
4. `CHANGELOG.md` has a dated `## [<semver>] - YYYY-MM-DD` heading for it, and
   no `## [<semver>] - withdrawn` heading (in either pre-release spelling,
   `-rc1` or `-rc.1`): a withdrawn identity is never reused (board CORE #185).
5. With `--require-ancestor-of REF`, the checkout is the tagged commit and that
   commit is reachable from REF (310 passes `refs/remotes/origin/main`): only
   reviewed, merged code is released. REF must be fully qualified, because a
   short name can be shadowed by a pushed tag of the same name.

Configuration comes from the environment, never from interpolated workflow
expressions:

    RELEASE_TAG   the pushed tag name, e.g. v1.0.0 (310 passes github.ref_name).
    RELEASE_SHA   optional: the tagged commit; defaults to HEAD.

Exit 0: every check passed. Exit 1: the tag does not match the tree.
Exit 2: the script was invoked with missing or malformed configuration.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

TAG_PATTERN = re.compile(
    r"^v(?P<core>(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))"
    r"(?:-(?P<label>alpha|beta|rc)\.(?P<number>0|[1-9]\d*))?$"
)
PEP440_LABEL = {"alpha": "a", "beta": "b", "rc": "rc"}

PYPROJECT = PurePosixPath("pyproject.toml")
PACKAGE_INIT = PurePosixPath("cna/__init__.py")
WEB_PACKAGE = PurePosixPath("apps/cna-web/package.json")
WEB_LOCK = PurePosixPath("apps/cna-web/package-lock.json")
CHANGELOG = PurePosixPath("CHANGELOG.md")


class ConfigError(Exception):
    """The script was invoked wrongly; distinct from a failed check."""


@dataclass(frozen=True)
class ReleaseVersion:
    tag: str
    semver: str
    pep440: str


def parse_tag(tag: str) -> ReleaseVersion | None:
    match = TAG_PATTERN.fullmatch(tag)
    if match is None:
        return None
    core, label, number = match["core"], match["label"], match["number"]
    if label is None:
        return ReleaseVersion(tag, core, core)
    return ReleaseVersion(tag, f"{core}-{label}.{number}", f"{core}{PEP440_LABEL[label]}{number}")


def _read(root: Path, relative: PurePosixPath, errors: list[str]) -> str | None:
    try:
        return (root / relative).read_text(encoding="utf-8")
    except OSError as exc:
        errors.append(f"{relative}: cannot be read ({exc.strerror or exc}).")
        return None


def _check_pyproject(root: Path, release: ReleaseVersion, errors: list[str]) -> None:
    text = _read(root, PYPROJECT, errors)
    if text is None:
        return
    try:
        version = tomllib.loads(text).get("project", {}).get("version")
    except tomllib.TOMLDecodeError as exc:
        errors.append(f"{PYPROJECT}: not valid TOML ({exc}).")
        return
    if version != release.pep440:
        errors.append(
            f"{PYPROJECT}: [project] version is {version!r}; tag {release.tag} requires {release.pep440!r}."
        )


def _check_package_init(root: Path, release: ReleaseVersion, errors: list[str]) -> None:
    text = _read(root, PACKAGE_INIT, errors)
    if text is None:
        return
    fallbacks = [
        node.value.value
        for node in ast.walk(ast.parse(text))
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    ]
    if not fallbacks:
        errors.append(f"{PACKAGE_INIT}: no literal __version__ fallback found.")
    for value in fallbacks:
        if value != release.pep440:
            errors.append(
                f"{PACKAGE_INIT}: __version__ fallback is {value!r}; tag {release.tag} requires {release.pep440!r}."
            )


def _load_json(root: Path, relative: PurePosixPath, errors: list[str]) -> dict | None:
    text = _read(root, relative, errors)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        errors.append(f"{relative}: not valid JSON ({exc.msg}).")
        return None
    if not isinstance(data, dict):
        errors.append(f"{relative}: top level is not an object.")
        return None
    return data


def _check_web(root: Path, release: ReleaseVersion, errors: list[str]) -> None:
    package = _load_json(root, WEB_PACKAGE, errors)
    if package is not None and package.get("version") != release.semver:
        errors.append(
            f"{WEB_PACKAGE}: version is {package.get('version')!r}; tag {release.tag} requires {release.semver!r}."
        )
    lock = _load_json(root, WEB_LOCK, errors)
    if lock is None:
        return
    root_package = (
        lock.get("packages", {}).get("", {}) if isinstance(lock.get("packages"), dict) else {}
    )
    for where, value in (
        ("version", lock.get("version")),
        ('packages[""].version', root_package.get("version")),
    ):
        if value != release.semver:
            errors.append(
                f"{WEB_LOCK}: {where} is {value!r}; tag {release.tag} requires {release.semver!r}."
            )


def _withdrawn_key(version: str) -> str:
    """`1.0.0-rc1` and `1.0.0-rc.1` name one release; compare them as one."""
    return re.sub(
        r"-(alpha|beta|rc)\.?0*(\d+)$",
        r"-\1\2",
        version.strip().lower().removeprefix("v"),
    )


def _check_changelog(root: Path, release: ReleaseVersion, errors: list[str]) -> None:
    text = _read(root, CHANGELOG, errors)
    if text is None:
        return
    heading = re.compile(
        rf"^## \[{re.escape(release.semver)}\] - \d{{4}}-\d{{2}}-\d{{2}}[ \t]*$", re.MULTILINE
    )
    if heading.search(text) is None:
        errors.append(f"{CHANGELOG}: no dated heading '## [{release.semver}] - YYYY-MM-DD'.")
    # Board CORE #185: a version CHANGELOG.md records as withdrawn is never released,
    # in any spelling, even if a dated heading for it is added later.
    withdrawn = re.findall(
        r"^##\s+\[([^\]]+)\]\s+[-\u2013\u2014]\s+withdrawn\b.*$", text, re.MULTILINE | re.IGNORECASE
    )
    if _withdrawn_key(release.semver) in {_withdrawn_key(v) for v in withdrawn}:
        errors.append(
            f"{CHANGELOG}: {release.semver} is recorded as withdrawn; release the next pre-release or the final version."
        )


def _check_ancestry(root: Path, commit: str, ref: str, errors: list[str]) -> None:
    if not commit or commit.startswith("-"):
        raise ConfigError(f"invalid commit for the ancestry check: {commit!r}")
    # A short name such as `origin/main` resolves `refs/tags/origin/main` before
    # `refs/remotes/origin/main`, so anyone who can push a tag could shadow it.
    if not ref.startswith("refs/"):
        raise ConfigError(f"ancestry ref must be fully qualified (refs/...): {ref!r}")

    def rev(spec: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{spec}^{{commit}}"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )

    # The version files were read from the checkout; they only describe the tag
    # if the checkout is the tagged commit.
    head, tagged = rev("HEAD"), rev(commit)
    if head.returncode != 0 or tagged.returncode != 0:
        errors.append(f"git: HEAD or tagged commit {commit} does not resolve to a commit.")
        return
    if head.stdout.strip() != tagged.stdout.strip():
        errors.append(
            f"git: checkout HEAD {head.stdout.strip()} is not the tagged commit {commit}."
        )
        return
    resolved = rev(ref)
    if resolved.returncode != 0:
        errors.append(
            f"git: {ref} does not resolve to a commit, so the tag's origin cannot be proven."
        )
        return
    result = subprocess.run(
        ["git", "merge-base", "--is-ancestor", commit, resolved.stdout.strip()],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 1:
        errors.append(
            f"git: tagged commit {commit} is not reachable from {ref}; release only merged code."
        )
    elif result.returncode != 0:
        errors.append(
            f"git: ancestry of {commit} against {ref} could not be checked ({result.stderr.strip()})."
        )


def check_release(
    root: Path, tag: str, commit: str = "HEAD", ancestor_of: str | None = None
) -> list[str]:
    release = parse_tag(tag)
    if release is None:
        return [
            f"tag {tag!r} is not vMAJOR.MINOR.PATCH with an optional -alpha.N, -beta.N or -rc.N pre-release.",
        ]
    errors: list[str] = []
    _check_pyproject(root, release, errors)
    _check_package_init(root, release, errors)
    _check_web(root, release, errors)
    _check_changelog(root, release, errors)
    if ancestor_of is not None:
        _check_ancestry(root, commit, ancestor_of, errors)
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--root", type=Path, default=Path.cwd(), help="repository root (default: cwd)"
    )
    parser.add_argument(
        "--require-ancestor-of",
        metavar="REF",
        help="refuse unless the tagged commit is reachable from REF",
    )
    args = parser.parse_args(argv)

    tag = os.environ.get("RELEASE_TAG", "")
    if not tag:
        print("::error::RELEASE_TAG is not set.", file=sys.stderr)
        return 2
    try:
        errors = check_release(
            args.root, tag, os.environ.get("RELEASE_SHA") or "HEAD", args.require_ancestor_of
        )
    except ConfigError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 2
    for error in errors:
        print(f"::error::{error}")
    if errors:
        print(f"Release {tag} refused: {len(errors)} check(s) failed. Nothing was built or pushed.")
        return 1
    print(f"Release {tag} matches the tree.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
