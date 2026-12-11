"""Behaviour tests for .github/workflows/380-project-board.yml (board issue #162).

380 files every new issue and pull request on the CNA Total Workboard. It is
bookkeeping: it gates nothing, and it must never fail the issue or pull request
that triggered it. Both appliances shipped a version that did exactly that --
the board is user-owned, a GitHub App installation token cannot write a
user-owned Project, and `gh project item-add` exits non-zero with "unknown
owner type", so every newly opened item got a red run that said nothing about
the item. These tests run the step's own shell body against a mocked `gh`.

A malformed PROJECT_BOARD_URL is deliberately still a failure: that is a
variable the owner set wrong, not a missing entitlement.
"""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
BOARD_FILE = REPO_ROOT / ".github" / "workflows" / "380-project-board.yml"

BOARD_URL = "https://github.com/users/synthetic-owner/projects/1"
ITEM_URL = "https://github.com/synthetic-owner/synthetic-repo/issues/1"
# Not a credential: the step only checks that this is non-empty before calling
# the mocked `gh`, which never authenticates.
TOKEN = "synthetic-value-not-a-real-credential"


def _bash_runs() -> bool:
    """True when `bash` on PATH can actually execute a script.

    On a Windows checkout `bash` usually resolves to the WSL stub, which is on
    PATH but cannot run anything (`execvpe(/bin/bash) failed`). These tests
    need a real shell; everywhere CI runs them, they get one.
    """
    try:
        return (
            subprocess.run(["bash", "-c", "exit 0"], capture_output=True, timeout=10).returncode
            == 0
        )
    except (OSError, subprocess.SubprocessError):
        return False


BASH_RUNS = _bash_runs()

# Skipping is a developer convenience on a machine without a usable shell. In
# CI it would silently delete the only guard this fix has, so there it fails.
needs_bash = pytest.mark.skipif(
    not BASH_RUNS and not os.environ.get("CI"),
    reason="no usable bash on PATH (this is an error under CI)",
)


def test_ci_has_a_usable_shell_to_run_these_guards_with() -> None:
    if os.environ.get("CI") and not BASH_RUNS:
        pytest.fail(
            "CI is set but `bash` cannot execute: the 380 guards below would skip silently."
        )


@pytest.fixture(scope="module")
def add_step() -> str:
    workflow = yaml.safe_load(BOARD_FILE.read_text(encoding="utf-8"))
    script = workflow["jobs"]["add-to-board"]["steps"][0]["run"]
    # The body must read its inputs from env, so it is testable as written.
    assert "${{" not in script
    return script


def run_add(
    script: str,
    tmp_path: Path,
    *,
    gh_status: int = 0,
    gh_stderr: str = "",
    board_url: str = BOARD_URL,
    token: str = TOKEN,
) -> subprocess.CompletedProcess:
    gh = tmp_path / "gh"
    # Records the argv it was given, so a test can assert what the step asked
    # for rather than a string this mock invented, and renders the success line
    # the way `gh` would: it is `gh` that applies --jq, so the mock applies the
    # one field real item-add output would have supplied.
    gh.write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s\\n" "$*" > "$MOCK_GH_ARGV"\n'
        'printf "%s" "$MOCK_GH_STDERR" >&2\n'
        '[ "$MOCK_GH_STATUS" -eq 0 ] && printf "Added %s as item PVTI_synthetic\\n" "$MOCK_ITEM_URL"\n'
        'exit "$MOCK_GH_STATUS"\n',
        encoding="utf-8",
    )
    gh.chmod(0o755)
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT") if key in os.environ}
    env.update(
        {
            "PATH": f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}",
            "PROJECT_BOARD_URL": board_url,
            "GH_TOKEN": token,
            "ITEM_URL": ITEM_URL,
            "MOCK_GH_STATUS": str(gh_status),
            "MOCK_GH_STDERR": gh_stderr,
            "MOCK_GH_ARGV": str(tmp_path / "argv"),
            "MOCK_ITEM_URL": ITEM_URL,
        }
    )
    return subprocess.run(
        ["bash", "-e", "-c", script],
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
        check=False,
    )


def gh_argv(tmp_path: Path) -> str:
    """What the step actually invoked `gh` with, or "" if it never did."""
    recorded = tmp_path / "argv"
    return recorded.read_text(encoding="utf-8") if recorded.exists() else ""


