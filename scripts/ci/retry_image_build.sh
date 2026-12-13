#!/usr/bin/env bash
# Run one image build, and re-run it from scratch a bounded number of times when — and only when —
# the build output shows a transient network failure (CORE #262).
#
#   scripts/ci/retry_image_build.sh "<label>" <command> [args...]
#
# ── Why the retry is here and not in apt ─────────────────────────────────────
# Every shipped stage runs the distribution security upgrade on every build (TODO.md T-727), so every
# build reaches a Debian or Alpine mirror, and a single reset from a mirror fails a publish that was
# otherwise correct. The obvious fix — raising `Acquire::Retries` — is not available: the Dockerfiles
# pin `Acquire::Retries=0` deliberately, because apt below 3.0.4 (CVE-2026-109518, DSA-6607-1) needs a
# non-zero retry count for its HTTP redirect/resume hardlink verification bypass, and setting it to 0
# is the recommended mitigation. `Dockerfile:109-111` and `apps/cna-api/Dockerfile:72` carry the
# rationale; `tests/unit/test_image_security_upgrade.py` pins it. That control stays.
#
# Retrying the *build step* is a different thing from retrying the *download*. Each attempt starts a
# fresh `docker buildx build`, which runs apt from a clean state: no partial file to resume, no
# hardlink carried over between attempts, no in-protocol resume at all. The attack the CVE describes
# needs apt itself to resume a transfer it already started. Re-running the whole build never gives it
# one, so the mitigation is untouched.
#
# ── Cost ─────────────────────────────────────────────────────────────────────
# An attempt is a FULL rebuild of the upgrade layer and every later layer of that stage, because
# `PUBLISH_CACHE_BUST` deliberately busts the cache from the upgrade onwards. Retrying is therefore
# expensive, which is exactly why this wrapper classifies the failure instead of retrying blindly.
#
# ── What is retried, and what is not ─────────────────────────────────────────
# The failure is classified from the build's own output:
#
#   * a line matching NEVER_RETRY_PATTERNS  -> fail immediately, whatever else is in the log;
#   * otherwise a line matching TRANSIENT_PATTERNS -> retry;
#   * anything else -> fail immediately.
#
# The default is "fail", not "retry": an unrecognised failure costs one attempt, not three. The
# never-retry list wins over the transient list on purpose, because a fatal line usually arrives
# wrapped in a transient-looking one ("E: Failed to fetch ... 404  Not Found" is a package that is
# gone, not a mirror that hiccupped).
#
# Deliberately NOT retried:
#   * `Hash Sum mismatch` and any signature/GPG failure — an integrity failure is the one thing that
#     must never be papered over by trying again, least of all under a CVE about unverified installs;
#   * `404  Not Found` and "Unable to locate package" — the package or release file is gone. A mirror
#     mid-rotation can also produce a 404, and the two are indistinguishable in the log; failing
#     loudly is chosen over three full rebuilds. `apt-get update` and `apt-get install` run in one
#     RUN chain, so a rotation 404 is rare here and a removed package is not;
#   * 401/403/`denied:`/`insufficient_scope` — a credential or scope problem, which more attempts
#     cannot fix and which should be read, not slept on;
#   * Dockerfile parse errors and unknown instructions — a code defect;
#   * `no space left on device` — the runner is full; a retry fills it again;
#   * every failure of the project's own build commands (npm, tsc, uv, pytest, `drawio --version`).
#     None of them match a transient pattern, so the default branch fails them on the first attempt.
#
# ── Parameters ───────────────────────────────────────────────────────────────
# Declared here, resolved at runtime, overridable per call site through the environment — not
# hardcoded at a call site.
#
#   RETRY_IMAGE_BUILD_ATTEMPTS         total attempts, including the first (default 3)
#   RETRY_IMAGE_BUILD_BACKOFF_SECONDS  base backoff; attempt N waits N * base (default 15)
#
# 3 attempts with a 15 s base means at most two retries, waiting 15 s then 30 s. A mirror reset or a
# CDN node failure clears in seconds; the wait is negligible next to a full rebuild, and long enough
# for a DNS round-robin to hand out a different node. A fourth attempt would add a third full rebuild
# for a failure mode that two retries have already shown to be persistent.
#
# The shape of the loop (bounded attempts, warning per attempt, `::error::` and a non-zero exit at the
# end) is the one `200-build-images.yml` already uses for `tag-images`.
set -euo pipefail

