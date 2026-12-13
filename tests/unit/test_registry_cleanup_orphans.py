"""370 must prune a cosign signature only together with its subject (T-718).

cosign stores a signature and an attestation as ordinary TAGS derived from the
subject image's digest (`sha256-<hex>.sig`, `sha256-<hex>.att`). Nothing that
lists the repository can tell them from image tags, so when 370 deletes the
image they are left behind forever. The pass added to 370 reclaims them — and
the only interesting thing about it is what it refuses to do: deleting the
signature of an image that is still published would break the appliances'
pre-deploy verification (CLAUDE.md contract item 5) with no way back, because a
keyless signature cannot be regenerated without re-running the build.

Two layers, proving different things:

* The structural tests read the workflow and assert the pass exists, runs after
  the deletions, recognises the real suffixes, consults the deployment
  catalog's `digests{}`, and keeps a grace window.
* The behavioural tests extract the shell and run it under a real bash against
  a fake `docker`-Hub `curl` and the real `jq`. That proves the guards actually
  hold: a signature whose subject is alive survives, a listing that resolves no
  live digest at all aborts the pass, and only genuine orphans are deleted.

They need `jq`, which a Windows checkout does not have; there the behavioural
layer skips and the evidence is collected in CI (and, for this change, in a
`python:3.13-slim` container). A skip is not a pass.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.unit.shell_support import BASH, assert_bash_available, needs_bash

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "370-registry-cleanup.yml"

ORPHAN_MARKER = "# ── Orphaned cosign signatures and attestations (T-718)"
GRACE_HOURS = 24

# The transformation under test, as the cosign signature specification states it:
# replace the digest's ':' with '-' and append the suffix.
SUBJECT_HEX = "ab" * 32
LIVE_HEX = "cd" * 32


def derived(hex_digest: str, suffix: str) -> str:
    return f"sha256-{hex_digest}.{suffix}"


def cleanup_step_script() -> str:
    """The `run:` body of the one step that deletes tags."""
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = document["jobs"]["cleanup"]["steps"]
    pruning = [s for s in steps if str(s.get("name", "")).startswith("Prune stale")]
    assert len(pruning) == 1, f"expected exactly one prune step, found {len(pruning)}"
    return pruning[0]["run"]


def orphan_block() -> str:
    script = cleanup_step_script()
    assert ORPHAN_MARKER in script, "the orphan-pruning pass's marker comment has moved"
    return script[script.index(ORPHAN_MARKER) :]


def fetch_function() -> str:
    script = cleanup_step_script()
    start = script.index("fetch_all_tags() {")
    end = script.index("\n}\n", start) + len("\n}\n")
    return script[start:end]


# ── Structural ───────────────────────────────────────────────────────────────
class TestTheWorkflowDeclaresTheOrphanPass:
    def test_the_pass_exists_and_runs_after_the_tag_deletions(self):
        script = cleanup_step_script()
        last_image_delete = script.rindex("deleting: $tag")
        assert script.index(ORPHAN_MARKER) > last_image_delete, (
            "the orphan pass reads the registry before the image tags are deleted, so "
            "the signatures it was added to reclaim still look live"
        )

    def test_the_derived_tag_pattern_is_the_documented_one(self):
        block = orphan_block()
        declared = re.search(r"DERIVED_TAG_RE='([^']+)'", block)
        assert declared, "DERIVED_TAG_RE is not declared as a literal in the orphan pass"
        pattern = re.compile(declared.group(1))
        for suffix in ("sig", "att", "sbom"):
            assert pattern.match(derived(SUBJECT_HEX, suffix)), (
                f"the pattern does not recognise a cosign .{suffix} tag, so that "
                "artifact is both never pruned and mistaken for an image tag"
            )
        for not_derived in (
            "latest",
            "web-latest",
            "api-sha-b3cb0ef",
            "sha-b3cb0ef",
            f"sha256-{SUBJECT_HEX}",  # a bare digest tag is not a cosign artifact
            f"prefix-sha256-{SUBJECT_HEX}.sig",
            f"sha256-{SUBJECT_HEX}.sig.bak",
        ):
            assert not pattern.match(not_derived), (
                f"'{not_derived}' is treated as a cosign artifact; the pattern must be "
                "anchored to the exact derived form or this pass deletes image tags"
            )

    def test_the_component_patterns_still_cannot_match_a_derived_tag(self):
        # The main retention loop has no subject check at all; its only defence
        # is that a cosign tag does not look like a SHA tag.
        script = cleanup_step_script()
        patterns = re.findall(r'\["[a-z]+"\]="(\^[^"]+)"', script)
        assert len(patterns) == 5, f"expected five component patterns, found {patterns}"
        for suffix in ("sig", "att", "sbom"):
            name = derived(SUBJECT_HEX, suffix)
            for pattern in patterns:
                assert not re.match(pattern, name), (
                    f"component pattern {pattern} matches {name}; the retention loop "
                    "would delete a signature without ever looking at its subject"
                )

    def test_a_grace_window_protects_a_publish_in_flight(self):
        document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        assert int(document["env"]["ORPHAN_GRACE_HOURS"]) >= 1, (
            "without a grace window, 370 running between 200's sign and tag steps "
            "deletes the signature of the build that is publishing right now"
        )
        assert "GRACE_SECONDS" in orphan_block()

    def test_the_subject_must_be_absent_from_two_independent_listings(self):
        block = orphan_block()
        assert block.count("fetch_all_tags ") >= 2, (
            "only one listing is taken, so a publish landing during the pass is invisible to it"
        )
        assert "comm -12" in block, (
            "the two listings are not intersected; a tag only one of them calls "
            "orphaned must not be deleted"
        )

    def test_the_deployment_catalog_digests_are_treated_as_live(self):
        block = orphan_block()
        assert ".deployment-catalog/latest-build.json" in block
        assert ".digests" in block, (
            "the catalog's digests{} is what the appliances actually pull; a signature "
            "for one of them must survive even when its tag has aged out"
        )

    def test_an_empty_live_digest_set_aborts_instead_of_deleting_everything(self):
        block = orphan_block()
        assert "refusing to prune any signature" in block, (
            "a listing that resolves no live digests means the listing is wrong, not "
            "that every signature is orphaned"
        )

    def test_an_image_tag_without_a_digest_aborts_the_pass(self):
        block = orphan_block()
        assert "no signature can be judged orphaned" in block, (
            "an image tag the listing gave no digest for is a hole in the live set; "
            "some subject would look orphaned purely because its tag went unread"
        )

    def test_the_cosign_convention_is_sourced_next_to_the_code(self):
        block = orphan_block()
        assert "specs/SIGNATURE_SPEC.md" in block, (
            "the suffix convention must cite the cosign specification it came from"
        )
        assert "2026-12-12" in block, "the date the convention was verified is not recorded"


# ── Behavioural ──────────────────────────────────────────────────────────────
HARNESS = """
set -euo pipefail
PATH="$FAKE_BIN:$PATH"
DOCKERHUB_NAMESPACE="ns"
REPO="cna"
TOKEN="fake-token"
KEEP=10
KEPT=0
DELETED=0