@needs_bash
def test_a_board_that_rejects_the_token_is_a_warning_not_a_failure(add_step, tmp_path) -> None:
    # The regression itself: this is the live state of both appliances.
    result = run_add(add_step, tmp_path, gh_status=1, gh_stderr="unknown owner type\n")
    assert result.returncode == 0, result.stderr
    assert "::warning::" in result.stdout
    assert "unknown owner type" in result.stdout


@needs_bash
def test_a_failure_that_is_not_the_known_gap_is_not_blamed_on_it(add_step, tmp_path) -> None:
    # Fails on the pre-fix step too (it exited non-zero), and separately guards
    # against sending an operator to a closed issue for an unrelated cause.
    result = run_add(add_step, tmp_path, gh_status=1, gh_stderr="HTTP 401: Bad credentials\n")
    assert result.returncode == 0, result.stderr
    assert "::warning::" in result.stdout
    assert "Bad credentials" in result.stdout
    assert "NOT the known entitlement gap" in result.stdout


@needs_bash
def test_a_multi_line_gh_failure_produces_exactly_one_annotation(add_step, tmp_path) -> None:
    # A newline inside an annotation starts a second one, which would let gh's
    # output forge a line of its own.
    result = run_add(
        add_step,
        tmp_path,
        gh_status=1,
        gh_stderr="unknown owner type\n::error::forged\nthird line\n",
    )
    assert result.returncode == 0, result.stderr
    annotations = [line for line in result.stdout.splitlines() if line.startswith("::")]
    assert len(annotations) == 1, result.stdout
    assert "::error::forged" not in result.stdout.replace(annotations[0], "")
    assert "third line" in annotations[0]


@needs_bash
def test_a_successful_add_reports_the_item_url_the_step_asked_gh_for(add_step, tmp_path) -> None:
    result = run_add(add_step, tmp_path)
    assert result.returncode == 0, result.stderr
    assert "::warning::" not in result.stdout
    # Not a literal the mock invented: the mock echoes the url it was told to
    # render, so an expression that dropped the URL would show up here.
    assert result.stdout.strip() == f"Added {ITEM_URL} as item PVTI_synthetic"
    assert f"--url {ITEM_URL}" in gh_argv(tmp_path)


def test_the_jq_expression_reads_only_fields_item_add_emits(add_step) -> None:
    """`gh project item-add --format json` exports {id, title, body, type, url}.

    `.content` is `gh project item-list`'s shape. Reading it here is not an
    error -- jq returns null and `"Added " + null` is `"Added "` -- so the
    success line silently loses the item URL, which is the one fact it exists
    to report. Both appliances shipped exactly that.
    """
    expression = add_step.split("--jq '", 1)[1].split("'", 1)[0]
    assert ".content" not in expression
    assert ".url" in expression
    assert ".id" in expression


@needs_bash
def test_a_missing_token_is_a_notice_and_gh_is_never_called(add_step, tmp_path) -> None:
    result = run_add(add_step, tmp_path, token="", gh_status=99)
    assert result.returncode == 0, result.stderr
    assert "::notice::" in result.stdout
    assert gh_argv(tmp_path) == ""


@needs_bash
def test_a_malformed_board_url_still_fails_the_run(add_step, tmp_path) -> None:
    result = run_add(add_step, tmp_path, board_url="https://example.invalid/not-a-project")
    assert result.returncode != 0
    assert "::error::" in result.stdout
    assert gh_argv(tmp_path) == ""


@needs_bash
def test_a_credential_in_the_board_url_is_not_echoed_back(add_step, tmp_path) -> None:
    # A repository variable is never masked the way a secret is, so a value
    # pasted into the wrong settings field would otherwise reach the run log.
    pasted_value = "synthetic-basic-auth-value-0123"
    result = run_add(
        add_step,
        tmp_path,
        board_url=f"https://user:{pasted_value}@github.com/users/synthetic-owner/projects/1",
    )
    assert result.returncode != 0
    assert "::error::" in result.stdout
    assert pasted_value not in result.stdout
    assert pasted_value not in result.stderr
    assert "<redacted>" in result.stdout


def test_the_board_job_is_inert_until_the_board_variable_is_set() -> None:
    # Without this guard the core's copy would run, and warn, on every issue in
    # a repository whose owner has not configured a board at all.
    workflow = yaml.safe_load(BOARD_FILE.read_text(encoding="utf-8"))
    job = workflow["jobs"]["add-to-board"]
    assert job["if"] == "vars.PROJECT_BOARD_URL != ''"
    # 380 files items; it must never be able to change code or releases.
    assert workflow["permissions"] == {"contents": "read"}