ATTEMPTS="${RETRY_IMAGE_BUILD_ATTEMPTS:-3}"
BACKOFF_SECONDS="${RETRY_IMAGE_BUILD_BACKOFF_SECONDS:-15}"

# Extended regular expressions, matched case-insensitively against the whole build output.
NEVER_RETRY_PATTERNS=(
  'Hash Sum mismatch'
  "signatures couldn't be verified|signature .* invalid|BAD signature|UNTRUSTED signature"
  'NO_PUBKEY|GPG error|is not signed'
  '404 +Not Found|File has unexpected size'
  'Unable to locate package|has no installation candidate|unable to select packages'
  'dockerfile parse error|unknown instruction|failed to read dockerfile'
  '401 Unauthorized|403 Forbidden|unauthorized:|denied:|insufficient_scope'
  'no space left on device'
)
TRANSIENT_PATTERNS=(
  'E: Failed to fetch'
  'Connection reset by peer|Error reading from server'
  'Could not connect to|Failed to connect to|Connection refused'
  'Temporary failure resolving|Could not resolve host|Temporary failure in name resolution'
  'Connection timed out|Operation timed out|i/o timeout|TLS handshake timeout'
  'unexpected EOF|failed to do request'
  'Bad Gateway|Service Unavailable|Gateway Time-?out'
  'temporary error \(try again later\)'
)

if [ "$#" -lt 2 ]; then
  echo "::error::usage: $0 <label> <command> [args...]" >&2
  exit 2
fi

LABEL="$1"
shift

# A typo that made the count 0, 1 or "three" would silently disable the retry, so refuse it rather
# than fall back to a default. The guard test asserts this refusal.
if ! [[ "$ATTEMPTS" =~ ^[0-9]+$ ]] || [ "$ATTEMPTS" -lt 2 ]; then
  echo "::error::RETRY_IMAGE_BUILD_ATTEMPTS must be an integer >= 2 (got '${ATTEMPTS}')." >&2
  exit 2
fi
if ! [[ "$BACKOFF_SECONDS" =~ ^[0-9]+$ ]] || [ "$BACKOFF_SECONDS" -lt 1 ]; then
  echo "::error::RETRY_IMAGE_BUILD_BACKOFF_SECONDS must be an integer >= 1 (got '${BACKOFF_SECONDS}')." >&2
  exit 2
fi

# Prints `transient` or `fatal` for the output in $1.
classify_failure() {
  local log="$1" pattern
  for pattern in "${NEVER_RETRY_PATTERNS[@]}"; do
    if grep -Eqi -- "$pattern" "$log"; then
      echo "fatal"
      return 0
    fi
  done
  for pattern in "${TRANSIENT_PATTERNS[@]}"; do
    if grep -Eqi -- "$pattern" "$log"; then
      echo "transient"
      return 0
    fi
  done
  echo "fatal"
}

LOG_FILE="$(mktemp)"
trap 'rm -f "$LOG_FILE"' EXIT

attempt=1
while :; do
  echo "Building ${LABEL} (attempt ${attempt}/${ATTEMPTS})."
  # stderr is merged into stdout so the classifier sees the whole build, and `tee` keeps it in the
  # job log as it happens. PIPESTATUS, not $?, because $? is `tee`'s.
  set +e
  "$@" 2>&1 | tee "$LOG_FILE"
  status="${PIPESTATUS[0]}"
  set -e

  if [ "$status" -eq 0 ]; then
    [ "$attempt" -eq 1 ] || echo "${LABEL} succeeded on attempt ${attempt}."
    exit 0
  fi

  verdict="$(classify_failure "$LOG_FILE")"
  if [ "$verdict" != "transient" ]; then
    echo "::error::${LABEL} failed (exit ${status}) and the failure is not a transient network error; not retrying."
    exit "$status"
  fi
  if [ "$attempt" -ge "$ATTEMPTS" ]; then
    echo "::error::${LABEL} still failing with a transient network error after ${ATTEMPTS} attempts (exit ${status})."
    exit "$status"
  fi

  delay=$((attempt * BACKOFF_SECONDS))
  echo "::warning::${LABEL} hit a transient network error (attempt ${attempt}/${ATTEMPTS}, exit ${status}); rebuilding in ${delay}s."
  sleep "$delay"
  attempt=$((attempt + 1))
done
