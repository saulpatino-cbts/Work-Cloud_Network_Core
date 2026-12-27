#!/usr/bin/env python3
"""Verify that a published image digest is signed and attested by the expected identity.

390 runs this against every digest it scans, with the cosign release pinned in the
workflow (COSIGN_VERSION). A pass proves exactly this, using that cosign release:

    1. `cosign verify` finds a keyless signature on the digest whose certificate
       carries exactly IMAGE_SIGNING_IDENTITY and SIGSTORE_OIDC_ISSUER, the signed
       payload names the digest being checked, and the signed payload carries the
       annotation `role=<role>` for the role this digest is listed under in the
       build manifest (CORE #207) and, when a commit is given, `commit=<sha>` for
       the manifest's 40-hex `commit` (CORE #361).
    2. `cosign verify-attestation --type slsaprovenance02` finds a SLSA v0.2
       provenance attestation under the same identity.
    3. One of those statements has the digest as its subject and a
       `predicate.builder.id` that starts with EXPECTED_BUILDER_PREFIX (a workflow
       run of this repository).

A pass does NOT prove that the appliances' own check will pass. This script does not
run their scripts/ci/verify_image_signature.sh (called by 210 and 220), which parses
cosign's output with its own filters. In particular `cosign verify-attestation` may
print a DSSE envelope (a base64 `payload` field) instead of a bare in-toto statement;
this script decodes either, but a script that reads a top-level `.predicateType` would
not accept an envelope. So the shape cosign printed is recorded for each digest
("attestation shape: dsse-envelope" or "attestation shape: in-toto statement"), which
makes the first real run's log the evidence for any such mismatch.

The role is enforced by passing `-a role=<role>` to `cosign verify`, not by reading
cosign's JSON: "every specified key-value pair must exist and match in the verified
payload" (https://docs.sigstore.dev/cosign/verifying/verify/, re-verified 2026-12-12),
and a missing or different pair fails with `no matching claims: invalid or missing
annotation in claim`. That keeps the check independent of cosign's output shape, which
the documentation gives inconsistently (a lowercase top-level array in one example,
capitalised `Critical`/`Optional` keys in another). `cosign attest` has no `-a` flag
(https://github.com/sigstore/cosign/blob/main/doc/cosign_attest.md), so the role is
proven by the signature alone; check 2 below does not and cannot assert it.

Only digests published after CORE #207 carry the annotation. A digest published before
it fails check 1 here — correctly, because the role genuinely was never signed for it.
390 is detective, not gating (it runs after 200 has published), so that failure cannot
block a deploy. The appliances are a different matter: requiring the role there must be
opt-in, because an appliance that demanded it could not roll back to an older digest.

The build commit is enforced the same way, with `-a commit=<sha>` (CORE #361):
200-build-images signs `commit=<GITHUB_SHA>`, the commit the `*-sha-<7>` tag and the
manifest `commit` also name, so a pass proves the digest was signed as built from
the commit given (this script does not compare it with any tag). Digests published
before CORE #361 carry no commit annotation and fail here when a commit is given,
with the same detective-only effect.

cosign 3 accepts exactly one proof of signing time per verification: an RFC 3161
signed timestamp (`--use-signed-timestamps`) or Rekor's integrated timestamp (the
default). The appliances accept either, so this script tries the timestamp form
first and falls back to the default, in the same order as they do.

Environment (all required; the workflow derives them from `github.*`, never from
the image or the manifest):
    IMAGE_SIGNING_IDENTITY  https://github.com/<owner>/<repo>/.github/workflows/200-build-images.yml@refs/heads/main
    SIGSTORE_OIDC_ISSUER    https://token.actions.githubusercontent.com
    EXPECTED_BUILDER_PREFIX https://github.com/<owner>/<repo>/actions/runs/

Usage:
    verify_published_image.py docker.io/<namespace>/cna@sha256:<64 hex> <role> [<commit>]

where <role> is the manifest key the digest is listed under: cli, api, web or
migrator (the `digests{}`/`images{}` keys of .deployment-catalog/latest-build.json,
which 390 hands in as the scan matrix's `key`), and <commit> is the manifest's 40-hex
`commit` (390 passes it; omitting it skips only the commit check).

cosign needs Docker CLI registry credentials (a global `docker login`) to read the
signature and attestation from the private repository.

Exit 0: signature, role (and commit, when given), attestation, subject and builder all verified by cosign.
Exit 1: any check failed.
Exit 2: the script was invoked with missing or malformed input.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence

REF_PATTERN = re.compile(r"^docker\.io/[a-z0-9][a-z0-9._-]*/cna@sha256:([0-9a-f]{64})$")
# Same shape the appliances accept for IMAGE_SIGNING_IDENTITY.
IDENTITY_PATTERN = re.compile(
    r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/\.github/workflows/"
    r"[A-Za-z0-9_.-]+\.ya?ml@refs/heads/[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$"
)
PREFIX_PATTERN = re.compile(
    r"^https://[A-Za-z0-9_.:-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/runs/$"
)
# The four published images, and the only values sign_image.sh will sign as a role.
# Closed on purpose: a role this script would accept but sign_image.sh would refuse
# could never verify, and a typo must fail here rather than in an appliance.
ROLES = ("cli", "api", "web", "migrator")
# The annotations a signature may be required to carry, in signing order, each with
# the only values sign_image.sh signs: the role (CORE #207) and, optionally, the build
# commit as a full lowercase SHA-1 (CORE #361). Any other key or value is a usage error.
ANNOTATION_PATTERNS = {
    "role": re.compile(rf"^({'|'.join(ROLES)})$"),
    "commit": re.compile(r"^[0-9a-f]{40}$"),
}
# The pattern an unknown annotation key is checked against: nothing matches it.
NEVER_MATCHES = re.compile(r"(?!)")
# cosign's error when a required `-a` pair is absent or different. The pinned release
# (COSIGN_VERSION v3.1.6) returns "missing or incorrect annotation" from its claim
# verifiers (pkg/cosign/verifiers.go); the documentation quotes "invalid or missing
# annotation in claim" (https://docs.sigstore.dev/cosign/verifying/verify/). Either
# confirms a mismatch; any other failure of a retry may be a timeout or a registry error.
ANNOTATION_MISMATCH = re.compile(r"(missing or incorrect|invalid or missing) annotation")
PROVENANCE_TYPE = "slsaprovenance02"
PROVENANCE_PREDICATE = "https://slsa.dev/provenance/v0.2"
TIMESTAMP_FLAG = "--use-signed-timestamps"
COSIGN_TIMEOUT_SECONDS = 300
STDERR_LIMIT = 2000
# How cosign printed one verify-attestation result (see statement_of).
SHAPE_ENVELOPE = "dsse-envelope"
SHAPE_STATEMENT = "in-toto statement"

Runner = Callable[..., subprocess.CompletedProcess]


class VerifyError(Exception):
    """A verification check failed."""


class UsageError(Exception):
    """The script was invoked with missing or malformed input."""


def escape_data(message: str) -> str:
    return message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def run_cosign(runner: Runner, args: Sequence[str]) -> tuple[subprocess.CompletedProcess, str]:
    try:
        completed = runner(
            ["cosign", *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=COSIGN_TIMEOUT_SECONDS,
        )
    except FileNotFoundError as exc:
        raise VerifyError("cosign is not installed on this runner") from exc
    except subprocess.TimeoutExpired as exc:
        raise VerifyError(f"cosign {args[0]} timed out after {COSIGN_TIMEOUT_SECONDS}s") from exc
    return completed, (completed.stderr or "")[-STDERR_LIMIT:]


def cosign_with_either_timestamp(runner: Runner, args: Sequence[str]) -> str:
    """Run a cosign verification, accepting either signing-time proof; return stdout."""
    failures: list[str] = []
    for label, extra in (("signed timestamp", [TIMESTAMP_FLAG]), ("integrated timestamp", [])):
        completed, stderr = run_cosign(runner, [*args[:-1], *extra, args[-1]])
        if completed.returncode == 0:
            print(f"  (verified with the {label})")
            return completed.stdout or ""
        failures.append(f"--- {label}:\n{stderr.strip()}")
    raise VerifyError(
        f"cosign {args[0]} failed under both timestamp policies:\n" + "\n".join(failures)
    )


def check_signatures(stdout: str, digest: str) -> None:
    try:
        payloads = json.loads(stdout)
    except ValueError as exc:
        raise VerifyError(f"cosign verify printed output that is not JSON: {exc}") from exc
    if not isinstance(payloads, list) or not payloads:
        raise VerifyError("cosign verify reported no signature")
    for payload in payloads:
        try:
            signed = payload["critical"]["image"]["docker-manifest-digest"]
        except (KeyError, TypeError) as exc:
            raise VerifyError("a verified signature payload names no image digest") from exc
        if signed != f"sha256:{digest}":
            raise VerifyError(f"the verified signature is on {signed}, not sha256:{digest}")


def statement_of(entry: object) -> tuple[Mapping, str] | None:
    """The in-toto statement of one verify-attestation output line, and its shape.

    cosign prints either the statement itself or a DSSE envelope whose base64
    `payload` holds it; both are accepted, and the shape says which one it was.
    """
    if not isinstance(entry, dict):
        return None
    if "payload" in entry and "predicateType" not in entry:
        try:
            decoded = json.loads(base64.b64decode(entry["payload"], validate=True))
        except (ValueError, TypeError, binascii.Error):
            return None
        return (decoded, SHAPE_ENVELOPE) if isinstance(decoded, dict) else None
    return entry, SHAPE_STATEMENT


def check_attestations(stdout: str, digest: str, builder_prefix: str) -> tuple[str, str]:
    """Return the builder id and output shape of the first statement that passes every check."""
    seen: list[str] = []
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            parsed = statement_of(json.loads(line))
        except ValueError:
            continue
        if parsed is None:
            continue
        statement, shape = parsed
        subjects = [
            s.get("digest", {}).get("sha256")
            for s in statement.get("subject") or []
            if isinstance(s, dict) and isinstance(s.get("digest"), dict)
        ]
        predicate = statement.get("predicate")
        builder = predicate.get("builder") if isinstance(predicate, dict) else None
        builder_id = builder.get("id") if isinstance(builder, dict) else None
        builder_id = builder_id if isinstance(builder_id, str) else ""
        if (
            statement.get("predicateType") == PROVENANCE_PREDICATE
            and digest in subjects
            and builder_id.startswith(builder_prefix)
        ):
            return builder_id, shape
        seen.append(
            f"shape={shape} predicateType={statement.get('predicateType')!r} "
            f"subjects={subjects!r} builder={builder_id!r}"
        )
    raise VerifyError(
        f"no SLSA v0.2 provenance statement has subject sha256:{digest} and a builder id "
        f"starting with {builder_prefix}. Statements seen: " + ("; ".join(seen) if seen else "none")
    )


def valid_annotations(annotations: Mapping[str, str]) -> bool:
    """`role` is required; every key must be known and its value well formed.

    A missing role is checked as the empty string, which its pattern rejects.
    """
    return all(
        ANNOTATION_PATTERNS.get(key, NEVER_MATCHES).fullmatch(value)
        for key, value in {"role": "", **annotations}.items()
    )


def verify_error(runner: Runner, args: Sequence[str]) -> VerifyError | None:
    """The failure of one cosign verification, or None when it passed."""
    try:
        cosign_with_either_timestamp(runner, args)
    except VerifyError as failure:
        return failure
    return None


def attribute_failure(
    runner: Runner,
    identity_args: Sequence[str],
    ref: str,
    annotations: Mapping[str, str],
    failure: VerifyError,
) -> VerifyError:
    """Name the annotation that made the annotated `cosign verify` fail.

    `cosign_with_either_timestamp` retries under both signing-time policies, so its
    message blames the timestamp, which for the expected causes here (a digest
    published before CORE #207 or #361, a role transposition, a digest built from
    another commit) points an operator at Rekor instead of at the annotation. These
    extra calls run on the failure path only. When even the unannotated verify fails,
    the original failure stands: the digest is not ours, a more serious finding. A
    retry that fails cannot tell a mismatch from a registry or timeout error, so its
    error is reported next to the original unless cosign's own message confirms an
    annotation mismatch.
    """
    if verify_error(runner, ["verify", *identity_args, "--output", "json", ref]):
        return failure
    role = annotations["role"]
    role_mismatch = VerifyError(
        f"{ref} is signed by the expected identity but not as role {role!r}: the "
        "signature carries no matching `role` annotation. Either the digest was "
        "published before CORE #207 (no annotation at all) or it is the image of "
        f"another role. cosign said:\n{failure}"
    )
    if "commit" not in annotations:
        return role_mismatch
    commit = annotations["commit"]
    role_only = ["verify", *identity_args, "-a", f"role={role}", "--output", "json", ref]
    role_failure = verify_error(runner, role_only)
    if role_failure and ANNOTATION_MISMATCH.search(str(role_failure)):
        return role_mismatch
    if role_failure:
        return VerifyError(
            f"{ref} is signed by the expected identity but not with role {role!r} and "
            f"commit {commit}, and a role-only verification failed too: either the role "
            "does not match (published before CORE #207, or another role's image) or that "
            f"retry itself failed. cosign said:\n{failure}\n--- role-only verification:\n"
            f"{role_failure}"
        )
    return VerifyError(
        f"{ref} is signed by the expected identity as role {role!r} but not for commit "
        f"{commit}: the signature carries no matching `commit` annotation. Either the "
        "digest was published before CORE #361 (no annotation at all) or it was built "
        f"from another commit, so the manifest's commit does not describe it. cosign "
        f"said:\n{failure}"
    )


def verify(
    ref: str,
    role: str,
    identity: str,
    issuer: str,
    builder_prefix: str,
    runner: Runner = subprocess.run,
) -> str:
    """Run every check with the role annotation only; return the verified builder id."""
    return verify_annotated(ref, {"role": role}, (identity, issuer, builder_prefix), runner)


def verify_annotated(
    ref: str,
    annotations: Mapping[str, str],
    policy: tuple[str, str, str],
    runner: Runner = subprocess.run,
) -> str:
    """Run every check, requiring each signed annotation; return the builder id.

    `annotations` holds `role` (required) and optionally `commit` (CORE #361);
    `policy` is `(identity, issuer, builder_prefix)`. Raises VerifyError.
    """
    identity, issuer, builder_prefix = policy
    match = REF_PATTERN.fullmatch(ref)
    if not match:
        raise UsageError(f"expected docker.io/<namespace>/cna@sha256:<64 hex>, got {ref!r}")
    if not valid_annotations(annotations):
        raise UsageError(
            f"expected a role of {', '.join(ROLES)} and optionally a 40-hex lowercase "
            f"commit, got {dict(annotations)!r}"
        )
    pairs = [f"{key}={annotations[key]}" for key in ANNOTATION_PATTERNS if key in annotations]
    digest = match.group(1)
    identity_args = ["--certificate-identity", identity, "--certificate-oidc-issuer", issuer]
    annotation_args = [arg for pair in pairs for arg in ("-a", pair)]

    print(f"verifying signature on {ref} with {', '.join(pairs)}")
    # `-a role=<role>` (and `-a commit=<sha>`) are the checks: cosign itself rejects a
    # payload whose annotation is absent or different, so this does not depend on the
    # shape or key casing of `--output json`. Dropping either would silently restore
    # the gap CORE #207 (role) or CORE #361 (commit) closed.
    try:
        stdout = cosign_with_either_timestamp(
            runner, ["verify", *identity_args, *annotation_args, "--output", "json", ref]
        )
    except VerifyError as annotated_failure:
        raise attribute_failure(
            runner, identity_args, ref, annotations, annotated_failure
        ) from None
    check_signatures(stdout, digest)

    print("verifying SLSA provenance attestation")
    stdout = cosign_with_either_timestamp(
        runner, ["verify-attestation", "--type", PROVENANCE_TYPE, *identity_args, ref]
    )
    builder_id, shape = check_attestations(stdout, digest, builder_prefix)
    print(f"attestation shape: {shape}")
    return builder_id


def read_settings(env: Mapping[str, str]) -> tuple[str, str, str]:
    identity = env.get("IMAGE_SIGNING_IDENTITY", "")
    issuer = env.get("SIGSTORE_OIDC_ISSUER", "")
    prefix = env.get("EXPECTED_BUILDER_PREFIX", "")
    if not IDENTITY_PATTERN.fullmatch(identity) or "/../" in identity or "/./" in identity:
        raise UsageError(
            "IMAGE_SIGNING_IDENTITY must be a GitHub Actions workflow identity "
            "(https://github.com/<owner>/<repo>/.github/workflows/<file>.yml@refs/heads/<branch>)"
        )
    if not issuer.startswith("https://"):
        raise UsageError("SIGSTORE_OIDC_ISSUER must be an https URL")
    if not PREFIX_PATTERN.fullmatch(prefix):
        raise UsageError(
            "EXPECTED_BUILDER_PREFIX must look like https://github.com/<owner>/<repo>/actions/runs/"
        )
    return identity, issuer, prefix


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    environment = os.environ if env is None else env
    try:
        if len(args) not in (2, 3):
            raise UsageError(
                "usage: verify_published_image.py docker.io/<namespace>/cna@sha256:<64 hex> "
                f"<{'|'.join(ROLES)}> [<40-hex commit>]"
            )
        identity, issuer, prefix = read_settings(environment)
        annotations = dict(zip(("role", "commit"), args[1:], strict=False))
        builder_id = verify_annotated(args[0], annotations, (identity, issuer, prefix))
    except UsageError as exc:
        print(f"::error::{escape_data(str(exc))}")
        return 2
    except VerifyError as exc:
        print(f"::error title=Image signature or provenance not verified::{escape_data(str(exc))}")
        return 1
    print(
        f"signature with annotations {annotations} and provenance verified - "
        f"identity {identity}, builder {builder_id}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
