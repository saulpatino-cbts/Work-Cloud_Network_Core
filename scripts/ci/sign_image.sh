#!/usr/bin/env bash
# Sign one published image digest and attach its SLSA provenance as a cosign
# attestation (TODO.md T-703). Called by 200-build-images.yml once the image has
# been built and pushed (and, for web, smoke-tested) — always by digest, never
# by tag. cosign and `docker buildx imagetools` need Docker CLI registry
# credentials (a global `docker login`), not just the Buildx-scoped login:
#
#   scripts/ci/sign_image.sh docker.io/<namespace>/cna@sha256:<64> <role>
#
# Keyless: cosign obtains a short-lived certificate from Fulcio for this
# workflow run's OIDC identity (the job needs `id-token: write`) and records the
# signature in the Sigstore transparency log; no key material exists anywhere.
# The appliances verify with their scripts/ci/verify_image_signature.sh against:
#
#   certificate identity   https://github.com/<owner>/<core>/.github/workflows/200-build-images.yml@refs/heads/main
#   OIDC issuer            https://token.actions.githubusercontent.com
#   attestation type       slsaprovenance02 (https://slsa.dev/provenance/v0.2)
#   predicate.builder.id   https://github.com/<owner>/<core>/actions/runs/<run_id>/attempts/<n>
#   signature annotation   role=<cli|api|web|migrator>   (CORE #207, see below)
#   signature annotation   commit=<40-hex core commit>   (CORE #361, see below)
#
# ── Why the role is signed (CORE #207) ───────────────────────────────────────
# All four images are pushed by digest into the ONE repository docker.io/<ns>/cna
# (`push-by-digest=true`, no `tags:`), so every role's signed subject name is
# identical and only the digest differs. Role tags are applied afterwards by the
# separate `tag-images` job: registry metadata, not signed material. Nothing in
# the signature therefore said which role a digest is.
#
# The appliances do already check the role, against the reference's TAG prefix
# (`cli` -> `sha-`, otherwise `<role>-sha-`), which catches a role/reference
# transposition in a caller. Their own comment states the limit of that check:
# "This is a consistency check on the reference, not cryptographic proof of the
# role: a tag is metadata the registry holds, not something the core signed.
# Proving the role needs the core to name it in the material it signs." That is
# exactly what this does: `cosign sign -a role=<role>` puts the pair in the
# simple-signing payload's `optional` section, so the role becomes signed
# material, and `cosign verify -a role=<role>` fails closed when it is absent or
# different.
#
# Sources re-verified 2026-12-12:
#   `-a, --annotations strings   extra key=value pairs to sign` (repeatable)
#     https://github.com/sigstore/cosign/blob/main/doc/cosign_sign.md
#   "Annotations made in the original signature (`cosign sign -a foo=bar`) are
#   present under the `Optional` section of the payload" and, for verify, "every
#   specified key-value pair must exist and match in the verified payload"
#   (documented error `no matching claims: invalid or missing annotation in claim`;
#   the pinned v3.1.6 claim verifier says `missing or incorrect annotation`)
#     https://docs.sigstore.dev/cosign/verifying/verify/
#   `cosign attest` has NO `-a` flag, so `sign` is the only route for this pair
#     https://github.com/sigstore/cosign/blob/main/doc/cosign_attest.md
#   Signing a role-tagged reference instead would prove nothing: "The
#   `critical.identity.docker-reference` field is ignored."
#     https://github.com/sigstore/cosign/blob/main/specs/SIGNATURE_SPEC.md
#
# This is phase 1: the core starts signing the role, and no appliance requires
# it yet. Every digest published before this change carries no `role`
# annotation, so an appliance that demanded one today could not deploy or roll
# back to any of them. Phase 2 (one issue per appliance) turns the requirement
# on behind an opt-in variable, once the oldest rollback-reachable digest has
# the annotation.
#
# ── Why the build commit is signed (CORE #361) ───────────────────────────────
# The appliances' rollback-floor check (scripts/ci/check_rollback_schema_floor.py)
# decides whether an image contains a floor commit from the reference's TAG
# `<role>-sha-<7>`, while the signature binds only the digest. A reference whose
# tag names a post-floor commit but whose digest is a pre-floor image would pass.
# Signing `commit=<GITHUB_SHA>` makes the build commit signed material, so a
# verifier can read the commit from the verified signature (or demand it with
# `cosign verify -a commit=<sha>`) instead of trusting the tag. GITHUB_SHA is the
# commit this run built: the same value as the `CNA_BUILD_SHA` build argument, the
# `*-sha-<7>` tags (docker/metadata-action `type=sha`) and the manifest `commit`.
# Like the role, this is phase 1: digests published before it carry no commit
# annotation, so an appliance requires it only behind an opt-in variable.
#
# The provenance predicate is BuildKit's own (build-push-action
# `provenance: true`), read back from the attestation manifest buildx attached
# to the pushed index, so the signed statement describes exactly the build that
# produced this digest. build-push-action sets predicate.builder.id to this
# run's URL; that is asserted here so the appliances' builder check can never be
# the first place a missing value is noticed.
set -euo pipefail

