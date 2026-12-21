"""The cross-repository cosign pin manifest (CORE #257).

`scripts/ci/cosign_pin_manifest.py` records the one `COSIGN_VERSION` all eight
pin sites agree on. These tests gate the core's own two sites against it and
exercise the `--sibling` reader on throwaway git repositories; they cannot, and
do not claim to, prove the appliances' `main` branches match.
"""

from __future__ import annotations

import importlib.util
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


def test_this_repository_agrees_with_the_manifest() -> None:
    assert manifest.verify_local() == []


def test_the_manifest_lists_the_eight_files_claude_md_counts() -> None:
    assert len(manifest.PIN_SITES) == len(set(manifest.PIN_SITES)) == 8
    assert "**eight**" in (REPO_ROOT / "CLAUDE.md").read_text(encoding="utf-8")


def test_the_recorded_release_never_drops_below_the_role_annotation_floor() -> None:
    # 200-build-images.yml: the signed `role` annotation needs cosign >= v3.0.3.
    version = tuple(int(part) for part in re.findall(r"\d+", manifest.COSIGN_RELEASE)[:3])
    assert version >= (3, 0, 3)


def _workflows(tmp_path: Path, pins: dict[str, str]) -> Path:
    workflows = tmp_path / "workflows"
    workflows.mkdir()
    for name, text in pins.items():
        (workflows / name).write_text(text, encoding="utf-8")
    return workflows


def _pin(version: str) -> str:
    return f"env:\n  COSIGN_VERSION: {version}\n"


def test_a_bump_that_skips_the_manifest_is_red(tmp_path: Path) -> None:
    workflows = _workflows(
        tmp_path,
        {
            "200-build-images.yml": _pin("v9.9.9"),
            "390-scan-images.yml": _pin(manifest.COSIGN_RELEASE),
        },
    )
    assert manifest.verify_local(workflows) == [
        f"200-build-images.yml: COSIGN_VERSION is v9.9.9, manifest records {manifest.COSIGN_RELEASE}"
    ]


def test_a_pin_in_a_job_env_and_an_unlisted_pin_are_both_found(tmp_path: Path) -> None:
    workflows = _workflows(
        tmp_path,
        {
            "200-build-images.yml": _pin(manifest.COSIGN_RELEASE)
            + "jobs:\n  x:\n    env:\n      COSIGN_VERSION: v3.0.0\n",
            "390-scan-images.yml": _pin(manifest.COSIGN_RELEASE),
            "999-new.yml": _pin(manifest.COSIGN_RELEASE),
        },
    )
    problems = manifest.verify_local(workflows)
    assert any("999-new.yml" in p and "does not list" in p for p in problems)
    assert any("200-build-images.yml: COSIGN_VERSION is v3.0.0" in p for p in problems)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _appliance(tmp_path: Path, name: str, versions: dict[str, str]) -> Path:
    repo = tmp_path / name
    (repo / ".github" / "workflows").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "remote", "add", "origin", f"https://github.com/saulpatino-cbts/{name}.git")
    for path, version in versions.items():
        (repo / path).write_text(_pin(version), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "x",
    )
    return repo


@pytest.mark.parametrize("appliance", [manifest.AWS, manifest.AZURE])
def test_a_sibling_at_the_recorded_release_passes(tmp_path: Path, appliance: str) -> None:
    sites = {
        path: manifest.COSIGN_RELEASE for repo, path in manifest.PIN_SITES if repo == appliance
    }
    sibling = _appliance(tmp_path, appliance, sites)
    assert manifest.verify_sibling(sibling, ref="main") == []


def test_a_sibling_that_drifted_or_lost_a_file_is_red(tmp_path: Path) -> None:
    sites = {
        path: manifest.COSIGN_RELEASE for repo, path in manifest.PIN_SITES if repo == manifest.AWS
    }
    drifted = ".github/workflows/320-publish-portal.yml"
    sites[drifted] = "v3.0.0"
    sites.pop(".github/workflows/220-fast-redeploy.yml")
    sibling = _appliance(tmp_path, manifest.AWS, sites)

    problems = manifest.verify_sibling(sibling, ref="main")
    assert any(drifted in p and "v3.0.0" in p for p in problems)
    assert any("220-fast-redeploy.yml: not found" in p for p in problems)


def test_a_sibling_that_names_no_appliance_is_refused(tmp_path: Path) -> None:
    sibling = _appliance(tmp_path, manifest.CORE, {})
    assert "refusing to guess" in manifest.verify_sibling(sibling, ref="main")[0]


def test_a_path_that_is_not_a_checkout_is_refused(tmp_path: Path) -> None:
    assert manifest.verify_sibling(tmp_path / "missing") == [
        f"{tmp_path / 'missing'}: no such directory"
    ]
