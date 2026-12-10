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


needs_bash = pytest.mark.skipif(
    not _bash_runs(), reason="no usable bash on PATH (GitHub-hosted runners have one)"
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
    gh.write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s" "$MOCK_GH_STDERR" >&2\n'
        '[ "$MOCK_GH_STATUS" -eq 0 ] && printf "Added %s as item PVTI_synthetic\\n" "$4"\n'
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


@needs_bash
def test_a_board_that_rejects_the_token_is_a_warning_not_a_failure(add_step, tmp_path) -> None:
    # The regression itself: this is the live state of both appliances.
    result = run_add(add_step, tmp_path, gh_status=1, gh_stderr="unknown owner type\n")
    assert result.returncode == 0, result.stderr
    assert "::warning::" in result.stdout
    assert "unknown owner type" in result.stdout


@needs_bash
def test_a_successful_add_is_reported_without_a_warning(add_step, tmp_path) -> None:
    result = run_add(add_step, tmp_path)
    assert result.returncode == 0, result.stderr
    assert "Added" in result.stdout
    assert "::warning::" not in result.stdout


@needs_bash
def test_a_missing_token_is_a_notice_and_gh_is_never_called(add_step, tmp_path) -> None:
    result = run_add(add_step, tmp_path, token="", gh_status=99)
    assert result.returncode == 0, result.stderr
    assert "::notice::" in result.stdout


@needs_bash
def test_a_malformed_board_url_still_fails_the_run(add_step, tmp_path) -> None:
    result = run_add(add_step, tmp_path, board_url="https://example.invalid/not-a-project")
    assert result.returncode != 0
    assert "::error::" in result.stdout


def test_the_board_job_is_inert_until_the_board_variable_is_set() -> None:
    # Without this guard the core's copy would run, and warn, on every issue in
    # a repository whose owner has not configured a board at all.
    workflow = yaml.safe_load(BOARD_FILE.read_text(encoding="utf-8"))
    job = workflow["jobs"]["add-to-board"]
    assert job["if"] == "vars.PROJECT_BOARD_URL != ''"
    # 380 files items; it must never be able to change code or releases.
    assert workflow["permissions"] == {"contents": "read"}
