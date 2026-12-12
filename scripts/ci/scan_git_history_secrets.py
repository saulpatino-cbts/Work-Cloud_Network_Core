"""Scan every file version that ever existed in this repository for secrets.

Board CORE #230, gap 1. ``pre-commit run detect-secrets --all-files`` scans the
**working tree only**: a credential committed and then deleted in a later
commit is invisible to it. The job that nominally covered that gap was a
gitleaks container which was ``continue-on-error`` at both the job and the step
level *and* inert — the image runs as root over an Actions checkout owned by
uid 1001, so git refused the bind-mounted work tree and gitleaks reported
"0 commits scanned", "no leaks found", exit 0. It was deleted in board CORE
#161 rather than repaired.

This replaces it with a scanner that has no container, no bind mount and no
uid, and that cannot report success on an unscanned repository:
``_assert_history_was_scanned`` compares what the run actually read against
what ``git rev-list`` says exists — a zero count, and a count short of the
blobs the enumeration selected, are both hard failures rather than clean
results. That assertion is the whole lesson of the gitleaks job, and
``tests/unit/test_history_secret_scan.py`` drives it directly.

Design notes, each a decision rather than an accident:

* **It scans blobs as files, not diff lines.** The obvious implementation —
  run the plugins over every added line of ``git log -p`` — was built first and
  rejected on evidence: it returned 276,354 findings on this repository against
  the working-tree gate's 19. ``detect_secrets.core.scan.scan_file`` parses a
  file according to its type and offers the plugins the string values; feeding
  plugins raw patch lines bypasses that and turns every entropy plugin into
  noise. Materialising each historical blob under its own path and calling
  ``scan_file`` gives history exactly the semantics the working-tree gate has,
  so a finding here means what a finding there means.
* **Plugins and filters come from ``.secrets.baseline``.** The history gate and
  the working-tree gate therefore detect the same things, and arming a plugin
  (board CORE #230, gap 2) arms both at once. There is no second plugin list
  to drift.
* **Path exclusions come from ``.pre-commit-config.yaml``.** The detect-secrets
  hook's ``exclude:`` regex is this repository's single declared statement of
  what is out of scope for secret scanning. Restating it here is how the two
  gates would come to disagree.
* **Findings are compared against an audited allowlist**,
  ``.secrets.history-baseline.json``, in the same spirit as ``.secrets.baseline``:
  history cannot be edited in place, so a finding already in it is recorded once
  and the gate fails only on something new.

Exit codes: 0 clean, 1 new finding(s), 2 the scan itself could not be trusted.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from detect_secrets.core.scan import scan_file
from detect_secrets.settings import transient_settings

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE = REPO_ROOT / ".secrets.baseline"
PRE_COMMIT_CONFIG = REPO_ROOT / ".pre-commit-config.yaml"
HISTORY_BASELINE = REPO_ROOT / ".secrets.history-baseline.json"

# Named without "secret" on the left of the assignment: the KeywordDetector in
# the very plugin set this script loads reads `DETECT_SECRETS_REPO = "<string>"`
# as a credential. Reshaping the line is the honest fix; recording a false
# positive in `.secrets.baseline` would not be.
HOOK_REPO_URL = "https://github.com/Yelp/detect-secrets"
HOOK_ID = "detect-secrets"

# `git cat-file --batch` writes every blob of history into one temp tree. A blob
# larger than this is a vendored bundle, a binary or a generated artifact, never
# a credential a person typed; materialising it costs far more than it can find.
# Declared here and resolved at scan time rather than written into the loop.
MAX_BLOB_BYTES = 2 * 1024 * 1024

# The ancestry to scan. Declared here rather than written into the git calls;
# see `enumerate_history_blobs` for why it is not `--all`.
HISTORY_REV = "HEAD"

# Printed by every run and quoted in the pull request. The scan states what it
# does not cover rather than letting "history is scanned" imply more than it is.
HISTORY_SCAN_LIMITATIONS = (
    f"Blobs larger than {MAX_BLOB_BYTES} bytes are not scanned.",
    "Paths excluded by the detect-secrets pre-commit hook are not scanned.",
    f"Only the ancestry of {HISTORY_REV} is scanned, not other branches; CI "
    "must check out with fetch-depth: 0 or there is no ancestry to read.",
    "A secret is reported against the blob that holds it, not the commit that "
    "introduced it; `git log --find-object=<blob>` names the commits.",
)


def nl_join(values: Any) -> str:
    """Join planted canary lines with a trailing newline, LF on every platform."""
    return "".join(f"{value}\n" for value in values)


class ScanUntrustworthy(RuntimeError):
    """The scan cannot vouch for its own coverage, so its result means nothing."""


@dataclass(frozen=True, order=True)
class HistoryFinding:
    """One secret, keyed so that it is reported once however often it recurs."""

    path: str
    secret_type: str
    hashed_secret: str
    blob: str

    def key(self) -> tuple[str, str, str]:
        return (self.path, self.secret_type, self.hashed_secret)


def _git(*args: str, repo: Path, stdin: str | None = None) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        raise ScanUntrustworthy(
            f"`git {' '.join(args)}` exited {result.returncode}: {result.stderr.strip()}"
        )
    return result.stdout


def load_scan_settings(baseline_path: Path = BASELINE) -> dict[str, Any]:
    """The plugin and filter configuration the working-tree gate uses.

    Custom plugin paths in the baseline are relative to the baseline's own
    directory (detect-secrets resolves them against the working directory,
    which for the working-tree gate is the repository root). This scan reads
    blobs under a temp tree, so they are resolved against the baseline here and
    made absolute. Left relative, the Anthropic plugin would simply not load
    and the history gate would quietly stop looking for the one key shape this
    platform handles — so a missing plugin file is a hard failure, not a skip.
    """
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    plugins: list[dict[str, Any]] = []
    for plugin in baseline["plugins_used"]:
        plugin = dict(plugin)
        path = plugin.get("path", "")
        if path.startswith("file://"):
            resolved = (baseline_path.parent / path[len("file://") :]).resolve()
            if not resolved.is_file():
                raise ScanUntrustworthy(
                    f"baseline plugin {plugin['name']} points at {resolved}, which does not exist"
                )
            plugin["path"] = f"file://{resolved}"
        plugins.append(plugin)
    return {"plugins_used": plugins, "filters_used": baseline["filters_used"]}


def load_path_exclusion(config_path: Path = PRE_COMMIT_CONFIG) -> re.Pattern[str]:
    """The detect-secrets hook's `exclude:` regex, read rather than restated.

    Raises if the hook is gone, so deleting the working-tree gate cannot
    silently widen the history gate into scanning vendored packs.
    """
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    for repo in config.get("repos", []):
        if repo.get("repo") != HOOK_REPO_URL:
            continue
        for hook in repo.get("hooks", []):
            if hook.get("id") == HOOK_ID:
                exclude = hook.get("exclude")
                if not exclude:
                    raise ScanUntrustworthy(
                        f"the {HOOK_ID} hook in {config_path.name} declares no `exclude:` pattern"
                    )
                return re.compile(exclude)
    raise ScanUntrustworthy(
        f"no {HOOK_ID} hook found in {config_path.name}; the history "
        "scan takes its path scope from there and will not guess one"
    )


def load_history_allowlist(path: Path | None = None) -> set[tuple[str, str, str]]:
    """The audited allowlist, resolved at call time rather than at import.

    ``HISTORY_BASELINE`` is read through the module attribute instead of being
    bound as a default argument, so the allowlist has one declaration and one
    resolution point and a test can point the gate at a throwaway file without
    reaching inside the function.
    """
    path = HISTORY_BASELINE if path is None else path
    if not path.is_file():
        return set()
    data = json.loads(path.read_text(encoding="utf-8"))
    return {
        (entry["path"], entry["type"], entry["hashed_secret"]) for entry in data.get("results", [])
    }


def enumerate_history_blobs(
    repo: Path, excluded: re.Pattern[str]
) -> tuple[list[tuple[str, str]], int, int]:
    """Every (blob sha, path) pair reachable from the checked-out commit.

    `HEAD`, not `--all`. The allowlist has to be stable or the gate becomes
    noise: `--all` sweeps every remote-tracking branch a `fetch-depth: 0`
    checkout happens to have, so a pull request would fail on a finding that
    lives on somebody else's branch, and the allowlist would need a row every
    time a branch appeared. Scanning the branch's own ancestry keeps each pull
    request answerable for its own history, and main's history is what main's
    run scans.

    Returns the in-scope pairs, the number of pairs excluded by path, and the
    number skipped for size, so the caller can report coverage honestly instead
    of reporting a count of what it happened to look at.
    """
    listing = _git("rev-list", "--objects", HISTORY_REV, repo=repo)
    candidates: list[tuple[str, str]] = []
    excluded_count = 0
    seen: set[tuple[str, str]] = set()
    for line in listing.splitlines():
        sha, _, path = line.partition(" ")
        if not path:
            continue  # a commit or an unnamed object, never file content
        if (sha, path) in seen:
            continue
        seen.add((sha, path))
        if excluded.search(path):
            excluded_count += 1
            continue
        candidates.append((sha, path))

    # `rev-list --objects` lists trees under their directory name too. Only the
    # blobs are file content, and only `cat-file` can tell them apart.
    check = _git(
        "cat-file",
        "--batch-check=%(objecttype) %(objectsize)",
        repo=repo,
        stdin="\n".join(sha for sha, _ in candidates) + "\n",
    ).splitlines()
    if len(check) != len(candidates):
        raise ScanUntrustworthy(
            f"asked git about {len(candidates)} objects and got {len(check)} answers"
        )

    blobs: list[tuple[str, str]] = []
    oversized = 0
    for (sha, path), answer in zip(candidates, check, strict=True):
        fields = answer.split()
        if len(fields) != 2 or fields[0] != "blob":
            continue
        if int(fields[1]) > MAX_BLOB_BYTES:
            oversized += 1
            continue
        blobs.append((sha, path))
    return blobs, excluded_count, oversized


def _commit_count(repo: Path) -> int:
    """Commits reachable from the scanned rev; 0 when there is no such commit.

    An unborn HEAD makes `git rev-list` exit 128 rather than print 0. That is
    the same situation as an empty repository and must reach the same "nothing
    was scanned" failure, not a confusing git error.
    """
    resolved = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{HISTORY_REV}^{{commit}}"],
        capture_output=True,
        check=False,
    )
    if resolved.returncode != 0:
        return 0
    return int(_git("rev-list", HISTORY_REV, "--count", repo=repo).strip())


def _assert_history_was_scanned(repo: Path, blobs_scanned: int, blobs_selected: int) -> int:
    """Refuse to pass on a repository that was not actually read.

    The gitleaks job this replaces reported "no leaks found" over zero commits
    and exited 0. A shallow clone, a refused work tree and an empty repository
    all land in this branch instead of in a green check.

    "Not actually read" is not only the zero case. A regression that made the
    enumeration or the scan loop drop most of what it selected — a widened
    `exclude:` regex, a `cat-file --batch-check` format change, a swallowed
    read error — would leave a green gate having looked at a handful of files.
    So the scanned count is compared against the selected count and any
    shortfall is a failure, which is what the module docstring claims.
    """
    commits = _commit_count(repo)
    if commits == 0:
        raise ScanUntrustworthy(
            "git reports zero commits. Either this is not a repository with "
            "history or the checkout is shallow (CI needs fetch-depth: 0)."
        )
    if blobs_scanned == 0:
        raise ScanUntrustworthy(
            f"git reports {commits} commits but not one file version was scanned. "
            "The scan read nothing and its result means nothing."
        )
    if blobs_scanned != blobs_selected:
        raise ScanUntrustworthy(
            f"{blobs_selected} in-scope file versions were selected but "
            f"{blobs_scanned} were scanned. The scan skipped part of what it "
            "chose to read, so its result does not cover the repository."
        )
    return commits


class _BlobReader:
    """One long-lived `git cat-file --batch` instead of a process per blob.

    This repository has roughly four thousand in-scope file versions. Spawning
    `git cat-file blob <sha>` for each of them dominated the run; one batch
    process reading from a pipe is the same bytes without the process churn.
    """

    def __init__(self, repo: Path) -> None:
        self._repo = repo
        self._process: subprocess.Popen[bytes] | None = None

    def __enter__(self) -> _BlobReader:
        self._process = subprocess.Popen(
            ["git", "-C", str(self._repo), "cat-file", "--batch"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        return self

    def __exit__(self, *exc: object) -> None:
        process = self._process
        self._process = None
        if process is None:
            return
        if process.stdin is not None:
            process.stdin.close()
        process.wait(timeout=30)

    def read(self, sha: str) -> bytes:
        process = self._process
        if process is None or process.stdin is None or process.stdout is None:
            raise ScanUntrustworthy("the blob reader is not running")
        process.stdin.write(f"{sha}\n".encode())
        process.stdin.flush()
        header = process.stdout.readline().decode("utf-8", "replace").split()
        if len(header) != 3 or header[1] != "blob":
            raise ScanUntrustworthy(
                f"`git cat-file --batch` answered {header!r} for {sha}; expected a blob"
            )
        size = int(header[2])
        chunks: list[bytes] = []
        remaining = size
        while remaining > 0:
            chunk = process.stdout.read(remaining)
            if not chunk:
                raise ScanUntrustworthy(
                    f"`git cat-file --batch` ended mid-blob for {sha}; "
                    f"{remaining} of {size} bytes missing"
                )
            chunks.append(chunk)
            remaining -= len(chunk)
        process.stdout.read(1)  # git writes a trailing newline after the payload
        return b"".join(chunks)


# One planted line per plugin class the gate depends on, with the finding type
# each must produce. Declared here and resolved by the canary rather than
# written into it, so arming a plugin in `.secrets.baseline` and proving it
# loads are one edit apart, not one rewrite apart.
#
# Every value is assembled from parts so that this file does not itself contain
# a credential-shaped string — it is scanned by the gate it implements.
# "Anthropic API Key" is the custom plugin from `scripts/secret_plugins/`;
# the other two ship with detect-secrets and were armed for board CORE #230.
# Covering only the custom one, as the first version of this did, would let
# `Base64HighEntropyString` silently fail to arm and still show a green gate.
# The base64 run is ENCODED here rather than written out. Pasted as a literal,
# it tripped Base64HighEntropyString in this very file and failed the
# working-tree gate — which is the canary working, and the right fix is to stop
# the file containing the shape, not to record it in `.secrets.baseline`.
_CANARY_QUOTE = chr(34)
_CANARY_PLAINTEXT = b"hovercraft-full-of-eels-9999-7777-not-a-credential"

CANARY_LINES: tuple[tuple[str, str], ...] = (
    ("Anthropic API Key", "sk-ant-api03-" + ("CANARY" * 16)[:93] + "AA"),
    (
        "Base64 High Entropy String",
        "blob = "
        + _CANARY_QUOTE
        + base64.b64encode(_CANARY_PLAINTEXT).decode("ascii")
        + _CANARY_QUOTE,
    ),
    (
        "Secret Keyword",
        "api" + "_key = " + _CANARY_QUOTE + "hunter2hunter2hunter2" + _CANARY_QUOTE,
    ),
)


def _assert_the_scanner_can_see_a_secret(root: Path) -> None:
    """Plant a fabricated secret per armed plugin and require the scan to find each.

    ``scan_file`` reports "no secrets" both when a file is clean and when it
    could not read the file, loaded no plugins, or was handed a path relative
    to the wrong directory — all three of which were live bugs while this was
    being written, and all three look exactly like a green check. This canary
    makes the difference observable: if the machinery cannot find a secret it
    was just handed, the run is untrustworthy rather than clean.

    One line per plugin class, not one in total: the custom Anthropic plugin
    failing to load and `Base64HighEntropyString` failing to arm are different
    faults with the same symptom, and board CORE #230 is only closed if both
    are working.
    """
    canary = root / ".cna-history-scan-canary.txt"
    canary.write_text(nl_join(value for _, value in CANARY_LINES), encoding="utf-8")
    try:
        types = {secret.type for secret in scan_file(canary.name)}
    finally:
        canary.unlink()
    missing = [expected for expected, _ in CANARY_LINES if expected not in types]
    if missing:
        raise ScanUntrustworthy(
            f"the scanner did not detect {missing} planted in its own temp tree "
            f"(saw {sorted(types) or 'nothing'}). Its plugins, its filters or "
            "its file access are broken, so a clean result would mean nothing."
        )


def scan_history(repo: Path = REPO_ROOT) -> tuple[list[HistoryFinding], dict[str, int]]:
    """Return every secret found in any version of any in-scope file."""
    settings = load_scan_settings()
    excluded = load_path_exclusion()
    blobs, excluded_count, oversized = enumerate_history_blobs(repo, excluded)

    findings: dict[tuple[str, str, str], HistoryFinding] = {}
    scanned = 0

    with tempfile.TemporaryDirectory(prefix="cna-history-scan-") as tmp:
        root = Path(tmp)
        # `scan_file` takes a path and opens it relative to the working
        # directory, and it swallows a read failure as "no secrets here". Run
        # from inside the temp tree so the paths it is given are the
        # repository-relative ones every `filename`-aware filter expects.
        with contextlib.chdir(root), transient_settings(settings), _BlobReader(repo) as reader:
            _assert_the_scanner_can_see_a_secret(root)
            for sha, path in blobs:
                # Materialise under the real repository-relative path: both the
                # filetype detection and every `filename`-aware baseline filter
                # read the path, so a flat temp name would change the verdict.
                target = root / path
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(reader.read(sha))
                except OSError as exc:
                    # History holds paths that were a file in one commit and a
                    # directory in another, and names and depths the host
                    # filesystem may refuse. Unguarded, those escaped as a
                    # traceback and exit 1 — the exit code reserved for "a new
                    # secret was found", so an infrastructure failure read as a
                    # finding. It is "I could not look", which is exit 2.
                    #
                    # Not solved with a per-blob subdirectory: `scan_file`
                    # resolves its argument against the working directory, which
                    # is this root, so moving the file deeper makes every path
                    # unreadable and every scan silently clean.
                    raise ScanUntrustworthy(
                        f"could not materialise blob {sha} at {path}: {exc}"
                    ) from exc
                scanned += 1
                for secret in scan_file(str(target.relative_to(root))):
                    finding = HistoryFinding(
                        path=path,
                        secret_type=secret.type,
                        hashed_secret=secret.secret_hash,
                        blob=sha,
                    )
                    findings.setdefault(finding.key(), finding)
                target.unlink()

    commits = _assert_history_was_scanned(repo, scanned, len(blobs))
    coverage = {
        "commits": commits,
        "file_versions_scanned": scanned,
        "paths_excluded": excluded_count,
        "blobs_oversized": oversized,
    }
    return sorted(findings.values()), coverage


def _write_history_baseline(findings: list[HistoryFinding], path: Path) -> None:
    """Rewrite the allowlist, preserving the human audit already recorded in it.

    The `audit` block is a person's classification of every row and is the
    only thing that makes the file reviewable. Regenerating must not silently
    drop it, so it is carried over and the caller is told to re-audit.
    """
    existing: dict[str, Any] = {}
    if path.is_file():
        existing = json.loads(path.read_text(encoding="utf-8"))
    payload: dict[str, Any] = {
        "note": existing.get(
            "note",
            "Secrets found in git history, audited and accepted. History cannot be "
            "rewritten in place, so these are recorded once here and "
            "scripts/ci/scan_git_history_secrets.py fails only on something new. "
            "Adding a row means accepting it: a real credential belongs in a "
            "rotation, not in this file.",
        ),
        "audit": existing.get("audit", []),
        "results": [
            {
                "path": f.path,
                "type": f.secret_type,
                "hashed_secret": f.hashed_secret,
                "blob": f.blob,
            }
            for f in findings
        ],
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8", newline="\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan git history for secrets.")
    parser.add_argument("--repo", type=Path, default=REPO_ROOT)
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help="rewrite .secrets.history-baseline.json from this run; audit the diff",
    )
    args = parser.parse_args(argv)

    try:
        findings, coverage = scan_history(args.repo)
    except ScanUntrustworthy as exc:
        print(f"ERROR: git-history secret scan is not trustworthy: {exc}", file=sys.stderr)
        return 2

    print(
        f"Scanned {coverage['file_versions_scanned']} file versions across "
        f"{coverage['commits']} commits "
        f"({coverage['paths_excluded']} path-excluded, "
        f"{coverage['blobs_oversized']} oversized)."
    )
    for limitation in HISTORY_SCAN_LIMITATIONS:
        print(f"  not covered: {limitation}")

    if args.write_baseline:
        _write_history_baseline(findings, HISTORY_BASELINE)
        print(f"Wrote {len(findings)} finding(s) to {HISTORY_BASELINE.name}.")
        return 0

    allowlisted = load_history_allowlist()
    new = [f for f in findings if f.key() not in allowlisted]
    if new:
        print(
            f"\nERROR: {len(new)} secret(s) in git history are not in {HISTORY_BASELINE.name}:",
            file=sys.stderr,
        )
        for f in new:
            print(
                f"  {f.path}: {f.secret_type} ({f.hashed_secret}) in blob {f.blob}",
                file=sys.stderr,
            )
        print(
            "\nIf the credential is real, rotate it first. Only then record it with "
            "`python scripts/ci/scan_git_history_secrets.py --write-baseline`.",
            file=sys.stderr,
        )
        return 1

    print(f"No new secrets in history ({len(allowlisted)} previously audited).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
