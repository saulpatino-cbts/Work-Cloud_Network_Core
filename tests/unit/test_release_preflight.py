"""Tests for scripts/ci/check_release_version.py and its wiring in workflow 310.

310 publishes for every pushed `v*.*.*` tag. The preflight refuses a tag that
does not match the versions the tree records or that points outside main, and
it runs in its own job before any registry credential is minted.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "ci" / "check_release_version.py"

_spec = importlib.util.spec_from_file_location("check_release_version", SCRIPT)
assert _spec and _spec.loader
crv = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = crv
_spec.loader.exec_module(crv)

RELEASE_FILE = REPO_ROOT / ".github" / "workflows" / "310-release-version.yml"


def write_tree(root: Path, *, pep440: str, semver: str, heading: str | None = None) -> None:
    (root / "cna").mkdir(parents=True, exist_ok=True)
    (root / "apps" / "cna-web").mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "cna"\nversion = "{pep440}"\n', encoding="utf-8"
    )
    (root / "cna" / "__init__.py").write_text(
        f'try:\n    __version__ = _v("cna")\nexcept E:\n    __version__ = "{pep440}"\n',
        encoding="utf-8",
    )
    (root / "apps" / "cna-web" / "package.json").write_text(
        json.dumps({"version": semver}), encoding="utf-8"
    )
    (root / "apps" / "cna-web" / "package-lock.json").write_text(
        json.dumps({"version": semver, "packages": {"": {"version": semver}}}), encoding="utf-8"
    )
    heading = heading if heading is not None else f"## [{semver}] - 2027-01-04"
    (root / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## [Unreleased]\n\n{heading}\n\n- x\n", encoding="utf-8"
    )


@pytest.mark.parametrize(
    ("tag", "semver", "pep440"),
    [
        ("v1.0.0", "1.0.0", "1.0.0"),
        ("v1.2.3-alpha.1", "1.2.3-alpha.1", "1.2.3a1"),
        ("v0.8.0-beta.0", "0.8.0-beta.0", "0.8.0b0"),
        ("v2.0.0-rc.2", "2.0.0-rc.2", "2.0.0rc2"),
    ],
)
def test_matching_tree_passes(tmp_path: Path, tag: str, semver: str, pep440: str) -> None:
    write_tree(tmp_path, pep440=pep440, semver=semver)
    assert crv.check_release(tmp_path, tag) == []


@pytest.mark.parametrize(
    "tag",
    [
        "1.0.0",
        "v1.0",
        "v01.0.0",
        "v1.0.0-beta",
        "v1.0.0-dev.1",
        "v1.0.0+build.1",
        "v1.0.0-rc.01",
        "v1.0.0.1",
    ],
)
def test_unmappable_tag_is_refused(tmp_path: Path, tag: str) -> None:
    write_tree(tmp_path, pep440="1.0.0", semver="1.0.0")
    errors = crv.check_release(tmp_path, tag)
    assert len(errors) == 1 and "is not vMAJOR.MINOR.PATCH" in errors[0]


def test_each_version_source_is_checked(tmp_path: Path) -> None:
    write_tree(tmp_path, pep440="0.9.0", semver="0.9.0", heading="## [0.9.0] - withdrawn")
    errors = crv.check_release(tmp_path, "v1.0.0")
    joined = "\n".join(errors)
    for source in (
        "pyproject.toml",
        "cna/__init__.py",
        "package.json:",
        "package-lock.json: version",
        'packages[""]',
        "CHANGELOG.md",
    ):
        assert source in joined, source
    assert len(errors) == 6


def test_undated_or_withdrawn_heading_is_refused(tmp_path: Path) -> None:
    write_tree(tmp_path, pep440="1.0.0", semver="1.0.0", heading="## [1.0.0] - withdrawn")
    assert any("CHANGELOG.md" in e for e in crv.check_release(tmp_path, "v1.0.0"))


@pytest.mark.parametrize(
    "withdrawn",
    [
        "## [1.0.0-rc1] - withdrawn",
        "## [1.0.0-rc.1] - withdrawn",
        "## [1.0.0-RC1] - Withdrawn",
        "## [1.0.0-rc01] - withdrawn",
        "## [1.0.0-rc1] - withdrawn (superseded by 1.0.0)",
        "##  [1.0.0-rc1] \u2014 withdrawn",
    ],
)
def test_a_withdrawn_identity_is_never_released_even_with_a_dated_heading(
    tmp_path: Path, withdrawn: str
) -> None:
    # CORE #185: CHANGELOG.md records `## [1.0.0-rc1] - withdrawn`. A later dated
    # `[1.0.0-rc.1]` heading must not turn that identity back into a release.
    write_tree(
        tmp_path,
        pep440="1.0.0rc1",
        semver="1.0.0-rc.1",
        heading=f"## [1.0.0-rc.1] - 2027-01-04\n\n{withdrawn}",
    )
    errors = crv.check_release(tmp_path, "v1.0.0-rc.1")
    assert errors == [
        "CHANGELOG.md: 1.0.0-rc.1 is recorded as withdrawn; release the next pre-release or the final version."
    ]


def test_a_crlf_changelog_is_read_the_same(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        pep440="1.0.0rc1",
        semver="1.0.0-rc.1",
        heading="## [1.0.0-rc.1] - 2027-01-04\n\n## [1.0.0-rc1] - withdrawn  ",
    )
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_bytes(changelog.read_bytes().replace(b"\n", b"\r\n"))
    assert len(crv.check_release(tmp_path, "v1.0.0-rc.1")) == 1
    assert crv._withdrawn_key("1.0.0-rc.10") != crv._withdrawn_key("1.0.0-rc1")


def test_the_final_release_is_not_blocked_by_its_withdrawn_candidate(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        pep440="1.0.0",
        semver="1.0.0",
        heading="## [1.0.0] - 2027-01-04\n\n## [1.0.0-rc1] - withdrawn",
    )
    assert crv.check_release(tmp_path, "v1.0.0") == []
    assert crv.check_release(tmp_path, "v1.0.0-rc.2") != []  # tree is 1.0.0, not rc.2
    write_tree(
        tmp_path,
        pep440="1.0.0rc2",
        semver="1.0.0-rc.2",
        heading="## [1.0.0-rc.2] - 2027-01-04\n\n## [1.0.0-rc1] - withdrawn",
    )
    assert crv.check_release(tmp_path, "v1.0.0-rc.2") == []


def test_missing_file_fails_closed(tmp_path: Path) -> None:
    write_tree(tmp_path, pep440="1.0.0", semver="1.0.0")
    (tmp_path / "apps" / "cna-web" / "package-lock.json").unlink()
    assert any("cannot be read" in e for e in crv.check_release(tmp_path, "v1.0.0"))


needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@needs_git
def test_ancestry_of_main_is_required(tmp_path: Path) -> None:
    write_tree(tmp_path, pep440="1.0.0", semver="1.0.0")
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "main")
    on_main = git(tmp_path, "rev-parse", "HEAD")
    git(tmp_path, "update-ref", "refs/remotes/origin/main", on_main)
    git(tmp_path, "checkout", "-q", "-b", "side")
    git(tmp_path, "commit", "-q", "--allow-empty", "-m", "side")
    off_main = git(tmp_path, "rev-parse", "HEAD")
    # A pushed tag named like the remote-tracking ref must not shadow it.
    git(tmp_path, "tag", "origin/main", off_main)
    main_ref = "refs/remotes/origin/main"

    errors = crv.check_release(tmp_path, "v1.0.0", off_main, main_ref)
    assert len(errors) == 1 and "not reachable from refs/remotes/origin/main" in errors[0]
    with pytest.raises(crv.ConfigError, match="fully qualified"):
        crv.check_release(tmp_path, "v1.0.0", off_main, "origin/main")
    errors = crv.check_release(tmp_path, "v1.0.0", off_main, "refs/remotes/upstream/main")
    assert len(errors) == 1 and "does not resolve" in errors[0]
    # The files were read from HEAD; they only vouch for the tag if HEAD is it.
    errors = crv.check_release(tmp_path, "v1.0.0", on_main, main_ref)
    assert len(errors) == 1 and "is not the tagged commit" in errors[0]

    git(tmp_path, "checkout", "-q", on_main)
    assert crv.check_release(tmp_path, "v1.0.0", on_main, main_ref) == []


def test_main_exit_codes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_tree(tmp_path, pep440="1.0.0", semver="1.0.0")
    monkeypatch.delenv("RELEASE_TAG", raising=False)
    assert crv.main(["--root", str(tmp_path)]) == 2
    monkeypatch.setenv("RELEASE_TAG", "v1.0.0")
    assert crv.main(["--root", str(tmp_path)]) == 0
    monkeypatch.setenv("RELEASE_TAG", "v1.0.1")
    assert crv.main(["--root", str(tmp_path)]) == 1


def test_tree_version_sources_agree() -> None:
    """PR-time guard: the recorded versions must agree before anyone tags.

    The CHANGELOG heading is only expected at release time, so it is excluded.
    """
    web = json.loads((REPO_ROOT / "apps" / "cna-web" / "package.json").read_text(encoding="utf-8"))
    errors = crv.check_release(REPO_ROOT, f"v{web['version']}")
    assert [e for e in errors if not e.startswith("CHANGELOG.md")] == []


def test_release_workflow_runs_preflight_before_any_credential() -> None:
    workflow = yaml.safe_load(RELEASE_FILE.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    preflight = jobs["preflight"]
    assert preflight["permissions"] == {"contents": "read"}
    checkout = preflight["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["fetch-depth"] == 0
    assert "ref" not in checkout["with"]
    check = next(s for s in preflight["steps"] if "check_release_version.py" in s.get("run", ""))
    assert "--require-ancestor-of refs/remotes/origin/main" in check["run"]
    assert "${{" not in check["run"]
    assert check["env"]["RELEASE_TAG"] == "${{ github.ref_name }}"
    assert check["env"]["RELEASE_SHA"] == "${{ github.sha }}"
    assert "if" not in preflight
    assert [name for name in jobs if name != "preflight"] == ["release"]
    assert jobs["release"]["needs"] == "preflight"
    condition = str(jobs["release"].get("if", ""))
    assert "always()" not in condition and "cancelled()" not in condition