{fetch}
{orphans}
echo "ORPHAN-PASS-FINISHED"
"""


def _tag(name: str, digest: str, age_hours: float) -> dict:
    # `date -u -d` parses this; the exact clock does not matter, only the offset.
    return {
        "name": name,
        "digest": digest,
        "last_updated": f"-{age_hours} hours",
    }


def _fake_curl(bin_dir: Path, snapshots: list[list[dict]]) -> None:
    """A `curl` that serves one canned tag page per GET and logs each DELETE.

    `last_updated` is handed through as a `date -d` offset so a tag's age is
    relative to the moment the test runs rather than to a frozen timestamp.
    """
    pages = bin_dir / "pages"
    pages.mkdir()
    for index, snapshot in enumerate(snapshots, start=1):
        results = [
            {"name": t["name"], "digest": t["digest"], "last_updated": t["last_updated"]}
            for t in snapshot
        ]
        (pages / f"page_{index}.json").write_text(
            json.dumps({"next": None, "results": results}), encoding="utf-8", newline="\n"
        )
    script = bin_dir / "curl"
    script.write_text(
        f"""#!/usr/bin/env bash
set -u
PAGES="{pages.as_posix()}"
for a in "$@"; do
  if [ "$a" = "DELETE" ]; then
    url="${{@: -1}}"
    tag="${{url%/}}"
    echo "${{tag##*/}}" >> "$DELETE_LOG"
    printf '  -> HTTP 204\\n'
    exit 0
  fi
