"""``CNA_APPLIANCE_CLOUD`` is pinned as a security-relevant input (CORE #223).

Raised from the Azure appliance while closing AZURE ARCH-17 (Azure appliance #60).
``CNA_APPLIANCE_CLOUD`` is part of the runtime environment contract (``CLAUDE.md``
contract item 4), and ``.env.example`` is its authoritative inventory. The variable stopped
being only a feature switch when ``apps/cna-web/lib/trusted-client-ip.ts`` began using it to
choose which request header is trusted as the client address for the break-glass
rate limiter: a wrong or absent value moves every caller into one shared bucket, which
costs the control its per-attacker granularity and hands an outsider an easy way to lock
break-glass out.

Nothing wrote that down, so the next edit to the variable would have been reviewed as an
ordinary configuration change. This guard keeps three things true:

* ``.env.example`` carries the security note, names the module, and records the decision
  that an unrecognised value stays a fail-closed fall-through rather than a startup error;
* the note is not stale — ``trusted-client-ip.ts`` really does read the variable and really
  does map the two clouds onto the headers the note quotes;
* nothing else in the shipped tree reads a client-IP header for an authorization or
  rate-limit decision (issue action 4), so the Azure appliance's Front Door header-strip
  rule covers the whole surface.

The value → header → bucket table itself is pinned on the TypeScript side, in
``apps/cna-web/lib/trusted-client-ip.test.ts``, where it can assert the real functions.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
INVENTORY = REPO_ROOT / ".env.example"
TRUSTED_CLIENT_IP = REPO_ROOT / "apps" / "cna-web" / "lib" / "trusted-client-ip.ts"
LOCAL_ADMIN_ROUTE = REPO_ROOT / "apps" / "cna-web" / "app" / "api" / "local-admin" / "route.ts"

VARIABLE = "CNA_APPLIANCE_CLOUD"

#: Lower-cased phrases the note must contain. Each one is a fact a reviewer needs in order
#: to treat a change to this variable as a security change rather than a config tweak.
REQUIRED_IN_NOTE = (
    "security-relevant",
    "apps/cna-web/lib/trusted-client-ip.ts",
    "trusted_edge_by_cloud",
    "x-azure-socketip",
    "x-forwarded-for",
    "break-glass",
    "rate-limit bucket key",
    "fails closed",
    "core #223",
)

#: The headers the module may trust. Anything else reading one of these for an
#: authorization or rate-limit decision would be outside the Azure strip rule's coverage.
TRUSTED_EDGE_HEADERS = ("x-azure-socketip", "x-forwarded-for")

#: Files allowed to mention a trusted-edge header at all. The route mentions them only in
#: the comment that points at the module; everything else must go through the module.
HEADER_MENTION_ALLOWED = {
    "apps/cna-web/lib/trusted-client-ip.ts",
    "apps/cna-web/lib/trusted-client-ip.test.ts",
    "apps/cna-web/app/api/local-admin/route.ts",
}

EXCLUDED_DIR_NAMES = frozenset(
    {".agents", ".claude", ".codex", ".git", ".kiro", ".next", "__pycache__", "node_modules"}
)
SOURCE_SUFFIXES = (".ts", ".tsx", ".js", ".mjs", ".cjs", ".py")


def inventory_note() -> str:
    """The comment block immediately above the ``CNA_APPLIANCE_CLOUD=`` entry."""
    lines = INVENTORY.read_text(encoding="utf-8").splitlines()
    entry = next(i for i, line in enumerate(lines) if line.startswith(f"{VARIABLE}="))
    start = entry
    while start > 0 and lines[start - 1].lstrip().startswith("#"):
        start -= 1
    return "\n".join(lines[start : entry + 1])


def flowed_note() -> str:
    """The note with its comment markers and line wrapping removed, lower-cased."""
    stripped = " ".join(line.lstrip().lstrip("#") for line in inventory_note().splitlines())
    return re.sub(r"\s+", " ", stripped).lower()


def shipped_sources() -> list[Path]:
    roots = (REPO_ROOT / "apps", REPO_ROOT / "cna")
    found: list[Path] = []
    for root in roots:
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix not in SOURCE_SUFFIXES:
                continue
            if EXCLUDED_DIR_NAMES.intersection(path.relative_to(REPO_ROOT).parts):
                continue
            found.append(path)
    return found


def relative(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


class TestTheInventoryNote:
    def test_the_variable_is_still_an_inventory_entry(self) -> None:
        assert re.search(rf"^{VARIABLE}=", INVENTORY.read_text(encoding="utf-8"), re.MULTILINE)

    def test_the_note_exists_and_is_substantial(self) -> None:
        note = inventory_note()
        # A one-line comment cannot carry the header table, the three buckets and the
        # recorded decision, so a collapse back to one line is a regression.
        assert note.count("\n") >= 15, note

    @pytest.mark.parametrize("phrase", REQUIRED_IN_NOTE)
    def test_the_note_states(self, phrase: str) -> None:
        # Compared against the unwrapped note, so reflowing a comment to keep the file
        # inside its margin is not a guard failure. The note has to SAY these things,
        # not say them on one line.
        assert phrase in flowed_note(), f"{phrase!r} missing from the {VARIABLE} note"

    def test_the_note_records_the_startup_error_decision(self) -> None:
        """Issue action 2: the choice must be written down, not left to be rediscovered."""
        note = flowed_note()
        assert "decision" in note
        assert "startup error" in note
        # And it must say which way the decision went, with its reason.
        assert "not" in note and "outage" in note

    def test_the_note_names_all_three_buckets(self) -> None:
        note = flowed_note()
        for bucket in ("edge-absent", "edge-rejected", "trusted"):
            assert bucket in note, bucket


class TestTheNoteIsNotStale:
    def test_the_module_reads_the_variable_through_the_strict_parser(self) -> None:
        route = LOCAL_ADMIN_ROUTE.read_text(encoding="utf-8")
        assert f"parseTrustedEdgeCloud(process.env.{VARIABLE})" in route

    @pytest.mark.parametrize(
        "cloud,header",
        [("azure", "x-azure-socketip"), ("aws", "x-forwarded-for")],
    )
    def test_the_module_still_maps_the_cloud_the_note_claims(self, cloud: str, header: str) -> None:
        source = TRUSTED_CLIENT_IP.read_text(encoding="utf-8")
        table = source.split("TRUSTED_EDGE_BY_CLOUD", 1)[1].split("};", 1)[0]
        row = next(line for line in table.splitlines() if line.strip().startswith(f"{cloud}:"))
        assert header in row, row

    def test_the_misconfiguration_is_logged_loudly(self) -> None:
        """The decision in the note rests on this: fail-closed, but not silent."""
        route = LOCAL_ADMIN_ROUTE.read_text(encoding="utf-8")
        assert "console.error" in route
        assert f"{VARIABLE} does not name a known cloud" in route


class TestNothingElseReadsAClientIpHeader:
    """Issue action 4. If this fails, the Azure appliance's strip rule has a blind spot."""

    def test_there_are_sources_to_scan(self) -> None:
        assert len(shipped_sources()) > 50

    @pytest.mark.parametrize("header", TRUSTED_EDGE_HEADERS)
    def test_only_the_trusted_edge_module_mentions(self, header: str) -> None:
        offenders = sorted(
            relative(path)
            for path in shipped_sources()
            if header in path.read_text(encoding="utf-8", errors="replace").lower()
            and relative(path) not in HEADER_MENTION_ALLOWED
        )
        assert offenders == [], (
            f"{header} is read outside the trusted-edge module: {offenders}. "
            "Route it through apps/cna-web/lib/trusted-client-ip.ts — see CORE #223."
        )

    @pytest.mark.parametrize(
        "header", ("x-real-ip", "true-client-ip", "x-client-ip", "cf-connecting-ip")
    )
    def test_no_other_client_ip_header_is_read_at_all(self, header: str) -> None:
        offenders = sorted(
            relative(path)
            for path in shipped_sources()
            if header in path.read_text(encoding="utf-8", errors="replace").lower()
        )
        assert offenders == [], offenders
