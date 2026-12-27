"""The published role must be signed, not merely tagged (CORE #207).

All four images are pushed by digest into the one repository `docker.io/<ns>/cna`
(`push-by-digest=true`, no `tags:`), so every role's signed subject name is identical
and only the digest differs; the role tags are applied afterwards by `tag-images`, as
registry metadata. Nothing in the signature therefore said which role a digest is. The
appliances' `verify_image_signature.sh` does check the role, against the reference's tag
prefix, and states that check's limit itself: "a consistency check on the reference, not
cryptographic proof of the role: a tag is metadata the registry holds, not something the
core signed." These tests cover making the role signed material.

The fix signs the role as a cosign annotation (`cosign sign -a role=<role>`), which
`cosign verify -a role=<role>` then requires. `cosign attest` has no `-a` flag, so the
signature is the only carrier; the attestation cannot and does not assert the role.

Three layers here, proving different things:

* Structural tests read `sign_image.sh`, `200-build-images.yml`, `390-scan-images.yml`
  and `verify_published_image.py` and assert the role is passed, validated and
  required. That proves the files say the right thing.
* Behavioural tests extract nothing: they run `sign_image.sh` itself under
  `shell_support.BASH` against a fake `cosign`, a fake `docker` and the real `jq`, and
  read back the argv cosign was called with. That proves the script rejects a bad role
  and actually passes `-a role=<role>` to `cosign sign`.
* Python-level tests drive `verify_published_image.verify` with a fake cosign that
  behaves the way cosign documents (`-a` fails closed on a missing or different
  annotation) and assert the flag is built and the failure propagates.

The behavioural layer needs `jq`, which a Windows checkout usually lacks; it skips
there and fails loudly under CI, where the evidence is actually collected. A skip is
not a pass.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests.unit.shell_support import BASH, assert_bash_available, needs_bash

REPO_ROOT = Path(__file__).resolve().parents[2]
SIGN_SCRIPT = REPO_ROOT / "scripts" / "ci" / "sign_image.sh"
VERIFY_SCRIPT = REPO_ROOT / "scripts" / "ci" / "verify_published_image.py"
BUILD_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "200-build-images.yml"
SCAN_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "390-scan-images.yml"

# The contract with the appliances (CLAUDE.md item 2): these four manifest keys are
# the roles. A fifth image, or a renamed key, must break this list deliberately.
ROLES = ("cli", "api", "web", "migrator")

_spec = importlib.util.spec_from_file_location("verify_published_image_role", VERIFY_SCRIPT)
assert _spec and _spec.loader
verify_published_image = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = verify_published_image
_spec.loader.exec_module(verify_published_image)


def workflow(path: Path) -> dict:
    # PyYAML reads the workflow key `on:` as the boolean True; `jobs` is normal.
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def steps_of(path: Path, job: str) -> list[dict]:
    return workflow(path)["jobs"][job]["steps"]


def step_named(path: Path, job: str, fragment: str) -> dict:
    found = [s for s in steps_of(path, job) if fragment in (s.get("name") or "")]
    assert len(found) == 1, f"expected one step of {job} named like {fragment!r}, got {len(found)}"
    return found[0]


# ── Structural: sign_image.sh ────────────────────────────────────────────────
class TestTheSigningScriptTakesAndSignsARole:
    def test_it_validates_the_role_against_exactly_the_four_images(self):
        script = SIGN_SCRIPT.read_text(encoding="utf-8")
        match = re.search(r'ROLE"\s*=~\s*\^\(([a-z|]+)\)\$', script)
        assert match, "sign_image.sh does not validate its role argument against a closed list"
        assert tuple(match.group(1).split("|")) == ROLES, (
            "the accepted roles have drifted from the manifest keys the appliances read; "
            f"found {match.group(1)!r}"
        )

    def test_the_role_reaches_cosign_sign_as_an_annotation(self):
        script = SIGN_SCRIPT.read_text(encoding="utf-8")
        assert re.search(r'cosign sign --yes -a role="\$ROLE"', script), (
            "cosign sign does not carry `-a role=$ROLE`; without the annotation the "
            "signature still says nothing about which image the digest is (CORE #207)"
        )

    def test_the_role_is_taken_from_the_second_argument(self):
        script = SIGN_SCRIPT.read_text(encoding="utf-8")
        assert 'ROLE="${2:-}"' in script, "the role is not read from the second argument"

    def test_the_digest_reference_check_is_unchanged(self):
        # The role is additional proof, never a replacement for signing by digest.
        script = SIGN_SCRIPT.read_text(encoding="utf-8")
        assert r"^docker\.io/[a-z0-9][a-z0-9._-]*/cna@sha256:[0-9a-f]{64}$" in script

    def test_attest_is_not_given_an_annotation(self):
        # `cosign attest` has no `-a` flag; passing one would fail the whole publish.
        script = SIGN_SCRIPT.read_text(encoding="utf-8")
        invocations = [
            line for line in script.splitlines() if line.strip().startswith("cosign attest")
        ]
        assert len(invocations) == 1, invocations
        assert "-a " not in invocations[0] and "--annotations" not in invocations[0]


# ── Structural: the two workflows ────────────────────────────────────────────
class TestTheWorkflowsPassTheRightRole:
    def test_the_cli_api_matrix_step_passes_the_matrix_key(self):
        step = step_named(BUILD_WORKFLOW, "build-images", "Sign and attest")
        assert step["env"]["ROLE"] == "${{ matrix.key }}", (
            "the matrix leg must sign under its own key, not a literal"
        )
        assert step["run"].strip().endswith('"$ROLE"')
        # Event-free, but the rule the workflow holds itself to: no interpolation
        # into a shell line.
        assert "${{" not in step["run"]

    def test_the_matrix_keys_are_still_cli_and_api(self):
        job = workflow(BUILD_WORKFLOW)["jobs"]["build-images"]
        keys = tuple(leg["key"] for leg in job["strategy"]["matrix"]["include"])
        assert keys == ("cli", "api")

    def test_the_web_job_signs_web_and_migrator_against_the_right_digests(self):
        step = step_named(BUILD_WORKFLOW, "build-web", "Sign and attest")
        calls = [line.strip() for line in step["run"].splitlines() if "sign_image.sh" in line]
        assert len(calls) == 2, f"expected two signing calls in the web job, got {calls}"
        web, migrator = calls
        # The pairing is the thing that can silently invert: a migrator digest signed
        # as `web` would verify under `web` forever and the appliance would deploy the
        # wrong image with a signature that proves the right role.
        assert "DIGEST_WEB" in web and web.endswith(" web"), web
        assert "DIGEST_MIGRATOR" in migrator and migrator.endswith(" migrator"), migrator
        # The call lines name variables, so the inversion can also hide one level
        # up, in the `env:` mapping. `DIGEST_WEB: steps.build_migrator…` would sign
        # the migrator digest as `web`, pass every assertion above, and — because
        # the recording step maps the same way — make the manifest, the tags and
        # the signature all agree on the wrong answer, which 390 could not catch.
        assert step["env"]["DIGEST_WEB"] == "${{ steps.build_web.outputs.digest }}"
        assert step["env"]["DIGEST_MIGRATOR"] == "${{ steps.build_migrator.outputs.digest }}"

    def test_the_recording_step_maps_the_same_digests_as_the_signing_step(self):
        # 390 cross-checks the manifest key against the signed role, so the manifest
        # must be built from the same outputs that were signed.
        sign = step_named(BUILD_WORKFLOW, "build-web", "Sign and attest")
        record = step_named(BUILD_WORKFLOW, "build-web", "Record Web and Migrator digests")
        for key in ("DIGEST_WEB", "DIGEST_MIGRATOR"):
            assert sign["env"][key] == record["env"][key], key

    def test_every_signing_call_in_the_build_workflow_passes_a_role(self):
        # Every `run:` body of every job, so a fifth image added later cannot sign
        # without a role: sign_image.sh would exit 1 and the publish would fail.
        calls = [
            line.strip()
            for job in workflow(BUILD_WORKFLOW)["jobs"].values()
            for step in job.get("steps", [])
            for line in str(step.get("run", "")).splitlines()
            if "scripts/ci/sign_image.sh" in line
        ]
        assert len(calls) == 3, f"expected three signing calls, found {calls}"
        allowed = "|".join(ROLES)
        for call in calls:
            assert re.search(rf'("\$ROLE"|\b({allowed}))$', call), (
                f"a signing call passes no role, so it would exit 1: {call!r}"
            )

    def test_the_scan_workflow_requires_the_manifest_key_as_the_role(self):
        step = step_named(SCAN_WORKFLOW, "scan", "Verify signature")
        assert (
            'verify_published_image.py "$IMAGE_REF" "$IMAGE_KEY" "$IMAGE_COMMIT"' in step["run"]
        ), (
            "390 must re-verify with the role the manifest lists the digest under and "
            "the manifest commit; verifying without them leaves the gap open on the "
            "detection side too"
        )
        scan = workflow(SCAN_WORKFLOW)["jobs"]
        assert scan["scan"]["env"]["IMAGE_KEY"] == "${{ matrix.key }}"
        assert scan["scan"]["env"]["IMAGE_COMMIT"] == "${{ needs.targets.outputs.commit }}"
        assert scan["targets"]["outputs"]["commit"] == "${{ steps.resolve.outputs.commit }}"

    def test_the_signing_script_signs_the_build_commit(self):
        script = SIGN_SCRIPT.read_text(encoding="utf-8")
        assert re.search(r'cosign sign --yes -a role="\$ROLE" -a commit="\$COMMIT"', script)
        assert 'COMMIT="$GITHUB_SHA"' in script


# ── Structural: the verifier ─────────────────────────────────────────────────
class TestTheVerifierRequiresTheRole:
    def test_the_accepted_roles_match_the_signing_script(self):
        assert verify_published_image.ROLES == ROLES

    @pytest.mark.parametrize("path", [BUILD_WORKFLOW, SCAN_WORKFLOW])
    def test_the_cosign_pin_stays_above_the_annotation_fix(self, path: Path):
        # cosign 3.0 made the new Sigstore bundle format the default and v3.0.3
        # shipped "Fix signing/verifying annotations for new bundle". Below that,
        # `-a` can misbehave under the default format — and a `verify` that ignores
        # `-a` leaves 390 green while proving nothing. The eight-pin contract
        # (CLAUDE.md item 5) records no lower bound, so this is it for this file.
        pinned = workflow(path)["env"]["COSIGN_VERSION"]
        parts = tuple(int(n) for n in pinned.lstrip("v").split("."))
        assert parts >= (3, 0, 3), (
            f"{path.name} pins cosign {pinned}, below the v3.0.3 annotation fix the "
            "signed role (CORE #207) depends on"
        )


# ── Behavioural: run sign_image.sh for real ──────────────────────────────────
DIGEST_REF = "docker.io/acme-org/cna@sha256:" + "ab" * 32
RUN_ID = "4242"
SERVER = "https://github.com"
REPOSITORY = "acme/core"
BUILDER_ID = f"{SERVER}/{REPOSITORY}/actions/runs/{RUN_ID}/attempts/1"
COMMIT = "a1" * 20  # a low-entropy 40-hex stand-in, so it is not a secret-scanner finding

FAKE_COSIGN = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$ARGV_LOG"
exit 0
"""

