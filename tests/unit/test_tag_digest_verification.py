"""The tag job must prove every tag it applied resolves to the signed digest (T-722).

`docker buildx imagetools create` exiting 0 says the registry accepted the call. It
does not say the tag now resolves to the digest that was asked for. The appliances
deploy the combined form `<tag>@<digest>`, so a tag pointing elsewhere does not pull
the wrong bytes — the digest still decides that — but it does make the human-readable
half of every deployment reference a lie, and `390-scan-images` re-verifies signatures
against the manifest's digests rather than its tags, so nothing else would notice.

Two layers here, and they prove different things:

* The structural tests read `200-build-images.yml` and assert the verification exists,
  sits after the tagging loop in the same step, covers every component and every tag,
  and exits non-zero on a mismatch. That proves the workflow says the right thing.
* The behavioural tests extract the verification loop and run it under `bash` against a
  fake `docker` and the real `jq`. That proves the shell actually rejects a mismatch.
  They SKIP where `bash` or `jq` is unavailable (notably on a Windows checkout, where
  `/bin/bash` is a stub that cannot execute) — a skip is not a pass, and CI on Linux is
  where this evidence is actually collected.
"""

import os
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "200-build-images.yml"

COMPONENTS = ("cli", "api", "web", "migrator")


def tag_step_script() -> str:
    """The `run:` body of the one step in `tag-images` that applies tags."""
    # PyYAML reads the workflow key `on:` as the boolean True; the jobs key is normal.
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = document["jobs"]["tag-images"]["steps"]
    tagging = [s for s in steps if s.get("id") == "tag"]
    assert len(tagging) == 1, f"expected exactly one step with id 'tag', found {len(tagging)}"
    return tagging[0]["run"]


class TestTheWorkflowDeclaresTheVerification:
    def test_the_tag_step_resolves_every_applied_tag(self):
        script = tag_step_script()
        assert "imagetools inspect" in script, (
            "the tag step applies tags but never reads one back; `imagetools create` "
            "returning 0 is not proof the tag resolves to the signed digest (T-722)"
        )

    def test_the_resolved_digest_is_compared_with_the_recorded_one(self):
        script = tag_step_script()
        assert re.search(r'"\$RESOLVED"\s*!=\s*"\$\{DIGESTS\[\$c\]\}"', script), (
            "no comparison of the resolved digest against DIGESTS[$c] was found; a "
            "verification that does not compare is decoration"
        )

    def test_a_mismatch_fails_the_job(self):
        script = tag_step_script()
        mismatch = script.split('"$RESOLVED" != "${DIGESTS[$c]}"', 1)[1]
        # The branch must exit non-zero before anything else can run.
        body = mismatch.split("fi", 1)[0]
        assert "exit 1" in body, (
            "a resolved digest that does not match the signed one must fail the job, "
            f"but the branch does not exit: {body!r}"
        )

    def test_an_unresolvable_tag_also_fails(self):
        # Silence is the failure mode this guard exists to prevent: a tag that
        # cannot be read must not be treated as a tag that is correct.
        script = tag_step_script()
        assert "could not be resolved after" in script, (
            "no failure path for a tag the job could not resolve; an unreadable tag "
            "must not pass as a verified one"
        )

    def test_the_verification_runs_after_the_tags_are_applied(self):
        script = tag_step_script()
        created = script.rindex("imagetools create")
        inspected = script.index("imagetools inspect")
        assert inspected > created, (
            "the verification reads tags before the last one is written, so the final "
            "tag applied is never checked"
        )

    def test_every_component_and_every_tag_is_covered(self):
        script = tag_step_script()
        verification = script[script.index("imagetools inspect") - 800 :]
        assert "for c in $COMPONENTS" in verification, (
            "the verification does not iterate the components, so some image's tags "
            "are never read back"
        )
        assert "jq -r '.[]' <<< \"${TAGS[$c]}\"" in verification, (
            "the verification does not iterate every tag of a component; the floating "
            "`*-latest` tag is as capable of pointing at the wrong digest as the "
            "immutable one"
        )

    def test_the_components_list_is_still_the_four_images(self):
        # If a fifth image is published the loop above silently stops covering it.
        script = tag_step_script()
        declared = re.search(r'COMPONENTS="([^"]+)"', script)
        assert declared, "COMPONENTS is not declared as a literal list in the tag step"
        assert tuple(declared.group(1).split()) == COMPONENTS


# ── Behavioural: run the loop under bash against a fake registry ──────────────
SIGNED = "sha256:" + "ab" * 32
OTHER = "sha256:" + "cd" * 32

HARNESS = """
set -uo pipefail
PATH="$FAKE_BIN:$PATH"
declare -A DIGESTS=( [cli]="{signed}" )
declare -A TAGS=( [cli]='["docker.io/ns/cna:sha-abcdefg","docker.io/ns/cna:latest"]' )
COMPONENTS="cli"
{loop}
echo "VERIFICATION-PASSED"
"""


def verification_loop() -> str:
    """The verification half of the tag step, from its own comment marker onward."""
    script = tag_step_script()
    marker = 'echo "Verifying every applied tag resolves'
    assert marker in script, "the verification block's marker line has moved"
    return textwrap.dedent(script[script.index(marker) :])


def fake_docker(tmp_path: Path, resolved: str) -> Path:
    """A `docker` that reports every tag as resolving to `resolved`."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "docker"
    script.write_text(
        f'#!/usr/bin/env bash\nprintf \'{{"digest":"{resolved}"}}\\n\'\n',
        encoding="utf-8",
        newline="\n",
    )
    script.chmod(0o755)
    return bin_dir


def run_loop(tmp_path: Path, resolved: str) -> subprocess.CompletedProcess:
    bash = shutil.which("bash")
    missing = bash is None or shutil.which("jq") is None
    # Skipping is a developer convenience on a machine without a usable shell.
    # Under CI it would silently delete the only behavioural evidence this fix
    # has, so there it is a failure instead.
    if missing and not os.environ.get("CI"):
        pytest.skip("bash and jq are required (this is an error under CI)")
    assert not missing, "bash and jq must be available under CI"
    body = HARNESS.format(signed=SIGNED, loop=verification_loop())
    script_path = tmp_path / "harness.sh"
    script_path.write_text(body, encoding="utf-8", newline="\n")
    try:
        return subprocess.run(
            [bash, str(script_path)],
            capture_output=True,
            text=True,
            timeout=60,
            env={**_clean_env(), "FAKE_BIN": str(fake_docker(tmp_path, resolved))},
        )
    except OSError as exc:  # a /bin/bash that cannot execute, as on Windows
        pytest.skip(f"bash is present but not executable here: {exc}")


def _clean_env() -> dict:
    return {k: v for k, v in os.environ.items() if k not in {"FAKE_BIN"}}


class TestTheVerificationLoopActuallyRejects:
    def test_it_passes_when_every_tag_resolves_to_the_signed_digest(self, tmp_path):
        result = run_loop(tmp_path, SIGNED)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "VERIFICATION-PASSED" in result.stdout

    def test_it_fails_when_a_tag_resolves_elsewhere(self, tmp_path):
        result = run_loop(tmp_path, OTHER)
        assert result.returncode != 0, (
            "a tag resolving to a different digest was accepted:\n" + result.stdout + result.stderr
        )
        assert "VERIFICATION-PASSED" not in result.stdout
        assert OTHER in result.stdout + result.stderr
