"""The git-history secret gate (board CORE #230, gap 1).

``scripts/ci/scan_git_history_secrets.py`` exists because the working-tree gate
cannot see a credential that was committed and later deleted. The job it
replaces, gitleaks, was deleted in board CORE #161 for reporting "0 commits
scanned", "no leaks found" and exit 0 over a repository it had never read.

So the central test here is not "does it find secrets" but **does it refuse to
pass when it has not actually scanned anything** — and the one end-to-end test
builds a throwaway repository, plants a fabricated key in a commit that is not
the tip, deletes it again, and asserts that the working-tree view is clean
while this scanner is not.

Every planted value is obviously fictional and never leaves the temp directory.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml
from detect_secrets.core.scan import scan_file
from detect_secrets.settings import transient_settings

REPO_ROOT = Path(__file__).resolve().parents[2]
SCANNER = REPO_ROOT / "scripts" / "ci" / "scan_git_history_secrets.py"

# Built, never pasted: a literal of this shape in the source would be a finding
# in the very gate it is testing.
FAKE_ANTHROPIC_KEY = "sk-ant-api03-" + ("FICTIONAL" * 11)[:93] + "AA"

# Compared through a constant rather than inline: `f.secret_type == "..."` is
# read as a credential assignment by the KeywordDetector this suite arms.
ANTHROPIC_FINDING_TYPE = "Anthropic API Key"


def _load_scanner():
    spec = importlib.util.spec_from_file_location("cna_history_scan", SCANNER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


scanner = _load_scanner()


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def tiny_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "tiny"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-qm", "first")
    return repo


class TestCoverageAssertion:
    """A scan that read nothing must fail, never report clean."""

    def test_zero_commits_is_untrustworthy_not_clean(self, tmp_path: Path):
        empty = tmp_path / "empty"
        empty.mkdir()
        _git(empty, "init", "-q", "-b", "main")

        with pytest.raises(scanner.ScanUntrustworthy, match="zero commits"):
            scanner._assert_history_was_scanned(empty, blobs_scanned=0, blobs_selected=0)

    def test_commits_but_nothing_scanned_is_untrustworthy(self, tiny_repo: Path):
        with pytest.raises(scanner.ScanUntrustworthy, match="not one file version"):
            scanner._assert_history_was_scanned(tiny_repo, blobs_scanned=0, blobs_selected=1)

    def test_a_real_scan_passes_the_assertion(self, tiny_repo: Path):
        assert (
            scanner._assert_history_was_scanned(tiny_repo, blobs_scanned=1, blobs_selected=1) == 1
        )

    def test_scanning_less_than_was_selected_is_untrustworthy(self, tiny_repo: Path):
        """ "Almost nothing was read" is not a clean result either.

        Checking only the zero case would let a regression that dropped most
        file versions — a widened `exclude:`, a changed `cat-file` format, a
        swallowed read error — show a green gate over one scanned file.
        """
        with pytest.raises(scanner.ScanUntrustworthy, match="skipped part of what it"):
            scanner._assert_history_was_scanned(tiny_repo, blobs_scanned=1, blobs_selected=4000)

    def test_main_reports_exit_code_two_when_the_scan_cannot_be_trusted(self, tmp_path: Path):
        """Exit 2, not 0 and not 1: "I could not look" is its own answer."""
        empty = tmp_path / "empty"
        empty.mkdir()
        _git(empty, "init", "-q", "-b", "main")

        assert scanner.main(["--repo", str(empty)]) == 2


class TestConfigurationIsReadNotRestated:
    """Both gates must take their scope and plugins from one declaration."""

    def test_the_plugin_set_comes_from_the_working_tree_baseline(self):
        settings = scanner.load_scan_settings()
        names = {p["name"] for p in settings["plugins_used"]}

        baseline = json.loads((REPO_ROOT / ".secrets.baseline").read_text(encoding="utf-8"))
        assert names == {p["name"] for p in baseline["plugins_used"]}

    def test_the_two_gates_run_the_same_detect_secrets_release(self):
        """A second pin is a pin that can drift; this is the guard for it.

        The working-tree gate runs the hook at the `rev` in
        `.pre-commit-config.yaml`; the history job installs detect-secrets
        itself. They share `.secrets.baseline`, so a plugin present in one
        release and not the other would make the two gates disagree about the
        same file.
        """
        config = yaml.safe_load((REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
        hook_rev = next(
            repo["rev"] for repo in config["repos"] if repo.get("repo") == scanner.HOOK_REPO_URL
        )

        workflow = yaml.safe_load(
            (REPO_ROOT / ".github" / "workflows" / "300-test-codebase.yml").read_text(
                encoding="utf-8"
            )
        )
        job = workflow["jobs"]["detect-secrets-history"]
        pins = [
            step["env"]["SCANNER_PIN"]
            for step in job["steps"]
            if "SCANNER_PIN" in step.get("env", {})
        ]

        assert len(pins) == 1, f"expected exactly one SCANNER_PIN, found {pins}"
        assert hook_rev == f"v{pins[0]}", (
            f".pre-commit-config.yaml pins detect-secrets at {hook_rev} but the "
            f"history job installs {pins[0]}. Bump both together."
        )

    def test_the_history_job_checks_out_the_whole_history(self):
        """`fetch-depth: 0` is the difference between a scan and a no-op."""
        workflow = yaml.safe_load(
            (REPO_ROOT / ".github" / "workflows" / "300-test-codebase.yml").read_text(
                encoding="utf-8"
            )
        )
        checkout = next(
            step
            for step in workflow["jobs"]["detect-secrets-history"]["steps"]
            if str(step.get("uses", "")).startswith("actions/checkout@")
        )

        assert checkout.get("with", {}).get("fetch-depth") == 0

    def test_custom_plugin_paths_are_resolved_to_real_files(self):
        settings = scanner.load_scan_settings()
        custom = [p for p in settings["plugins_used"] if "path" in p]

        assert custom, "the Anthropic detector is a custom plugin; it should be here"
        for plugin in custom:
            resolved = Path(plugin["path"].removeprefix("file://"))
            assert resolved.is_absolute()
            assert resolved.is_file()

    def test_a_baseline_whose_custom_plugin_is_missing_is_rejected(self, tmp_path: Path):
        """A plugin that fails to load must not degrade into "found nothing"."""
        baseline = tmp_path / ".secrets.baseline"
        baseline.write_text(
            json.dumps(
                {
                    "plugins_used": [{"name": "Gone", "path": "file://nowhere/at/all.py"}],
                    "filters_used": [],
                }
            ),
            encoding="utf-8",
        )

        with pytest.raises(scanner.ScanUntrustworthy, match="does not exist"):
            scanner.load_scan_settings(baseline)

    def test_the_path_scope_comes_from_the_pre_commit_hook(self):
        pattern = scanner.load_path_exclusion()

        assert pattern.search(".claude/agents/thing.md")
        assert pattern.search("uv.lock")
        # The two paths board CORE #230 added. Unpinned, a later edit could drop
        # either from the regex, or widen it, with this suite still green.
        assert pattern.search("apps/cna-web/tsconfig.tsbuildinfo")
        assert pattern.search(".secrets.history-baseline.json")
        assert not pattern.search("cna/core/persistence.py")
        assert not pattern.search("scripts/ci/scan_git_history_secrets.py")
        # package-lock.json is deliberately IN scope; its integrity rows are
        # filtered by line in .secrets.baseline instead.
        assert not pattern.search("apps/cna-web/package-lock.json")

    def test_the_allowlist_is_also_excluded_by_the_baseline_itself(self):
        """The hook's `exclude:` only filters the file list pre-commit builds.

        A bare `detect-secrets scan --baseline .secrets.baseline`, which is what
        a reviewer runs to replay the gate, never sees it — and would then
        report every SHA-1 in the allowlist as a hex-entropy finding. The
        baseline carries the same path in its own `should_exclude_file` filter
        so the exclusion travels with the baseline through every entry point.
        """
        settings = scanner.load_scan_settings()
        patterns = [
            pattern
            for f in settings["filters_used"]
            if f["path"].endswith("should_exclude_file")
            for pattern in f["pattern"]
        ]

        assert any(re.search(p, ".secrets.history-baseline.json") for p in patterns), patterns

    def test_removing_the_detect_secrets_hook_breaks_the_history_scan_loudly(self, tmp_path: Path):
        config = tmp_path / ".pre-commit-config.yaml"
        config.write_text("repos: []\n", encoding="utf-8")

        with pytest.raises(scanner.ScanUntrustworthy, match="no detect-secrets hook"):
            scanner.load_path_exclusion(config)

    def test_a_hook_with_no_exclude_pattern_is_rejected(self, tmp_path: Path):
        config = tmp_path / ".pre-commit-config.yaml"
        config.write_text(
            "repos:\n"
            f"  - repo: {scanner.HOOK_REPO_URL}\n"
            "    rev: v1.5.0\n"
            "    hooks:\n"
            "      - id: detect-secrets\n",
            encoding="utf-8",
        )

        with pytest.raises(scanner.ScanUntrustworthy, match="no `exclude:` pattern"):
            scanner.load_path_exclusion(config)


class TestItActuallySeesDeletedHistory:
    """The gap the working-tree gate cannot close, closed and demonstrated."""

    def test_a_key_committed_and_then_deleted_is_still_found(self, tiny_repo: Path):
        leak = tiny_repo / "config.txt"
        leak.write_text(FAKE_ANTHROPIC_KEY + "\n", encoding="utf-8")
        _git(tiny_repo, "add", "config.txt")
        _git(tiny_repo, "commit", "-qm", "oops")
        _git(tiny_repo, "rm", "-q", "config.txt")
        _git(tiny_repo, "commit", "-qm", "removed again")

        assert not leak.exists(), "the tip of the branch is clean"

        findings, coverage = scanner.scan_history(tiny_repo)

        assert coverage["file_versions_scanned"] >= 2
        anthropic = [f for f in findings if f.secret_type == ANTHROPIC_FINDING_TYPE]
        assert anthropic, f"history scan missed the deleted key; got {findings}"
        assert anthropic[0].path == "config.txt"

    def test_a_clean_history_yields_no_findings(self, tiny_repo: Path):
        findings, coverage = scanner.scan_history(tiny_repo)

        assert coverage["file_versions_scanned"] >= 1
        assert findings == []

    def test_an_excluded_path_is_not_scanned(self, tiny_repo: Path):
        vendored = tiny_repo / ".claude" / "notes.txt"
        vendored.parent.mkdir()
        vendored.write_text(FAKE_ANTHROPIC_KEY + "\n", encoding="utf-8")
        _git(tiny_repo, "add", ".claude/notes.txt")
        _git(tiny_repo, "commit", "-qm", "vendored pack")

        findings, coverage = scanner.scan_history(tiny_repo)

        assert findings == []
        assert coverage["paths_excluded"] >= 1


class TestTheAllowlistGate:
    """The allowlist decides pass from fail, so it is exercised, not assumed.

    `.secrets.history-baseline.json` is the only thing standing between a
    finding and a red build. Every other test here proves the scan *finds*
    things; these two prove that finding one still fails the job until it has
    been audited in, and that auditing it in is what makes the job pass.
    """

    def _repo_with_a_deleted_key(self, repo: Path) -> None:
        leak = repo / "config.txt"
        leak.write_text(FAKE_ANTHROPIC_KEY + "\n", encoding="utf-8")
        _git(repo, "add", "config.txt")
        _git(repo, "commit", "-qm", "oops")
        _git(repo, "rm", "-q", "config.txt")
        _git(repo, "commit", "-qm", "removed again")

    def test_a_finding_absent_from_the_allowlist_fails_the_job(
        self, tiny_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        self._repo_with_a_deleted_key(tiny_repo)
        monkeypatch.setattr(scanner, "HISTORY_BASELINE", tmp_path / "absent.json")

        assert scanner.main(["--repo", str(tiny_repo)]) == 1

    def test_the_same_finding_passes_once_it_is_audited_in(
        self, tiny_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        self._repo_with_a_deleted_key(tiny_repo)
        allowlist = tmp_path / "history-baseline.json"
        monkeypatch.setattr(scanner, "HISTORY_BASELINE", allowlist)

        findings, _ = scanner.scan_history(tiny_repo)
        allowlist.write_text(
            json.dumps(
                {
                    "results": [
                        {
                            "path": f.path,
                            "type": f.secret_type,
                            "hashed_secret": f.hashed_secret,
                            "blob": f.blob,
                        }
                        for f in findings
                    ]
                }
            ),
            encoding="utf-8",
        )

        assert scanner.main(["--repo", str(tiny_repo)]) == 0

    def test_the_committed_allowlist_records_no_secret_value(self):
        """A row carries a SHA-1 hash and a blob id, never the credential.

        The audit of this file is a human judgement that cannot be automated,
        but its *shape* can be: if a future row ever carried the value, the
        allowlist would become the leak it exists to record.
        """
        path = REPO_ROOT / ".secrets.history-baseline.json"
        rows = json.loads(path.read_text(encoding="utf-8"))["results"]

        assert rows, "the allowlist is empty; this repository has history findings"
        for row in rows:
            assert set(row) == {"path", "type", "hashed_secret", "blob"}, row
            assert len(row["hashed_secret"]) == 40, row

    def test_the_allowlist_carries_nothing_but_its_note_audit_and_rows(self):
        """No free-text field may grow into a place to park a value.

        Both gates skip this file by path, so nothing scans what is written in
        it. The row shape is constrained above; this constrains everything
        else, and scans the prose with the same plugin set the gates use.
        """
        path = REPO_ROOT / ".secrets.history-baseline.json"
        data = json.loads(path.read_text(encoding="utf-8"))

        assert set(data) == {"note", "audit", "results"}, sorted(data)
        assert data["audit"], "the audit classification is what makes the file reviewable"

        prose = "\n".join([data["note"], *data["audit"]])
        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp) / "allowlist-prose.txt"
            probe.write_text(prose + "\n", encoding="utf-8")
            with transient_settings(scanner.load_scan_settings()):
                found = {secret.type for secret in scan_file(str(probe))}

        assert not found, f"the allowlist prose itself scans as a secret: {sorted(found)}"