done
n=0
[ -f "$CALL_COUNT" ] && n=$(cat "$CALL_COUNT")
n=$((n + 1))
echo "$n" > "$CALL_COUNT"
page="$PAGES/page_$n.json"
[ -f "$page" ] || page=$(ls "$PAGES"/page_*.json | sort -V | tail -n1)
# Resolve the relative ages the test asked for into real timestamps.
jq -c '.results |= map(.last_updated |= (. as $o | (now + ($o | ltrimstr("-") | ltrimstr(" ") | split(" ")[0] | tonumber) * -3600) | todate))' "$page"
printf '200\\n'
""",
        encoding="utf-8",
        newline="\n",
    )
    script.chmod(0o755)


def run_orphan_pass(
    tmp_path: Path,
    snapshots: list[list[dict]],
    *,
    catalog: dict | None = None,
    dry_run: bool = False,
) -> tuple[subprocess.CompletedProcess, list[str]]:
    assert_bash_available()
    if shutil.which("jq") is None:
        if os.environ.get("CI"):
            pytest.fail("jq must be available under CI")
        pytest.skip("jq is required (this is an error under CI)")

    workdir = tmp_path / "work"
    workdir.mkdir()
    if catalog is not None:
        catalog_dir = workdir / ".deployment-catalog"
        catalog_dir.mkdir()
        (catalog_dir / "latest-build.json").write_text(
            json.dumps(catalog), encoding="utf-8", newline="\n"
        )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _fake_curl(bin_dir, snapshots)

    script_path = tmp_path / "harness.sh"
    script_path.write_text(
        HARNESS.format(fetch=fetch_function(), orphans=orphan_block()),
        encoding="utf-8",
        newline="\n",
    )
    delete_log = tmp_path / "deleted.txt"
    delete_log.write_text("", encoding="utf-8", newline="\n")

    env = {k: v for k, v in os.environ.items() if not k.startswith(("FAKE_", "DELETE_", "CALL_"))}
    env.update(
        {
            "FAKE_BIN": str(bin_dir),
            "DELETE_LOG": delete_log.as_posix(),
            "CALL_COUNT": (tmp_path / "calls.txt").as_posix(),
            "DRY_RUN": "true" if dry_run else "false",
            "ORPHAN_GRACE_HOURS": str(GRACE_HOURS),
        }
    )
    assert BASH is not None
    result = subprocess.run(
        [BASH, str(script_path)],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=workdir,
        env=env,
    )
    deleted = [line.strip() for line in delete_log.read_text(encoding="utf-8").splitlines()]
    return result, [d for d in deleted if d]


OLD = GRACE_HOURS + 48
FRESH = 1


def live_image_tag(age_hours: float = OLD) -> dict:
    return _tag("web-sha-abcdef0", f"sha256:{LIVE_HEX}", age_hours)


@needs_bash
class TestTheOrphanPassActuallyRefuses:
    def test_it_deletes_a_signature_and_attestation_whose_subject_is_gone(self, tmp_path):
        snapshot = [
            live_image_tag(),
            _tag(derived(SUBJECT_HEX, "sig"), "sha256:" + "11" * 32, OLD),
            _tag(derived(SUBJECT_HEX, "att"), "sha256:" + "22" * 32, OLD),
        ]
        result, deleted = run_orphan_pass(tmp_path, [snapshot, snapshot])
        assert result.returncode == 0, result.stdout + result.stderr
        assert sorted(deleted) == sorted(
            [derived(SUBJECT_HEX, "sig"), derived(SUBJECT_HEX, "att")]
        ), result.stdout + result.stderr

    def test_it_never_touches_an_image_tag(self, tmp_path):
        snapshot = [
            live_image_tag(),
            _tag("web-latest", f"sha256:{LIVE_HEX}", OLD),
            _tag("sha-abcdef0", "sha256:" + "33" * 32, OLD),
            _tag(derived(SUBJECT_HEX, "sig"), "sha256:" + "11" * 32, OLD),
        ]
        _result, deleted = run_orphan_pass(tmp_path, [snapshot, snapshot])
        assert deleted == [derived(SUBJECT_HEX, "sig")], deleted

    def test_it_keeps_a_signature_whose_subject_is_still_tagged(self, tmp_path):
        snapshot = [
            live_image_tag(),
            _tag(derived(LIVE_HEX, "sig"), "sha256:" + "11" * 32, OLD),
            _tag(derived(LIVE_HEX, "att"), "sha256:" + "22" * 32, OLD),
        ]
        result, deleted = run_orphan_pass(tmp_path, [snapshot, snapshot])
        assert result.returncode == 0, result.stdout + result.stderr
        assert deleted == [], (
            "the signature of a still-published image was deleted; every appliance's "
            f"pre-deploy verification would now fail:\n{result.stdout}{result.stderr}"
        )

    def test_it_keeps_a_signature_younger_than_the_grace_window(self, tmp_path):
        # 200 pushes a digest, signs it, and tags it afterwards: between those
        # two moments a live image's signature has no tagged subject.
        snapshot = [
            live_image_tag(),
            _tag(derived(SUBJECT_HEX, "sig"), "sha256:" + "11" * 32, FRESH),
        ]
        result, deleted = run_orphan_pass(tmp_path, [snapshot, snapshot])
        assert result.returncode == 0, result.stdout + result.stderr
        assert deleted == [], result.stdout + result.stderr
        assert "younger than" in result.stdout + result.stderr

    def test_it_keeps_a_signature_whose_subject_only_the_catalog_names(self, tmp_path):
        snapshot = [
            live_image_tag(),
            _tag(derived(SUBJECT_HEX, "sig"), "sha256:" + "11" * 32, OLD),
        ]
        catalog = {
            "sha_tag": "sha-abcdef0",
            "digests": {"web": f"docker.io/ns/cna@sha256:{SUBJECT_HEX}"},
        }
        result, deleted = run_orphan_pass(tmp_path, [snapshot, snapshot], catalog=catalog)
        assert result.returncode == 0, result.stdout + result.stderr
        assert deleted == [], (
            "a digest the appliances still pull lost its signature:\n"
            + result.stdout
            + result.stderr
        )

    def test_a_subject_that_reappears_between_the_two_listings_is_spared(self, tmp_path):
        orphan = _tag(derived(SUBJECT_HEX, "sig"), "sha256:" + "11" * 32, OLD)
        first = [live_image_tag(), orphan]
        # A publish landed between the listings and tagged the subject.
        second = [live_image_tag(), orphan, _tag("api-sha-0000001", f"sha256:{SUBJECT_HEX}", OLD)]
        result, deleted = run_orphan_pass(tmp_path, [first, second])
        assert result.returncode == 0, result.stdout + result.stderr
        assert deleted == [], (
            "a signature whose subject was published mid-pass was deleted:\n"
            + result.stdout
            + result.stderr
        )

    def test_a_listing_with_no_live_digest_aborts_the_pass(self, tmp_path):
        # Every tag is a cosign artifact: either the repository holds no images
        # at all, or the listing is wrong. Both mean stop.
        snapshot = [_tag(derived(SUBJECT_HEX, "sig"), "sha256:" + "11" * 32, OLD)]
        result, deleted = run_orphan_pass(tmp_path, [snapshot, snapshot])
        assert result.returncode != 0, (
            "an empty live-digest set was treated as 'everything is orphaned':\n"
            + result.stdout
            + result.stderr
        )
        assert deleted == []
        assert "refusing to prune any signature" in result.stdout + result.stderr

    def test_the_catalog_cannot_rescue_a_listing_that_resolved_no_image(self, tmp_path):
        # The catalog names a handful of digests. If it were allowed to populate
        # the live set, a listing that resolved no image at all would look
        # healthy and every subject outside the catalog would look orphaned.
        snapshot = [_tag(derived(SUBJECT_HEX, "sig"), "sha256:" + "11" * 32, OLD)]
        catalog = {"digests": {"web": f"docker.io/ns/cna@sha256:{LIVE_HEX}"}}
        result, deleted = run_orphan_pass(tmp_path, [snapshot, snapshot], catalog=catalog)
        assert result.returncode != 0, (
            "a broken listing was pruned through because the catalog made the live "
            "set nonempty:\n" + result.stdout + result.stderr
        )
        assert deleted == []
        assert "refusing to prune any signature" in result.stdout + result.stderr

    def test_an_image_tag_the_listing_gave_no_digest_for_aborts_the_pass(self, tmp_path):
        snapshot = [
            live_image_tag(),
            _tag("api-sha-0000001", "", OLD),  # digest missing from the listing
            _tag(derived(SUBJECT_HEX, "sig"), "sha256:" + "11" * 32, OLD),
        ]
        result, deleted = run_orphan_pass(tmp_path, [snapshot, snapshot])
        assert result.returncode != 0, (
            "a hole in the live-digest set was pruned through:\n" + result.stdout + result.stderr
        )
        assert deleted == []
        assert "no signature can be judged orphaned" in result.stdout + result.stderr

    def test_dry_run_deletes_nothing(self, tmp_path):
        snapshot = [
            live_image_tag(),
            _tag(derived(SUBJECT_HEX, "sig"), "sha256:" + "11" * 32, OLD),
        ]
        result, deleted = run_orphan_pass(tmp_path, [snapshot, snapshot], dry_run=True)
        assert result.returncode == 0, result.stdout + result.stderr
        assert deleted == []
        assert "would delete orphaned referrer" in result.stdout


# ── The fail-closed pipeline guard (CORE #225) ───────────────────────────────
# `orphan_candidates` fails closed: it `return 1`s rather than emit a short list when
# the tag listing is unusable, because a short list makes live images look orphaned and
# the pass would delete their cosign signatures — unrecoverable, and it breaks every
# appliance's pre-deploy verification (CLAUDE.md contract item 5).
#
# But both call sites invoke it on the LEFT-HAND SIDE of a pipe:
#
#     orphan_candidates "$SNAPSHOT_A" | sort -u > "$CANDIDATES_A"
#
# A pipeline's exit status is its LAST command's. `sort` succeeds on empty input, so
# without `-o pipefail` the non-zero return is discarded and the step carries on with an
# empty candidate list. The `return 1` would still be fail-closed in the sense that it
# emits nothing — an empty intersection deletes nothing — but the ERROR is swallowed:
# `set -e` never fires, the job goes green, and a broken listing is reported as a clean
# prune. The only thing standing between the two outcomes is one `set -euo pipefail` at
# the top of the step, and nothing asserted it was there.
#
# The call sites are DISCOVERED rather than named by line number, which goes stale the
# first time anyone edits the step above them.

#: Functions that signal failure by return code and must not have it eaten by a pipe.
FAIL_CLOSED_FUNCTIONS = ("orphan_candidates",)


def _shell_options(script: str, before: int) -> set[str]:
    """The `set` options in effect in `script` by character offset `before`.

    `set -euo pipefail`, `set -e`, `set -o pipefail` and `set -eo pipefail` are all
    recognised: the letters of each bundled short option are taken individually, and an
    `-o <name>` pair contributes that name.

    `+` DISABLES, and that is the whole point of tracking state rather than collecting a
    union (CORE #225). `set +o pipefail` — the natural thing to write around a
    `grep -c … | …` that may legitimately return 1 — tokenizes to `["+o", "pipefail"]`,
    which a union-only pass skips entirely while the earlier `set -euo pipefail` keeps
    the guard green. A maintainer who forgets to re-enable it then has the exact
    condition this guard exists to detect, with a passing build. `set +e` is the same
    hole. Both are now removals.
    """
    options: set[str] = set()
    for match in re.finditer(r"^\s*set\s+([^\n#]*)", script[:before], re.MULTILINE):
        words = match.group(1).split()
        index = 0
        while index < len(words):
            word = words[index]
            sign = word[:1]
            if sign not in "-+" or word.startswith("--"):
                index += 1
                continue
            apply = options.add if sign == "-" else options.discard
            if word == f"{sign}o":
                if index + 1 < len(words):
                    apply(words[index + 1])
                    index += 2
                    continue
                # A bare `set -o` / `set +o` only LISTS the options; it changes nothing.
                index += 1
                continue
            for position, letter in enumerate(word[1:], start=1):
                if letter == "o":
                    # `-eo pipefail`: the operand belongs to the `o`, and only a
                    # trailing `o` can take it.
                    if position == len(word) - 1 and index + 1 < len(words):
                        apply(words[index + 1])
                        index += 1
                    continue
                apply(letter)
            index += 1
    return options


def fail_closed_pipeline_findings(script: str) -> list[str]:
    """Every fail-closed function piped without `-e` and `-o pipefail` in effect.

    Empty means clean. A pure function of the script text so the mutation tests below
    can feed it a deliberately broken script; the repository test feeds it the real step.
    """
    findings: list[str] = []
    for name in FAIL_CLOSED_FUNCTIONS:
        definition = re.search(rf"^\s*{re.escape(name)}\(\)\s*\{{", script, re.MULTILINE)
        if definition is None:
            findings.append(f"{name}() is no longer defined in this step")
            continue
        # The same closing-brace convention `fetch_function()` above relies on: the
        # YAML scalar is already dedented, so the function ends at a `}` in column 0.
        end = script.index("\n}\n", definition.start())
        body = script[definition.start() : end]
        if not re.search(r"^\s*return\s+[1-9]", body, re.MULTILINE):
            findings.append(
                f"{name}() no longer signals failure with a non-zero `return`; "
                "either it stopped failing closed, or this guard is looking at the "
                "wrong thing"
            )
        # Call sites on the left of a pipe, outside the definition.
        outside = script[: definition.start()] + " " * (end - definition.start()) + script[end:]
        piped = list(re.finditer(rf"^[ \t]*{re.escape(name)}\b[^\n|]*\|", outside, re.MULTILINE))
        if not piped:
            continue
        for call in piped:
            options = _shell_options(script, call.start())
            missing = sorted({"e", "pipefail"} - options)
            if missing:
                line = script[: call.start()].count("\n") + 1
                findings.append(
                    f"line {line}: `{call.group(0).strip()}` pipes {name}(), whose "
                    f"non-zero return is then discarded because the pipeline's status is "
                    f"`sort`'s. Missing `set` option(s): {', '.join(missing)}"
                )
    return findings


class TestTheFailClosedReturnIsNotEatenByThePipe:
    """CORE #225, deliverable 2."""

    def test_the_guard_has_something_to_find(self) -> None:
        """Discovery, not assumption: the shapes this guard protects still exist."""
        script = cleanup_step_script()
        assert re.search(r"^\s*orphan_candidates\(\)\s*\{", script, re.MULTILINE)
        returns = re.findall(r"^\s*return\s+[1-9]", script, re.MULTILINE)
        assert len(returns) >= 2, f"expected the two fail-closed returns, found {len(returns)}"
        piped = re.findall(r"^[ \t]*orphan_candidates\b[^\n|]*\|", script, re.MULTILINE)
        assert len(piped) == 2, f"expected two piped call sites, found {len(piped)}: {piped}"

    def test_the_step_sets_e_and_pipefail_before_the_piped_call_sites(self) -> None:
        assert fail_closed_pipeline_findings(cleanup_step_script()) == []

    # ── mutations: the guard must be able to fail ────────────────────────────
    def _mutate(self, old: str, new: str) -> str:
        script = cleanup_step_script()
        assert script.count(old) == 1, f"anchor {old!r} matched {script.count(old)} times"
        return script.replace(old, new)

    def test_dropping_pipefail_is_caught(self) -> None:
        findings = fail_closed_pipeline_findings(self._mutate("set -euo pipefail", "set -eu"))
        assert findings, "stripping pipefail left the guard green"
        assert all("pipefail" in f for f in findings), findings

    def test_dropping_errexit_is_caught(self) -> None:
        findings = fail_closed_pipeline_findings(
            self._mutate("set -euo pipefail", "set -uo pipefail")
        )
        assert findings, "stripping -e left the guard green"
        assert all("e" in f.split("option(s): ")[-1] for f in findings), findings

    def test_dropping_the_whole_set_line_is_caught(self) -> None:
        findings = fail_closed_pipeline_findings(self._mutate("set -euo pipefail", ":"))
        assert len(findings) == 2, findings

    def test_disabling_pipefail_again_later_is_caught(self) -> None:
        """`+` disables. A union-only parse calls this green (CORE #225 review, F7).

        `set +o pipefail` is the natural thing to write around a command that may
        legitimately return non-zero inside a pipeline; forgetting to re-enable it
        restores exactly the defect this class exists to detect.
        """
        findings = fail_closed_pipeline_findings(
            self._mutate("set -euo pipefail", "set -euo pipefail\nset +o pipefail")
        )
        assert findings, "a later `set +o pipefail` left the guard green"
        assert all("pipefail" in f for f in findings), findings

    def test_disabling_errexit_again_later_is_caught(self) -> None:
        findings = fail_closed_pipeline_findings(
            self._mutate("set -euo pipefail", "set -euo pipefail\nset +e")
        )
        assert findings, "a later `set +e` left the guard green"

    def test_re_enabling_after_a_disable_is_accepted(self) -> None:
        """The negative control for the two above: state, not a one-way latch."""
        assert (
            fail_closed_pipeline_findings(
                self._mutate(
                    "set -euo pipefail",
                    "set -euo pipefail\nset +o pipefail\nset -o pipefail",
                )
            )
            == []
        )

    def test_removing_the_fail_closed_return_is_caught(self) -> None:
        """The guard protects a `return 1`; if that goes, the guard must notice."""
        script = cleanup_step_script()
        mutated = re.sub(r"^(\s*)return 1$", r"\1return 0", script, flags=re.MULTILINE)
        assert mutated != script
        findings = fail_closed_pipeline_findings(mutated)
        assert any("non-zero `return`" in f for f in findings), findings

    def test_a_clean_fixture_produces_no_findings(self) -> None:
        """The negative control, so the mutations above cannot pass for the wrong reason."""
        assert fail_closed_pipeline_findings(cleanup_step_script()) == []