REF="${1:-}"
if ! [[ "$REF" =~ ^docker\.io/[a-z0-9][a-z0-9._-]*/cna@sha256:[0-9a-f]{64}$ ]]; then
  echo "::error::sign_image.sh expects a digest reference docker.io/<namespace>/cna@sha256:<64> (got '${REF}')." >&2
  exit 1
fi
# The role is signed, so it is part of the contract the appliances verify: it is
# closed to exactly the four published images, never free text. A typo here
# would publish a signature no appliance can ever match.
ROLE="${2:-}"
if ! [[ "$ROLE" =~ ^(cli|api|web|migrator)$ ]]; then
  echo "::error::sign_image.sh expects a role of cli, api, web or migrator as its second argument (got '${ROLE}')." >&2
  exit 1
fi
for v in GITHUB_SERVER_URL GITHUB_REPOSITORY GITHUB_RUN_ID GITHUB_SHA; do
  if [ -z "${!v:-}" ]; then
    echo "::error::${v} is not set; sign_image.sh runs inside GitHub Actions only." >&2
    exit 1
  fi
done
# The commit is signed too, so it is closed to a full lowercase SHA-1: a short or
# padded value would publish a signature no appliance can match.
COMMIT="$GITHUB_SHA"
if ! [[ "$COMMIT" =~ ^[0-9a-f]{40}$ ]]; then
  echo "::error::GITHUB_SHA must be a 40-hex commit to sign as commit=<sha> (got '${COMMIT}')." >&2
  exit 1
fi
EXPECTED_BUILDER_PREFIX="${GITHUB_SERVER_URL}/${GITHUB_REPOSITORY}/actions/runs/${GITHUB_RUN_ID}/"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

echo "Signing ${REF} as role ${ROLE}, commit ${COMMIT}"
cosign sign --yes -a role="$ROLE" -a commit="$COMMIT" "$REF"

# BuildKit stores the provenance as an in-toto statement in an attestation
# manifest next to the image; imagetools unwraps it. A single-platform build
# prints {"SLSA": {...}}; a multi-platform build prints a platform -> {"SLSA": ...}
# map, from which the first platform's predicate is taken.
docker buildx imagetools inspect "$REF" --format '{{json .Provenance}}' > "$WORK/provenance.json"
if ! jq -e '
      if type == "object" and has("SLSA") then .SLSA
      elif type == "object" then (to_entries | map(select(.value | type == "object" and has("SLSA"))) | .[0].value.SLSA)
      else empty end
    ' "$WORK/provenance.json" > "$WORK/predicate.json"; then
  echo "::error::No BuildKit provenance found on ${REF} (is provenance: true set on its build step?)." >&2
  exit 1
fi
# The appliances verify `slsaprovenance02` and read predicate.builder.id. BuildKit
# >= 0.28 defaults to SLSA v1 (predicate.runDetails.builder.id), so 200 pins
# `provenance: version=v0.2` on every build step. If that pin is ever lost, stop
# here with the real cause rather than attest a v1 predicate under the v0.2 type.
if jq -e 'has("runDetails")' "$WORK/predicate.json" > /dev/null; then
  echo "::error::${REF} carries a SLSA v1 provenance predicate (runDetails.builder.id) but the appliances verify slsaprovenance02; set 'provenance: version=v0.2' on its build step." >&2
  exit 1
fi
BUILDER_ID="$(jq -r '.builder.id // empty' "$WORK/predicate.json")"
if [[ "$BUILDER_ID" != "$EXPECTED_BUILDER_PREFIX"* ]]; then
  echo "::error::Provenance builder.id '${BUILDER_ID}' does not name this run (expected prefix ${EXPECTED_BUILDER_PREFIX}); refusing to attest." >&2
  exit 1
fi

echo "Attesting SLSA provenance (builder ${BUILDER_ID})"
cosign attest --yes --type slsaprovenance02 --predicate "$WORK/predicate.json" "$REF"
echo "Signed and attested ${REF} as role ${ROLE}, commit ${COMMIT}"
