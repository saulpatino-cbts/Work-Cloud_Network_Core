"""Tests for scripts/ci/promote_release_image.sh and its wiring in workflow 310.

310 used to build a second image for the release. That build targeted linux/arm64, which
the amd64-only draw.io package can never satisfy, and it would have published an unsigned
digest over `latest`. It now tags the digest 200 signed. `docker` is stubbed here: each case
sets what the registry answers.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "ci" / "promote_release_image.sh"
RELEASE_FILE = REPO_ROOT / ".github" / "workflows" / "310-release-version.yml"

REPOSITORY = "docker.io/example/cna"
COMMIT = "1234567" + "0" * 33
DIGEST = "sha256:" + "a" * 64
OTHER_DIGEST = "sha256:" + "b" * 64
SOURCE = f"{REPOSITORY}:sha-1234567"
RELEASE = f"{REPOSITORY}:1.0.0"

STUB = """#!/usr/bin/env bash
set -euo pipefail
echo "$*" >> "$STUB_DIR/calls"
[ "$1 $2" = "buildx imagetools" ] || exit 64
key=$(printf '%s' "${@: -1}" | tr '/:@' '___')
case "$3" in
  create) [ ! -e "$STUB_DIR/create_fails" ] ;;
  inspect)
    case "$5" in
      *Manifest*) cat "$STUB_DIR/manifest_$key" ;;
      *Image*) cat "$STUB_DIR/image_$key" ;;
    esac ;;
esac
"""

pytestmark = pytest.mark.skipif(
    not (shutil.which("bash") and shutil.which("jq")), reason="needs bash and jq"
)


def config(revision: str | None) -> dict:
    labels = {} if revision is None else {"org.opencontainers.image.revision": revision}
    return {"architecture": "amd64", "os": "linux", "config": {"Labels": labels}}


class Registry:
    def __init__(self, root: Path) -> None:
        self.root = root
        (root / "docker").write_text(STUB, encoding="utf-8")
        (root / "docker").chmod(0o755)

    def _write(self, kind: str, reference: str, answer: object) -> None:
        key = reference.translate(str.maketrans("/:@", "___"))
        (self.root / f"{kind}_{key}").write_text(json.dumps(answer), encoding="utf-8")

    def tag(self, reference: str, digest: str) -> None:
        self._write("manifest", reference, {"digest": digest})

    def image(self, digest: str, answer: object) -> None:
        self._write("image", f"{REPOSITORY}@{digest}", answer)

    @property
    def created(self) -> list[str]:
        calls = self.root / "calls"
        lines = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
        return [line for line in lines if " create " in line]

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "PATH": f"{self.root}{os.pathsep}{os.environ['PATH']}",
            "STUB_DIR": str(self.root),
            "PROMOTE_RETRY_DELAY": "0",
            "GITHUB_OUTPUT": str(self.root / "output"),
        }
        return subprocess.run(
            ["bash", str(SCRIPT), *(args or (REPOSITORY, COMMIT, "1.0.0"))],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )


@pytest.fixture
def registry(tmp_path: Path) -> Registry:
    registry = Registry(tmp_path)
    registry.tag(SOURCE, DIGEST)
    registry.tag(RELEASE, DIGEST)
    registry.image(DIGEST, config(COMMIT))
    return registry


@pytest.mark.parametrize("multi_platform", [False, True])
def test_the_signed_digest_gets_the_release_tag(registry: Registry, multi_platform: bool) -> None:
    if multi_platform:
        registry.image(DIGEST, {"linux/amd64": config(COMMIT), "linux/arm64": config(COMMIT)})
    result = registry.run()
    assert result.returncode == 0, result.stderr
    assert registry.created == [f"buildx imagetools create -t {RELEASE} {REPOSITORY}@{DIGEST}"]
    assert (registry.root / "output").read_text(encoding="utf-8") == f"digest={DIGEST}\n"


def test_a_missing_source_image_is_refused(registry: Registry) -> None:
    next(registry.root.glob("manifest_*sha-1234567")).unlink()
    result = registry.run()
    assert result.returncode == 1
    assert "200-build-images publishes it" in result.stderr
    assert registry.created == []


@pytest.mark.parametrize(
    "answer",
    [
        config("f" * 40),
        config(None),
        {"linux/amd64": config(COMMIT), "linux/arm64": config("f" * 40)},
    ],
)
def test_an_image_of_another_commit_is_refused(registry: Registry, answer: dict) -> None:
    registry.image(DIGEST, answer)
    result = registry.run()
    assert result.returncode == 1
    assert "not from the released commit" in result.stderr
    assert registry.created == []


def test_a_release_tag_on_another_digest_fails(registry: Registry) -> None:
    registry.tag(RELEASE, OTHER_DIGEST)
    result = registry.run()
    assert result.returncode == 1
    assert "not to the signed digest" in result.stderr
    assert not (registry.root / "output").exists()


def test_a_failed_tag_write_fails(registry: Registry) -> None:
    (registry.root / "create_fails").touch()
    assert registry.run().returncode != 0
    assert not (registry.root / "output").exists()


@pytest.mark.parametrize(
    "args",
    [
        (REPOSITORY, "1234567", "1.0.0"),
        (REPOSITORY, COMMIT, "v1.0.0"),
        (REPOSITORY, COMMIT, "latest"),
        (REPOSITORY, COMMIT),
    ],
)
def test_bad_arguments_are_refused(registry: Registry, args: tuple[str, ...]) -> None:
    assert registry.run(*args).returncode == 2
    assert registry.created == []


def test_the_release_workflow_promotes_and_never_builds() -> None:
    steps = yaml.safe_load(RELEASE_FILE.read_text(encoding="utf-8"))["jobs"]["release"]["steps"]
    assert not any("build-push-action" in step.get("uses", "") for step in steps)
    assert not any("buildx build" in step.get("run", "") for step in steps)
    names = [step.get("id") or step.get("uses", "").split("@")[0] for step in steps]
    promote = steps[names.index("promote")]
    assert "scripts/ci/promote_release_image.sh" in promote["run"]
    assert "${{" not in promote["run"]
    assert promote["env"]["RELEASE_SHA"] == "${{ github.sha }}"
    # The GitHub Release is created only after the tag has been verified.
    assert names.index("docker/login-action") < names.index("promote")
    assert names.index("promote") < names.index("softprops/action-gh-release")


def test_no_job_logs_in_globally_before_setting_up_buildx() -> None:
    """The first tag-triggered run of the promotion failed here.

    `setup-buildx-action` pulls the public `moby/buildkit` image with the global Docker
    credential, and the keyless token may read only our own repository.
    """
    checked = 0
    for path in sorted(RELEASE_FILE.parent.glob("*.yml")):
        for job in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].values():
            logged_in = False
            for step in job.get("steps", []):
                action = step.get("uses", "").split("@")[0]
                if action == "docker/login-action" and "scope" not in step.get("with", {}):
                    logged_in = True
                elif action == "docker/setup-buildx-action":
                    checked += 1
                    assert not logged_in, f"{path.name}: log in after setting up Buildx"
    assert checked