FAKE_DOCKER = """#!/usr/bin/env bash
printf '%s\\n' '{json}'
"""


def fake_bin(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    provenance = json.dumps({"SLSA": {"builder": {"id": BUILDER_ID}}})
    for name, body in (
        ("cosign", FAKE_COSIGN),
        ("docker", FAKE_DOCKER.format(json=provenance)),
    ):
        target = bin_dir / name
        target.write_text(body, encoding="utf-8", newline="\n")
        target.chmod(0o755)
    return bin_dir


def run_sign(
    tmp_path: Path, *args: str, env: dict[str, str] | None = None
) -> tuple[subprocess.CompletedProcess, list[str]]:
    bash = assert_bash_available()
    if shutil.which("jq") is None:
        # jq is absent on a typical Windows checkout. Under CI it is present, and a
        # skip there would delete the only behavioural evidence this fix has.
        if os.environ.get("CI"):
            pytest.fail("jq must be available under CI")
        pytest.skip("jq is required (this is an error under CI)")
    log = tmp_path / "argv.log"
    log.write_text("", encoding="utf-8", newline="\n")
    run_env = {
        **{k: v for k, v in os.environ.items() if k not in {"ARGV_LOG"}},
        "PATH": f"{fake_bin(tmp_path)}{os.pathsep}{os.environ.get('PATH', '')}",
        "ARGV_LOG": str(log),
        "GITHUB_SERVER_URL": SERVER,
        "GITHUB_REPOSITORY": REPOSITORY,
        "GITHUB_RUN_ID": RUN_ID,
        "GITHUB_SHA": COMMIT,
        **(env or {}),
    }
    result = subprocess.run(
        [bash, str(SIGN_SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=120,
        env=run_env,
        cwd=str(REPO_ROOT),
    )
    return result, log.read_text(encoding="utf-8").splitlines()


@needs_bash
class TestSignImageActuallyEnforcesTheRole:
    def test_it_signs_with_the_role_annotation(self, tmp_path):
        result, argv = run_sign(tmp_path, DIGEST_REF, "api")

        assert result.returncode == 0, result.stdout + result.stderr
        sign_calls = [line for line in argv if line.startswith("sign ")]
        assert sign_calls == [f"sign --yes -a role=api -a commit={COMMIT} {DIGEST_REF}"], argv

    def test_the_attestation_carries_no_annotation(self, tmp_path):
        _, argv = run_sign(tmp_path, DIGEST_REF, "web")

        attest = [line for line in argv if line.startswith("attest ")]
        assert len(attest) == 1, argv
        assert "-a " not in attest[0] and "role=" not in attest[0], attest[0]

    def test_it_refuses_to_sign_with_no_role(self, tmp_path):
        result, argv = run_sign(tmp_path, DIGEST_REF)

        assert result.returncode != 0, result.stdout + result.stderr
        assert argv == [], f"cosign ran before the role was validated: {argv}"
        assert "cli, api, web or migrator" in result.stdout + result.stderr

    @pytest.mark.parametrize("role", ["", "CLI", "clie", "cli ", "api;web", "cli|api", "*"])
    def test_it_refuses_a_role_that_is_not_one_of_the_four(self, tmp_path, role):
        result, argv = run_sign(tmp_path, DIGEST_REF, role)

        assert result.returncode != 0, (
            f"role {role!r} was accepted; a signature no appliance can match "
            "would be published:\n" + result.stdout + result.stderr
        )
        assert argv == [], f"cosign ran for an invalid role: {argv}"

    def test_a_bad_digest_still_fails_before_the_role_is_read(self, tmp_path):
        result, argv = run_sign(tmp_path, "docker.io/acme-org/cna:latest", "cli")

        assert result.returncode != 0
        assert argv == []

    @pytest.mark.parametrize("role", ROLES)
    def test_each_published_role_is_accepted(self, tmp_path, role):
        result, argv = run_sign(tmp_path, DIGEST_REF, role)

        assert result.returncode == 0, result.stdout + result.stderr
        assert f"sign --yes -a role={role} -a commit={COMMIT} {DIGEST_REF}" in argv

    @pytest.mark.parametrize(
        "commit",
        ["", "abc1234", COMMIT.upper(), COMMIT + "0", f" {COMMIT}", "g" * 40],
        ids=["empty", "short", "uppercase", "41-hex", "padded", "not-hex"],
    )
    def test_it_refuses_to_sign_a_commit_that_is_not_a_full_sha(self, tmp_path, commit):
        # CORE #361: the commit is signed material; a malformed one would publish a
        # signature that no appliance's `-a commit=<sha>` can ever match.
        result, argv = run_sign(tmp_path, DIGEST_REF, "api", env={"GITHUB_SHA": commit})

        assert result.returncode != 0, result.stdout + result.stderr
        assert argv == [], f"cosign ran with commit {commit!r}: {argv}"


# ── Behavioural: the verifier builds and depends on the flag ─────────────────
IDENTITY = "https://github.com/acme/core/.github/workflows/200-build-images.yml@refs/heads/main"
ISSUER = "https://token.actions.githubusercontent.com"
PREFIX = "https://github.com/acme/core/actions/runs/"


class AnnotationAwareCosign:
    """A cosign that, like the real one, fails closed on `-a` it cannot satisfy.

    Documented behaviour (https://docs.sigstore.dev/cosign/verifying/verify/,
    re-verified 2026-12-12): "every specified key-value pair must exist and match in
    the verified payload". The pinned cosign (v3.1.6, pkg/cosign/verifiers.go) fails
    with `missing or incorrect annotation`, which this fake prints; the documentation
    quotes `invalid or missing annotation in claim`. `signed_role=None` stands for a
    digest published before CORE #207, which carries no annotation at all.
    """

    def __init__(
        self, signed_role: str | None, *, fail_all: bool = False, signed_commit: str | None = None
    ):
        self.signed_role = signed_role
        self.signed_commit = signed_commit
        self.fail_all = fail_all
        self.calls: list[list[str]] = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(list(cmd))
        if self.fail_all:
            return subprocess.CompletedProcess(cmd, 1, "", "error: no matching signatures")
        wanted = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-a"]
        signed = {f"role={self.signed_role}", f"commit={self.signed_commit}"}
        for pair in wanted:
            if pair not in signed:
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    "",
                    "error: no matching signatures:\nmissing or incorrect annotation",
                )
        if cmd[1] == "verify":
            payload = [{"critical": {"image": {"docker-manifest-digest": "sha256:" + "ab" * 32}}}]
            return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")
        statement = {
            "predicateType": "https://slsa.dev/provenance/v0.2",
            "subject": [{"digest": {"sha256": "ab" * 32}}],
            "predicate": {"builder": {"id": PREFIX + "42/attempts/1"}},
        }
        return subprocess.CompletedProcess(cmd, 0, json.dumps(statement) + "\n", "")


def run_verify(signed_role: str | None, asked_role: str) -> tuple[object, AnnotationAwareCosign]:
    fake = AnnotationAwareCosign(signed_role)
    try:
        return verify_published_image.verify(
            DIGEST_REF, asked_role, IDENTITY, ISSUER, PREFIX, runner=fake
        ), fake
    except verify_published_image.VerifyError as exc:
        return exc, fake


class TestTheVerifierFailsClosedOnTheRole:
    def test_the_role_is_passed_to_cosign_verify(self):
        _, fake = run_verify("api", "api")
        verify_call = fake.calls[0]

        assert verify_call[verify_call.index("-a") + 1] == "role=api"

    def test_verify_attestation_is_not_given_the_role(self):
        # `cosign attest` cannot annotate, so demanding it of the attestation would
        # fail every image. The attestation proves the builder, not the role.
        _, fake = run_verify("api", "api")

        attest_call = next(c for c in fake.calls if c[1] == "verify-attestation")
        assert "-a" not in attest_call

    def test_a_digest_signed_as_another_role_is_rejected(self):
        outcome, _ = run_verify("web", "cli")

        assert isinstance(outcome, verify_published_image.VerifyError), (
            "a web digest verified as `cli` — the exact gap CORE #207 closes"
        )
        assert "missing or incorrect annotation" in str(outcome)

    def test_a_digest_published_before_the_change_is_rejected(self):
        outcome, _ = run_verify(None, "cli")

        assert isinstance(outcome, verify_published_image.VerifyError)

    def test_a_role_failure_is_reported_as_a_role_failure(self):
        # cosign_with_either_timestamp retries under both signing-time policies, so
        # its own message blames the timestamp. For the two expected causes here —
        # a pre-#207 digest and a real transposition — that would point an operator
        # at Rekor. The cause must be named.
        outcome, fake = run_verify("web", "cli")

        assert "not as role 'cli'" in str(outcome), outcome
        assert "published before CORE #207" in str(outcome)
        # Attribution costs one extra call, and only on the failure path.
        assert any("-a" not in call for call in fake.calls), fake.calls

    def test_a_signature_from_another_identity_is_not_blamed_on_the_role(self):
        # When the unannotated verify fails too, the original failure stands: the
        # digest is not ours, which is a different and more serious finding.
        fake = AnnotationAwareCosign("cli", fail_all=True)

        with pytest.raises(verify_published_image.VerifyError) as error:
            verify_published_image.verify(DIGEST_REF, "cli", IDENTITY, ISSUER, PREFIX, runner=fake)

        assert "not as role" not in str(error.value), error.value

    @pytest.mark.parametrize("role", ROLES)
    def test_a_correctly_signed_digest_passes_for_each_role(self, role):
        outcome, _ = run_verify(role, role)

        assert outcome == PREFIX + "42/attempts/1", outcome

    @pytest.mark.parametrize("role", ["", "CLI", "latest", "cli api"])
    def test_an_unknown_role_is_a_usage_error_before_cosign_runs(self, role):
        fake = AnnotationAwareCosign(role)

        with pytest.raises(verify_published_image.UsageError):
            verify_published_image.verify(DIGEST_REF, role, IDENTITY, ISSUER, PREFIX, runner=fake)

        assert fake.calls == []


def annotations(role, commit):
    return {"role": role} if commit is None else {"role": role, "commit": commit}


class TestTheVerifierFailsClosedOnTheCommit:
    """CORE #361: `-a commit=<sha>` binds the digest to the commit its tag names."""

    OTHER = "f" * 40

    def run(self, signed_commit, asked_commit, role="api"):
        fake = AnnotationAwareCosign(role, signed_commit=signed_commit)
        try:
            return verify_published_image.verify_annotated(
                DIGEST_REF, annotations(role, asked_commit), (IDENTITY, ISSUER, PREFIX), fake
            ), fake
        except verify_published_image.VerifyError as exc:
            return exc, fake

    def test_a_digest_signed_for_the_commit_passes_and_cosign_is_asked_for_it(self):
        outcome, fake = self.run(COMMIT, COMMIT)

        assert outcome == PREFIX + "42/attempts/1", outcome
        pairs = [fake.calls[0][i + 1] for i, a in enumerate(fake.calls[0]) if a == "-a"]
        assert pairs == ["role=api", f"commit={COMMIT}"]
        attest_call = next(c for c in fake.calls if c[1] == "verify-attestation")
        assert "-a" not in attest_call

    def test_a_digest_built_from_another_commit_is_rejected_as_a_commit_failure(self):
        outcome, _ = self.run(self.OTHER, COMMIT)

        assert isinstance(outcome, verify_published_image.VerifyError)
        assert f"not for commit {COMMIT}" in str(outcome), outcome
        assert "published before CORE #361" in str(outcome)

    def test_a_digest_published_before_the_change_is_rejected(self):
        outcome, _ = self.run(None, COMMIT)

        assert isinstance(outcome, verify_published_image.VerifyError)
        assert "not for commit" in str(outcome)

    def test_a_wrong_role_is_still_blamed_on_the_role(self):
        fake = AnnotationAwareCosign("web", signed_commit=COMMIT)
        with pytest.raises(verify_published_image.VerifyError) as error:
            verify_published_image.verify_annotated(
                DIGEST_REF, annotations("cli", COMMIT), (IDENTITY, ISSUER, PREFIX), fake
            )

        assert "not as role 'cli'" in str(error.value)

    def test_a_role_cannot_smuggle_a_commit_pair(self):
        fake = AnnotationAwareCosign("api", signed_commit=COMMIT)

        with pytest.raises(verify_published_image.UsageError):
            verify_published_image.verify_annotated(
                DIGEST_REF, {"role": f"api,commit={COMMIT}"}, (IDENTITY, ISSUER, PREFIX), fake
            )

        assert fake.calls == []

    def test_unknown_keys_are_a_usage_error(self):
        with pytest.raises(verify_published_image.UsageError):
            verify_published_image.verify_annotated(
                DIGEST_REF, {"role": "api", "branch": "main"}, (IDENTITY, ISSUER, PREFIX)
            )

    def test_annotations_are_signed_in_a_fixed_order(self):
        fake = AnnotationAwareCosign("api", signed_commit=COMMIT)

        verify_published_image.verify_annotated(
            DIGEST_REF, {"commit": COMMIT, "role": "api"}, (IDENTITY, ISSUER, PREFIX), fake
        )

        pairs = [fake.calls[0][i + 1] for i, a in enumerate(fake.calls[0]) if a == "-a"]
        assert pairs == ["role=api", f"commit={COMMIT}"]

    def test_a_role_only_failure_does_not_mention_the_commit(self):
        outcome, _ = run_verify("web", "cli")

        assert "commit" not in str(outcome).split("cosign said:")[0], outcome

    def test_a_failed_role_only_retry_is_not_read_as_a_role_mismatch(self):
        # The digest is signed as the right role for another commit, but the role-only
        # retry fails for an unrelated reason (a timeout or registry error).
        fake = AnnotationAwareCosign("api", signed_commit=self.OTHER)
        real_call = fake.__call__

        def flaky(cmd, **kwargs):
            pairs = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-a"]
            if pairs == ["role=api"]:
                fake.calls.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 1, "", "error: registry timeout")
            return real_call(cmd, **kwargs)

        with pytest.raises(verify_published_image.VerifyError) as error:
            verify_published_image.verify_annotated(
                DIGEST_REF, annotations("api", COMMIT), (IDENTITY, ISSUER, PREFIX), flaky
            )

        message = str(error.value)
        assert "not as role" not in message, message
        assert "role-only verification failed too" in message
        assert "registry timeout" in message and "missing or incorrect annotation" in message

    def test_without_a_commit_no_commit_annotation_is_demanded(self):
        outcome, fake = self.run(None, None)

        assert outcome == PREFIX + "42/attempts/1", outcome
        assert not any(a.startswith("commit=") for a in fake.calls[0])

    @pytest.mark.parametrize("commit", ["", "abc1234", COMMIT.upper(), COMMIT + "0", "g" * 40])
    def test_a_malformed_commit_is_a_usage_error_before_cosign_runs(self, commit):
        fake = AnnotationAwareCosign("api", signed_commit=commit)

        with pytest.raises(verify_published_image.UsageError):
            verify_published_image.verify_annotated(
                DIGEST_REF, annotations("api", commit), (IDENTITY, ISSUER, PREFIX), fake
            )

        assert fake.calls == []


@pytest.mark.parametrize(
    ("message", "mismatch"),
    [
        ("error: no matching signatures:\nmissing or incorrect annotation", True),
        ("error: no matching claims:\ninvalid or missing annotation in claim", True),
        ("error: GET https://index.docker.io/v2/: context deadline exceeded", False),
    ],
    ids=["pinned-v3.1.6", "documented", "registry-timeout"],
)
def test_only_cosigns_annotation_errors_confirm_a_mismatch(message, mismatch):
    assert bool(verify_published_image.ANNOTATION_MISMATCH.search(message)) is mismatch


def test_the_shell_used_here_is_a_real_one():
    # Guards the trap shell_support.py documents: a bare `bash` on Windows is a WSL
    # launcher that exits non-zero without running anything, which would make every
    # fail-closed test above pass vacuously.
    if os.environ.get("CI"):
        assert BASH is not None, "CI must have a usable bash"
