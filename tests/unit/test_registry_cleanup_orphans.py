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
        # One per published role (cli, api, web, migrator); the retired worker left in CORE #177.
        assert len(patterns) == 4, f"expected four component patterns, found {patterns}"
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


class TestTheListingMustBeProvedCompleteBeforeItIsBelieved:
    """CORE #233 — two snapshots cannot detect truncation.

    Both listings hit the same endpoint with the same query, so a page set that
    ends early ends early in both and the `comm -12` intersection agrees on the
    wrong answer. Every omitted tag then looks deleted and its cosign signature
    is pruned while the image is still live — unrecoverable, and it breaks the
    appliances' pre-deploy verification and this repository's own
    `390-scan-images` (CLAUDE.md contract items 2 and 5).
    """

    def test_the_walk_is_corroborated_against_the_listings_own_count(self):
        fetch = fetch_function()
        assert ".count" in fetch, (
            "fetch_all_tags() never reads the listing's `count`, so a page set that "
            "ends early is indistinguishable from a complete one"
        )
        assert "Truncated tag listing" in fetch, (
            "nothing in fetch_all_tags() refuses a walk shorter than the listing's "
            "own reported total"
        )
        assert re.search(r'-lt\s+"\$reported_count"', fetch), (
            "the comparison against the reported total is not the fail-closed `walked < count` one"
        )

    def test_a_listing_without_a_count_is_refused_rather_than_trusted(self):
        fetch = fetch_function()
        assert "no usable integer 'count'" in fetch, (
            "a response carrying no usable `count` must abort; silently skipping the "
            "corroboration restores the hole"
        )

    def test_the_count_corroboration_cites_the_documented_schema(self):
        fetch = fetch_function()
        assert "schemas/page" in fetch, (
            "`count` must cite the Docker Hub schema that documents it; `tag_count` on "
            "the legacy repository endpoint is NOT a documented field and must not be "
            "used in its place"
        )
        assert "tag_count" not in cleanup_step_script(), (
            "`tag_count` is undocumented on Docker Hub's repository response; a "
            "fail-closed control must not rest on it"
        )

    def test_a_count_that_is_not_an_integer_is_rejected_before_the_comparison(self):
        """CORE #233 review, F2. `[ 3 -lt 40.0 ]` returns 2, and an `if`
        condition that merely fails does not trip `set -e` — the walk would
        fall through and print its own "corroborated" line. jq preserves the
        literal of a number it did not compute on, so `type == "number"` alone
        admits `40.0` and `4e1`."""
        fetch = fetch_function()
        assert "*[!0-9]*" in fetch, (
            "`count` is checked for JSON type but not for integer SHAPE; a float or "
            "exponent literal makes the comparison error and the guard fail OPEN"
        )

    def test_the_walk_counts_distinct_tags_rather_than_rows(self):
        """CORE #233 review, F3. Offset pagination over a mutating list can
        re-serve one tag and skip another in the same walk, leaving
        `walked == count` with a real hole."""
        fetch = fetch_function()
        assert re.search(r"\[\.\[\]\.name\]\s*\|\s*unique\s*\|\s*length", fetch), (
            "`walked` counts accumulated rows, so a duplicate can pay for a skipped tag"
        )

    def test_a_ceiling_bounds_what_an_undetected_truncation_can_cost(self):
        """Neither completeness check is a proof, so the damage is bounded too."""
        document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        ceiling = int(document["env"]["MAX_ORPHAN_DELETIONS"])
        assert ceiling >= 1
        block = orphan_block()
        assert "MAX_ORPHAN_DELETIONS" in block
        cap = block.index("MAX_ORPHAN_DELETIONS ceiling")
        first_delete = block.index("deleting orphaned referrer")
        assert cap < first_delete, (
            "the ceiling is checked after deletions have already started, which bounds nothing"
        )

    def test_the_absence_of_the_deployment_catalog_is_not_a_skipped_check(self):
        """CORE #233 review, F4: a control that quietly does not run is worse
        than one that is absent, because the build stays green."""
        block = orphan_block()
        assert "latest-build.json is missing" in block
        assert "names no digests" in block

    def test_every_published_digest_must_appear_in_the_listing(self):
        block = orphan_block()
        assert "does not carry every digest the deployment catalog names" in block, (
            "the listing is never cross-checked against .deployment-catalog/"
            "latest-build.json, the one source of truth this repository owns; a "
            "truncated listing that drops a published digest is undetectable"
        )

    def test_the_cross_check_runs_before_the_catalog_joins_the_live_set(self):
        block = orphan_block()
        refusal = block.index("does not carry every digest the deployment catalog names")
        append = block.index('>> "$live"')
        assert refusal < append, (
            "the catalog digests are added to the live set before they are checked "
            "against the listing, which papers over the very hole the check proves"
        )

    def test_the_cross_check_fails_closed_through_the_existing_return(self):
        # It lives inside orphan_candidates(), whose non-zero return the
        # pipeline guard below proves is not swallowed by `| sort -u`.
        block = orphan_block()
        start = block.index("orphan_candidates() {")
        end = block.index("\n}\n", start)
        body = block[start:end]
        assert "does not carry every digest the deployment catalog names" in body, (
            "the cross-check sits outside orphan_candidates(), so its failure is not "
            "covered by the fail-closed pipeline guard"
        )
        returns = re.findall(r"^\s*return\s+[1-9]", body, re.MULTILINE)
        assert len(returns) >= 3, (
            f"expected at least three fail-closed returns in orphan_candidates(), "
            f"found {len(returns)}"
        )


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


