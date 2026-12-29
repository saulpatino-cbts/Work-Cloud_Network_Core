#!/usr/bin/env bash
# Give the image 200-build-images already published for a commit its release tag.
#
#   scripts/ci/promote_release_image.sh docker.io/<namespace>/cna <40-hex commit> <version>
#
# 310-release-version calls this instead of building. 200 builds, signs and attests every
# main commit, then applies `sha-<first 7>` only once all of that has passed, so that tag is
# the released commit's CLI image. Tagging its digest keeps the signature, provenance and SBOM
# the appliances verify; a second build in 310 would publish an unsigned image with a
# different digest. `latest` is left to 200, which already moves it to the newest main image.
#
# Fails closed: no `sha-` tag (200 has not finished, or skipped this commit), an image whose
# revision label is not the released commit, or a release tag that resolves to another digest.
# Needs Docker CLI registry credentials (a global `docker login`) and buildx.
set -euo pipefail

if [ "$#" -ne 3 ]; then
  echo "::error::usage: promote_release_image.sh <repository> <commit> <version>" >&2
  exit 2
fi
REPOSITORY="$1"
COMMIT="$2"
VERSION="$3"

if ! [[ "$COMMIT" =~ ^[0-9a-f]{40}$ ]]; then
  echo "::error::The release commit must be a 40-hex SHA (got '${COMMIT}')." >&2
  exit 2
fi
if ! [[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?$ ]]; then
  echo "::error::The release version must be SemVer without the leading v (got '${VERSION}')." >&2
  exit 2
fi

SOURCE="${REPOSITORY}:sha-${COMMIT:0:7}"
RELEASE="${REPOSITORY}:${VERSION}"
RETRY_DELAY="${PROMOTE_RETRY_DELAY:-2}"

# The digest a tag resolves to, or nothing after three attempts.
resolve_digest() {
  local reference="$1" digest attempt
  for attempt in 1 2 3; do
    digest=$(docker buildx imagetools inspect --format '{{json .Manifest}}' "$reference" \
      | jq -r '.digest // empty') || digest=""
    if [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
      echo "$digest"
      return 0
    fi
    echo "::warning::Could not resolve '${reference}' (attempt ${attempt}/3)." >&2
    sleep "$((attempt * RETRY_DELAY))"
  done
  return 1
}

if ! DIGEST=$(resolve_digest "$SOURCE"); then
  echo "::error::'${SOURCE}' does not exist or cannot be read. 200-build-images publishes it for the tagged commit: wait for that run to finish on main, then re-run this job." >&2
  exit 1
fi

# `sha-<7>` is a short, movable name. The revision label is set by 200 from the full commit,
# and it is part of the image the digest names. A single-platform image prints one config; a
# multi-platform one prints a platform -> config map. Every config must agree.
REVISIONS=$(docker buildx imagetools inspect --format '{{json .Image}}' "${REPOSITORY}@${DIGEST}" \
  | jq -r '(if has("config") then [.] else [.[]] end)
           | map(.config.Labels["org.opencontainers.image.revision"] // "none") | unique | join(",")')
if [ "$REVISIONS" != "$COMMIT" ]; then
  echo "::error::'${SOURCE}' (${DIGEST}) was built from '${REVISIONS}', not from the released commit ${COMMIT}." >&2
  exit 1
fi

echo "Tagging ${REPOSITORY}@${DIGEST} -> ${RELEASE}"
docker buildx imagetools create -t "$RELEASE" "${REPOSITORY}@${DIGEST}"

# `imagetools create` exiting 0 does not prove what the tag resolves to (TODO.md T-722).
if ! RESOLVED=$(resolve_digest "$RELEASE") || [ "$RESOLVED" != "$DIGEST" ]; then
  echo "::error::'${RELEASE}' resolves to '${RESOLVED:-nothing}', not to the signed digest ${DIGEST}." >&2
  exit 1
fi
echo "OK ${RELEASE} -> ${DIGEST}"
if [ -n "${GITHUB_OUTPUT:-}" ]; then
  echo "digest=${DIGEST}" >> "$GITHUB_OUTPUT"
fi
