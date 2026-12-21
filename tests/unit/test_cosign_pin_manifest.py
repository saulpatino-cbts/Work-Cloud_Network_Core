"""The cross-repository cosign pin manifest (CORE #257).

`scripts/ci/cosign_pin_manifest.py` records the one `COSIGN_VERSION` all eight
pin sites agree on. These tests gate the core's own workflows against it and
exercise the `--sibling` reader on throwaway git repositories; they cannot, and
do not claim to, prove the appliances' `main` branches match.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

_spec = importlib.util.spec_from_file_location(
    "cosign_pin_manifest", REPO_ROOT / "scripts" / "ci" / "cosign_pin_manifest.py"
)
assert _spec and _spec.loader
manifest = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = manifest
_spec.loader.exec_module(manifest)

RELEASE = manifest.COSIGN_RELEASE


def test_this_repository_agrees_with_the_manifest() -> None:
    assert manifest.verify_local() == []


def test_the_manifest_lists_the_eight_files_claude_md_counts() -> None:
    assert len(manifest.PIN_SITES) == len(set(manifest.PIN_SITES)) == 8
    contract = (REPO_ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    assert re.search(r"pinned in \*\*eight\*\* workflow files", contract)
    assert "scripts/ci/cosign_pin_manifest.py" in contract


def test_the_recorded_release_never_drops_below_the_role_annotation_floor() -> None:
    # 200-build-images.yml: the signed `role` annotation needs cosign >= v3.0.3.
    version = tuple(int(part) for part in re.findall(r"\d+", RELEASE)[:3])
    assert version >= (3, 0, 3)


def _pin(version: str) -> str:
    return f"env:\n  COSIGN_VERSION: {version}\n"


def _workflows(tmp_path: Path, files: dict[str, str]) -> Path:
    workflows = tmp_path / "workflows"
    workflows.mkdir()
    for name, text in files.items():
        (workflows / name).write_text(text, encoding="utf-8")
    return workflows


def _core(**extra: str) -> dict[str, str]:
    return {"200-build-images.yml": _pin(RELEASE), "390-scan-images.yml": _pin(RELEASE), **extra}


def test_a_bump_that_skips_the_manifest_is_red(tmp_path: Path) -> None:
    workflows = _workflows(tmp_path, _core(**{"200-build-images.yml": _pin("v9.9.9")}))
    assert manifest.verify_local(workflows) == [
        f"200-build-images.yml: COSIGN_VERSION is v9.9.9, manifest records {RELEASE}"
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("jobs:\n  x:\n    env:\n      COSIGN_VERSION: v3.0.0\n", "COSIGN_VERSION is v3.0.0"),
        ("jobs:\n  x:\n    env: { COSIGN_VERSION: v3.0.0 }\n", "COSIGN_VERSION is v3.0.0"),
        ("jobs:\n  x:\n    env:\n      COSIGN_VERSION : 'v3.0.0'\n", "COSIGN_VERSION is v3.0.0"),
        (
            "jobs:\n  x:\n    steps:\n      - uses: sigstore/cosign-installer@x\n"
            "        with:\n          cosign-release: v3.0.0\n",
            "cosign-release is 'v3.0.0'",
        ),
    ],
    ids=["job-env", "flow-mapping", "quoted-spaced", "literal-installer-input"],
)
def test_a_drifted_pin_in_any_yaml_form_is_red(tmp_path: Path, text: str, expected: str) -> None:
    workflows = _workflows(tmp_path, _core(**{"200-build-images.yml": _pin(RELEASE) + text}))
    problems = manifest.verify_local(workflows)
    assert any(p.startswith("200-build-images.yml: ") and expected in p for p in problems), problems


@pytest.mark.parametrize("name", ["999-new.yml", "999-new.yaml"])
def test_an_unlisted_pin_is_red(tmp_path: Path, name: str) -> None:
    workflows = _workflows(tmp_path, _core(**{name: _pin(RELEASE)}))
    assert manifest.verify_local(workflows) == [
        f"{name}: carries a COSIGN_VERSION pin that PIN_SITES does not list"
    ]


def test_an_installer_without_the_pinned_input_is_red(tmp_path: Path) -> None:
    step = "jobs:\n  x:\n    steps:\n      - uses: sigstore/cosign-installer@abc\n"
    workflows = _workflows(tmp_path, _core(**{"200-build-images.yml": _pin(RELEASE) + step}))
    problems = manifest.verify_local(workflows)
    assert problems == [
        "200-build-images.yml: sigstore/cosign-installer@abc has no cosign-release input, "
        "so it installs its own default"
    ]


def test_a_duplicate_key_cannot_hide_a_drifted_pin(tmp_path: Path) -> None:
    text = "env:\n  COSIGN_VERSION: v2.0.0\n  COSIGN_VERSION: " + RELEASE + "\n"
    workflows = _workflows(tmp_path, _core(**{"200-build-images.yml": text}))
    problems = manifest.verify_local(workflows)
    assert any("duplicate key 'COSIGN_VERSION'" in p for p in problems), problems


def _git(repo: Path, *args: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)


def _appliance(tmp_path: Path, origin: str, files: dict[str, str]) -> Path:
    repo = tmp_path / "checkout"
    (repo / ".github" / "workflows").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "remote", "add", "origin", origin)
    for path, text in files.items():
        (repo / path).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(
        repo,
        *("-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"),
        *("commit", "-q", "--allow-empty", "-m", "x"),
    )
    return repo


def _url(repo: str) -> str:
    return f"https://github.com/{manifest.OWNER}/{repo}.git"


def _sites(repo: str) -> dict[str, str]:
    return {path: _pin(RELEASE) for site, path in manifest.PIN_SITES if site == repo}


@pytest.mark.parametrize("appliance", [manifest.AWS, manifest.AZURE])
def test_a_sibling_at_the_recorded_release_passes(tmp_path: Path, appliance: str) -> None:
    sibling = _appliance(tmp_path, _url(appliance), _sites(appliance))
    problems, revision = manifest.verify_sibling(sibling, ref="main")
    assert problems == []
    assert revision.startswith(f"{appliance} main = ")


def test_a_sibling_that_drifted_lost_a_file_or_gained_a_pin_is_red(tmp_path: Path) -> None:
    files = _sites(manifest.AWS)
    drifted = ".github/workflows/320-publish-portal.yml"
    files[drifted] = _pin("v3.0.0")
    files.pop(".github/workflows/220-fast-redeploy.yml")
    files[".github/workflows/230-new.yml"] = _pin("v2.0.0")
    sibling = _appliance(tmp_path, _url(manifest.AWS), files)

    problems, _ = manifest.verify_sibling(sibling, ref="main")
    assert any(drifted in p and "v3.0.0" in p for p in problems)
    assert any("220-fast-redeploy.yml: not found" in p for p in problems)
    assert any("230-new.yml" in p and "does not list" in p for p in problems)


@pytest.mark.parametrize(
    "origin",
    [
        f"https://github.com/someone-else/{manifest.AWS}.git",
        f"https://github.com/{manifest.OWNER}/{manifest.CORE}.git",
        f"https://github.com/{manifest.OWNER}/{manifest.AWS}-fork.git",
    ],
)
def test_a_sibling_whose_origin_is_not_exactly_an_appliance_is_refused(
    tmp_path: Path, origin: str
) -> None:
    sibling = _appliance(tmp_path, origin, _sites(manifest.AWS))
    problems, _ = manifest.verify_sibling(sibling, ref="main")
    assert len(problems) == 1 and "refusing" in problems[0]


def test_ssh_origins_are_recognised() -> None:
    assert manifest.sibling_repository(f"git@github.com:{manifest.OWNER}/{manifest.AZURE}.git") == (
        manifest.AZURE
    )


def test_a_ref_that_does_not_resolve_is_one_clear_failure(tmp_path: Path) -> None:
    sibling = _appliance(tmp_path, _url(manifest.AWS), _sites(manifest.AWS))
    problems, _ = manifest.verify_sibling(sibling, ref="nope")
    assert problems == [f"{sibling}: ref 'nope' does not resolve to a commit"]


def test_a_sibling_without_workflows_is_reported_not_raised(tmp_path: Path) -> None:
    sibling = _appliance(tmp_path, _url(manifest.AZURE), {})
    problems, _ = manifest.verify_sibling(sibling, ref="main")
    assert problems == [f"{manifest.AZURE}: no .github/workflows at main"]


def test_a_path_that_is_not_a_checkout_is_refused(tmp_path: Path) -> None:
    missing = tmp_path / "missing"
    assert manifest.verify_sibling(missing) == ([f"{missing}: no such directory"], "")
    plain = tmp_path / "plain"
    plain.mkdir()
    problems, _ = manifest.verify_sibling(plain)
    assert "not a git repository" in problems[0]