class Pages(list):
    """A snapshot served as SEVERAL pages; each element is one page's tags.

    `fetch_all_tags()` reads `count` from the FIRST page only and never again,
    and that is load-bearing: a later page's count is a second reading of the
    same number, so re-reading it would let a walk that stopped early look
    corroborated. Nothing could test that while every fixture page carried
    `"next": null`.
    """


#: As a `counts` entry: serve the page with no `count` field at all.
OMIT = "omit"


def _fake_curl(
    bin_dir: Path,
    snapshots: list[list[dict] | Pages],
    counts: list[object] | None = None,
) -> None:
    """A `curl` that serves one canned tag page per GET and logs each DELETE.

    `last_updated` is handed through as a `date -d` offset so a tag's age is
    relative to the moment the test runs rather than to a frozen timestamp.

    Each page carries Docker Hub's documented `paginated_tags` shape — the
    shared `page` schema (`count`, `next`, `previous`) plus `results`. `count`
    defaults to the total number of results the snapshot serves, i.e. a
    complete listing. `counts[i]` overrides it for snapshot `i`: a LARGER value
    is the truncated page set this fixture exists to exercise (CORE #233), a
    non-integer is the fail-open shape of F2, `OMIT` removes the field, and a
    LIST gives one value per page of a `Pages` snapshot.
    """
    pages = bin_dir / "pages"
    pages.mkdir()
    counts = list(counts or [])
    served = 0
    for index, snapshot in enumerate(snapshots):
        sheets = list(snapshot) if isinstance(snapshot, Pages) else [list(snapshot)]
        total = sum(len(sheet) for sheet in sheets)
        spec = counts[index] if index < len(counts) else None
        per_page = list(spec) if isinstance(spec, list) else [spec] * len(sheets)
        for sheet_index, sheet in enumerate(sheets):
            served += 1
            page: dict = {
                # The fake serves one page per GET in order, so `next` only has
                # to be truthy for the walk to continue.
                "next": None if sheet_index == len(sheets) - 1 else "https://hub.docker.com/next",
                "previous": None,
                "results": [
                    {"name": t["name"], "digest": t["digest"], "last_updated": t["last_updated"]}
                    for t in sheet
                ],
            }
            count = per_page[sheet_index] if sheet_index < len(per_page) else None
            if count is None:
                count = total
            if count != OMIT:
                page["count"] = count
            (pages / f"page_{served}.json").write_text(
                json.dumps(page), encoding="utf-8", newline="\n"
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


#: `catalog=NO_CATALOG` writes no manifest at all; the default writes one the
#: default listing satisfies, because `orphan_candidates()` now refuses to run
#: without one (CORE #233 review, F4).
NO_CATALOG = "no-catalog"


def default_catalog() -> dict:
    return {"digests": {"web": f"docker.io/ns/cna@sha256:{LIVE_HEX}"}}


def run_orphan_pass(
    tmp_path: Path,
    snapshots: list[list[dict] | Pages],
    *,
    catalog: dict | str | None = None,
    dry_run: bool = False,
    counts: list[object] | None = None,
    max_orphan_deletions: int = 200,
) -> tuple[subprocess.CompletedProcess, list[str]]:
    assert_bash_available()
    if shutil.which("jq") is None:
        if os.environ.get("CI"):
            pytest.fail("jq must be available under CI")
        pytest.skip("jq is required (this is an error under CI)")

    workdir = tmp_path / "work"
    workdir.mkdir()
    if catalog is None:
        catalog = default_catalog()
    if catalog != NO_CATALOG:
        catalog_dir = workdir / ".deployment-catalog"
        catalog_dir.mkdir()
        (catalog_dir / "latest-build.json").write_text(
            json.dumps(catalog), encoding="utf-8", newline="\n"
        )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _fake_curl(bin_dir, snapshots, counts)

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
            "MAX_ORPHAN_DELETIONS": str(max_orphan_deletions),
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

    def test_a_catalog_digest_the_listing_does_not_carry_aborts_the_pass(self, tmp_path):
        """CORE #233. Was: "keeps a signature whose subject only the catalog names".

        The signature still survives — that property is unchanged and still
        asserted below — but the pass now stops instead of pruning around it.
        Every tag carrying a catalog digest is in PROTECTED_DEPLOYED or
        PROTECTED_RAW, so this step never removes one; a listing that does not
        carry the digest is therefore an incomplete listing, and nothing else
        it says about what is orphaned can be believed either.
        """
        snapshot = [
            live_image_tag(),
            _tag(derived(SUBJECT_HEX, "sig"), "sha256:" + "11" * 32, OLD),
        ]
        catalog = {
            "sha_tag": "sha-abcdef0",
            "digests": {"web": f"docker.io/ns/cna@sha256:{SUBJECT_HEX}"},
        }
        result, deleted = run_orphan_pass(tmp_path, [snapshot, snapshot], catalog=catalog)
        assert deleted == [], (
            "a digest the appliances still pull lost its signature:\n"
            + result.stdout
            + result.stderr
        )
        assert result.returncode != 0, (
            "the listing was missing a digest this repository published, and the pass "
            "carried on pruning anyway:\n" + result.stdout + result.stderr
        )
        assert "does not carry every digest the deployment catalog names" in (
            result.stdout + result.stderr
        )

    def test_a_catalog_whose_digests_the_listing_carries_does_not_block_the_pass(self, tmp_path):
        """The negative control for the check above: it must not fire on a good listing."""
        snapshot = [
            live_image_tag(),  # carries sha256:<LIVE_HEX>, which the catalog names
            _tag(derived(SUBJECT_HEX, "sig"), "sha256:" + "11" * 32, OLD),
        ]
        catalog = {"digests": {"web": f"docker.io/ns/cna@sha256:{LIVE_HEX}"}}
        result, deleted = run_orphan_pass(tmp_path, [snapshot, snapshot], catalog=catalog)
        assert result.returncode == 0, result.stdout + result.stderr
        assert deleted == [derived(SUBJECT_HEX, "sig")], result.stdout + result.stderr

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

    # ── CORE #233: a short but internally consistent listing ────────────────
    def test_a_truncated_but_well_formed_listing_aborts_the_pass(self, tmp_path):
        """The hole #233 names: HTTP 200, `"next": null`, every tag well-formed.

        Nothing in the empty-listing or undigested-tag guards fires, and the two
        snapshots truncate identically, so `comm -12` agrees on the wrong answer.
        The only signal the response offers is its own `count`.
        """
        snapshot = [
            live_image_tag(),
            _tag(derived(SUBJECT_HEX, "sig"), "sha256:" + "11" * 32, OLD),
            _tag(derived(SUBJECT_HEX, "att"), "sha256:" + "22" * 32, OLD),
        ]
        # The repository really holds 40 tags; the page set served 3 of them.
        result, deleted = run_orphan_pass(tmp_path, [snapshot, snapshot], counts=[40, 40])
        assert deleted == [], (
            "signatures were pruned from a listing that admitted it was short; the "
            f"subject images are still live and deployed:\n{result.stdout}{result.stderr}"
        )
        assert result.returncode != 0, result.stdout + result.stderr
        assert "Truncated tag listing" in result.stdout + result.stderr

    def test_only_the_second_listing_being_truncated_also_aborts(self, tmp_path):
        """Both listings are walked before anything is deleted, so either one suffices."""
        snapshot = [
            live_image_tag(),
            _tag(derived(SUBJECT_HEX, "sig"), "sha256:" + "11" * 32, OLD),
        ]
        result, deleted = run_orphan_pass(tmp_path, [snapshot, snapshot], counts=[2, 40])
        assert deleted == [], result.stdout + result.stderr
        assert result.returncode != 0, result.stdout + result.stderr

    def test_a_listing_with_no_count_at_all_aborts(self, tmp_path):
        """An uncorroborable listing is not a corroborated one."""
        snapshot = [
            live_image_tag(),
            _tag(derived(SUBJECT_HEX, "sig"), "sha256:" + "11" * 32, OLD),
        ]
        result, deleted = run_orphan_pass(tmp_path, [snapshot, snapshot], counts=[OMIT, OMIT])
        assert deleted == [], result.stdout + result.stderr
        assert result.returncode != 0, result.stdout + result.stderr
        assert "no usable integer 'count'" in result.stdout + result.stderr

    def test_walking_more_tags_than_count_reports_is_allowed(self, tmp_path):
        """A publish landing mid-walk adds a tag; that direction is benign.

        Failing closed on it would break the pass every time 200-build-images
        ran alongside the weekly schedule.
        """
        snapshot = [
            live_image_tag(),
            _tag(derived(SUBJECT_HEX, "sig"), "sha256:" + "11" * 32, OLD),
        ]
        result, deleted = run_orphan_pass(tmp_path, [snapshot, snapshot], counts=[1, 1])
        assert result.returncode == 0, result.stdout + result.stderr
        assert deleted == [derived(SUBJECT_HEX, "sig")], result.stdout + result.stderr

    def test_count_is_read_from_the_first_page_and_never_re_read(self, tmp_path):
        """CORE #233 review: the most valuable missing case.

        Page 1 reports the truth (4 tags exist). Page 2 reports only what it
        served. A walk that re-read `count` from the last page would compare 3
        against 2, call itself corroborated and prune. Reading the first page's
        count is what makes the short walk visible.
        """
        snapshot = Pages(
            [
                [live_image_tag(), _tag(derived(SUBJECT_HEX, "sig"), "sha256:" + "11" * 32, OLD)],
                [_tag(derived(SUBJECT_HEX, "att"), "sha256:" + "22" * 32, OLD)],
            ]
        )
        result, deleted = run_orphan_pass(tmp_path, [snapshot, snapshot], counts=[[4, 2], [4, 2]])
        assert deleted == [], result.stdout + result.stderr
        assert result.returncode != 0, (
            "the last page's count masked a walk that stopped early:\n"
            + result.stdout
            + result.stderr
        )
        assert "Truncated tag listing" in result.stdout + result.stderr

    def test_a_complete_multi_page_walk_is_accepted(self, tmp_path):
        """The negative control for the case above: pagination itself still works."""
        snapshot = Pages(
            [
                [live_image_tag(), _tag(derived(SUBJECT_HEX, "sig"), "sha256:" + "11" * 32, OLD)],
                [_tag(derived(SUBJECT_HEX, "att"), "sha256:" + "22" * 32, OLD)],
            ]
        )
        result, deleted = run_orphan_pass(tmp_path, [snapshot, snapshot])
        assert result.returncode == 0, result.stdout + result.stderr
        assert sorted(deleted) == sorted(
            [derived(SUBJECT_HEX, "sig"), derived(SUBJECT_HEX, "att")]
        ), result.stdout + result.stderr

    def test_a_duplicated_row_cannot_pay_for_a_skipped_tag(self, tmp_path):
        """CORE #233 review, F3. Both pages re-serve the same image tag, so the
        accumulated array has 3 rows against a reported count of 3 — but only 2
        distinct tags were ever seen."""
        repeated = live_image_tag()
        snapshot = Pages(
            [
                [repeated, _tag(derived(SUBJECT_HEX, "sig"), "sha256:" + "11" * 32, OLD)],
                [repeated],
            ]
        )
        result, deleted = run_orphan_pass(tmp_path, [snapshot, snapshot], counts=[[3, 3], [3, 3]])
        assert deleted == [], result.stdout + result.stderr
        assert result.returncode != 0, (
            "a duplicate row inflated the walk past a tag that was never read:\n"
            + result.stdout
            + result.stderr
        )

    def test_a_non_integer_count_does_not_fall_through_as_corroborated(self, tmp_path):
        """CORE #233 review, F2 — the fail-OPEN shape, proven by execution."""
        snapshot = [
            live_image_tag(),
            _tag(derived(SUBJECT_HEX, "sig"), "sha256:" + "11" * 32, OLD),
        ]
        result, deleted = run_orphan_pass(tmp_path, [snapshot, snapshot], counts=[40.0, 40.0])
        assert deleted == [], (
            "`[ 2 -lt 40.0 ]` errored, the `if` was simply false, and the pass pruned "
            f"on a listing it never corroborated:\n{result.stdout}{result.stderr}"
        )
        assert result.returncode != 0, result.stdout + result.stderr
        assert "Tag listing corroborated" not in result.stdout, (
            "a success line was printed for a listing that was never corroborated"
        )
        assert "no usable integer 'count'" in result.stdout + result.stderr

    def test_a_missing_deployment_catalog_aborts_rather_than_skipping_the_check(self, tmp_path):
        """CORE #233 review, F4."""
        snapshot = [
            live_image_tag(),
            _tag(derived(SUBJECT_HEX, "sig"), "sha256:" + "11" * 32, OLD),
        ]
        result, deleted = run_orphan_pass(tmp_path, [snapshot, snapshot], catalog=NO_CATALOG)
        assert deleted == [], result.stdout + result.stderr
        assert result.returncode != 0, (
            "with no manifest the completeness check silently did not run:\n"
            + result.stdout
            + result.stderr
        )
        assert "is missing" in result.stdout + result.stderr

    def test_a_catalog_with_no_digests_aborts_rather_than_skipping_the_check(self, tmp_path):
        """A schema change in 200-build-images must not disable this quietly."""
        snapshot = [
            live_image_tag(),
            _tag(derived(SUBJECT_HEX, "sig"), "sha256:" + "11" * 32, OLD),
        ]
        result, deleted = run_orphan_pass(
            tmp_path, [snapshot, snapshot], catalog={"sha_tag": "sha-abcdef0"}
        )
        assert deleted == [], result.stdout + result.stderr
        assert result.returncode != 0, result.stdout + result.stderr
        assert "names no digests" in result.stdout + result.stderr

    def test_more_orphans_than_the_ceiling_allows_deletes_nothing(self, tmp_path):
        """The backstop for the truncation shapes neither completeness check sees.

        A tail-truncated listing keeps the catalog digests (they are newest, so
        they are on page one) and can carry a matching short `count`. What it
        cannot hide is the size of the result: hundreds of signatures going
        orphaned at once means the listing changed, not the repository.
        """
        orphans = [
            _tag(derived(f"{index:064x}", "sig"), "sha256:" + "11" * 32, OLD) for index in range(5)
        ]
        snapshot = [live_image_tag(), *orphans]
        result, deleted = run_orphan_pass(tmp_path, [snapshot, snapshot], max_orphan_deletions=4)
        assert deleted == [], (
            "the ceiling did not stop a mass deletion:\n" + result.stdout + result.stderr
        )
        assert result.returncode != 0, result.stdout + result.stderr
        assert "MAX_ORPHAN_DELETIONS ceiling" in result.stdout + result.stderr

    def test_exactly_the_ceiling_is_still_deleted(self, tmp_path):
        """The negative control: the ceiling is a ceiling, not an off-by-one tripwire."""
        orphans = [
            _tag(derived(f"{index:064x}", "sig"), "sha256:" + "11" * 32, OLD) for index in range(5)
        ]
        snapshot = [live_image_tag(), *orphans]
        result, deleted = run_orphan_pass(tmp_path, [snapshot, snapshot], max_orphan_deletions=5)
        assert result.returncode == 0, result.stdout + result.stderr
        assert len(deleted) == 5, result.stdout + result.stderr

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
#: `fetch_all_tags` joined them with CORE #233: it gained two `exit 1` aborts, which
#: are correct only while every call site is a plain command. Piped, `exit` would end
#: the subshell alone — the same hazard this guard was built for.
FAIL_CLOSED_FUNCTIONS = ("orphan_candidates", "fetch_all_tags")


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
        if not re.search(r"^\s*(?:return|exit)\s+[1-9]", body, re.MULTILINE):
            findings.append(
                f"{name}() no longer signals failure with a non-zero `return` or `exit`; "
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


# ── A refusal has to be visible, and has to say what to do (CORE #241) ───────
REFUSAL_BLOCK_MARKER = "# ── Refusal modes: what a red 370 means"

# The four ways 370 refuses to prune. Each is the substring that identifies the
# refusal in the log, so these double as the contract between the ``::error::``
# text and the runbook that explains it.
REFUSALS = (
    "no usable integer 'count'",
    "Truncated tag listing",
    "does not carry every digest the deployment catalog names",
    "MAX_ORPHAN_DELETIONS ceiling",
)


def workflow_document() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def refusal_modes_block() -> str:
    """The operator runbook that lives above `on:` in the workflow."""
    text = WORKFLOW.read_text(encoding="utf-8")
    assert REFUSAL_BLOCK_MARKER in text, (
        "the refusal-modes runbook block has gone from 370; CLAUDE.md allows no "
        "markdown file to hold it instead, so it has to stay beside the guards"
    )
    start = text.index(REFUSAL_BLOCK_MARKER)
    return text[start : text.index("\non:", start)]


def error_lines_mentioning(refusal: str) -> list[str]:
    return [
        line
        for line in cleanup_step_script().splitlines()
        if refusal in line and "::error::" in line
    ]


class TestEveryRefusalSaysWhatItMeansAndWhatToDo:
    """CORE #241 item 1.

    #240 turned a wrong prune (green) into a refusal (red). That is the right
    trade, but a weekly scheduled job that fails closed and pages nobody is a
    new failure mode of its own. Each refusal therefore has to carry its
    operator meaning where it is actually read: in the log line, and in a
    runbook next to the guard. A new markdown file is not an option here —
    `scripts/validate_documentation_model.py` enforces that.
    """

    @pytest.mark.parametrize("refusal", REFUSALS)
    def test_the_runbook_covers_the_refusal(self, refusal: str) -> None:
        assert refusal in refusal_modes_block(), (
            f"the refusal {refusal!r} can stop a weekly run with nothing saying what "
            "it means or what an operator should do about it"
        )

    @pytest.mark.parametrize("refusal", REFUSALS)
    def test_the_runbook_entry_names_an_action(self, refusal: str) -> None:
        block = refusal_modes_block()
        entry = block[block.index(refusal) :]
        # Each entry ends where the next numbered one begins.
        following = re.search(r"\n# \d\. ", entry)
        if following:
            entry = entry[: following.start()]
        assert "DO:" in entry, (
            f"the runbook explains {refusal!r} but never says what to DO; an "
            "explanation without an action leaves the job red and the operator guessing"
        )
        assert "DO NOT:" in entry, (
            f"{refusal!r} has no DO NOT, so the tempting wrong fix — widening the "
            "guard until the run goes green — is left unsaid"
        )

    @pytest.mark.parametrize("refusal", REFUSALS)
    def test_the_log_line_itself_routes_the_reader(self, refusal: str) -> None:
        """The runbook is only useful if the failing log points at it."""
        lines = error_lines_mentioning(refusal)
        assert lines, f"no ::error:: line carries the refusal text {refusal!r}"
        for line in lines:
            assert "OPERATOR:" in line, (
                f"the {refusal!r} error prints no pointer, so an operator reading the "
                "run log alone has no route to the runbook that explains it"
            )

    def test_the_false_alarm_is_labelled_as_one(self) -> None:
        """CORE #241 item 2 is open, and the catalog cross-check is the refusal
        it would make fire on every run. An operator must not go hunting
        Docker Hub for a bug that is in the comparison."""
        block = refusal_modes_block()
        entry = block[block.index("does not carry every digest") :]
        assert "FALSE ALARM" in entry
        assert "CORE #241 item 2" in entry, (
            "the unverified digest-equality assumption is not named at the refusal "
            "it would cause, so the first thing to suspect is not written down"
        )

    def test_the_dry_run_is_offered_as_the_safe_diagnostic(self) -> None:
        block = refusal_modes_block()
        assert "dry_run=true" in block, (
            "a dry run reproduces both completeness refusals with zero deletion risk, "
            "which makes it the first move for three of the four; the runbook must say so"
        )

    def test_the_ceiling_records_the_basis_it_was_chosen_on(self) -> None:
        """CORE #241 item 3. The number may stay a judgement, but it may not
        stay an undocumented one."""
        text = WORKFLOW.read_text(encoding="utf-8")
        basis = text[text.index("BASIS for 200") : text.index("MAX_ORPHAN_DELETIONS: ")]
        assert "could NOT be measured" in basis, (
            "the basis comment must say plainly whether the backlog was measured; an "
            "unlabelled estimate reads as a measurement"
        )
        assert "PREDICTION FROM COMMIT HISTORY" in basis, (
            "the predicted first-run backlog is derived from git history, not observed "
            "on Docker Hub, and has to be labelled as such"
        )
        assert re.search(r"git log .*latest-build manifest", basis), (
            "the basis cites a count but not the command that produces it, so nobody "
            "can re-derive or refute it"
        )


class TestARefusalIsReportedToSomebody:
    """CORE #241 item 1, the alerting half.

    370 is weekly. Before this job, its only signal was the run's own colour —
    and the state it has actually been in since 2026-10-26 is not red but
    SKIPPED, which reports success. A notifier that only handles `failure`
    would have stayed silent through every one of those runs.
    """

    def test_a_job_reports_the_outcome(self) -> None:
        assert "report-outcome" in workflow_document()["jobs"], (
            "nothing reports a refusal; a failed weekly run is the only signal and is "
            "easy to miss for weeks (CORE #241 item 1)"
        )

    def test_the_silent_skip_is_reported_too_and_not_only_the_failure(self) -> None:
        condition = str(workflow_document()["jobs"]["report-outcome"]["if"])
        assert "skipped" in condition, (
            "only `failure` is reported, but the job is SKIPPED while "
            "DOCKERHUB_PERSONAL_USERNAME is unset — a green run that cleaned nothing, "
            "which is exactly the state that went unnoticed for weeks"
        )
        assert "failure" in condition
        assert "always()" in condition, (
            "without always() the reporter is itself skipped when the job it reports on "
            "fails or is skipped"
        )

    def test_it_reports_the_schedule_rather_than_a_human_dispatch(self) -> None:
        condition = str(workflow_document()["jobs"]["report-outcome"]["if"])
        assert "schedule" in condition, (
            "a manual dispatch is already being watched by the person who started it, "
            "and a dry run is a diagnostic, not an incident"
        )

    def test_it_introduces_no_new_credential(self) -> None:
        """The whole point of choosing this mechanism: it needs nothing the
        repository does not already have."""
        job = workflow_document()["jobs"]["report-outcome"]
        used = set(re.findall(r"secrets\.([A-Z_]+)", yaml.safe_dump(job)))
        assert used <= {"GITHUB_TOKEN"}, (
            f"the reporter reaches for {sorted(used - {'GITHUB_TOKEN'})}; alerting was "
            "scoped to mechanisms already present, with no new secret or external account"
        )
        assert job["permissions"] == {"issues": "write"}, (
            "the reporter should hold exactly the one permission it needs to file an issue"
        )

    def test_it_does_not_file_a_fresh_issue_every_week(self) -> None:
        run = workflow_document()["jobs"]["report-outcome"]["steps"][0]["run"]
        assert "gh issue comment" in run and "gh issue create" in run, (
            "a persistent refusal would open one issue per week — fifty-two a year — "
            "instead of commenting on the open one"
        )

    def test_a_broken_notifier_cannot_mask_the_cleanup_result(self) -> None:
        job = workflow_document()["jobs"]["report-outcome"]
        run = job["steps"][0]["run"]
        for command in ("gh issue comment", "gh issue create"):
            # The fallback has to be part of the same statement, so look only at
            # the command and its continuation lines, not at the rest of the body.
            tail = run[run.index(command) :]
            statement = re.split(r"\n(?!\s)|\n\s*(?:fi|else|done)\b", tail)[0]
            assert '|| echo "::warning::' in statement, (
                f"`{command}` can fail the run; the cleanup result is the real signal "
                "and a notifier bug must not add a second red job on top of it"
            )
        assert "cleanup" in str(job["needs"]), (
            "the reporter does not depend on the cleanup job, so it cannot read its result"
        )
