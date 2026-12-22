"""Behaviour tests for the time-boxed Pillow exception in 300's pip-audit job (CORE #328).

The step ignores CVE-2026-137940 only while the locked export resolves to
exactly one Pillow version, 13.0.0, and only before 2027-01-05 UTC. pip-audit
ignores an ID globally, so any widening of that condition would silently hide
the advisory for another Pillow version. These tests run the step's own shell
body with `uv`, `date` and `pip-audit` replaced by shell functions.
"""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.unit.shell_support import assert_bash_available, needs_bash

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "300-test-codebase.yml"
IGNORE = "--ignore-vuln CVE-2026-137940"
PIN = "pillow==13.0.0"


@pytest.fixture(scope="module")
def audit_step() -> str:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["pip-audit"]["steps"]
    script = next(s["run"] for s in steps if s.get("name") == "Audit the locked resolution")
    assert "/tmp/locked.txt" in script
    return script


def run_step(
    script: str, tmp_path: Path, rows: list[str], *, today: str = "20261222", audit_rc: int = 0
) -> tuple[subprocess.CompletedProcess, list[str]]:
    bash = assert_bash_available()
    export = (tmp_path / "locked.txt").as_posix()
    calls = (tmp_path / "audit-calls").as_posix()
    stubs = (
        f"uv() {{ printf '%s\\n' \"${{MOCK_ROWS[@]}}\" > '{export}'; }}\n"
        f"date() {{ [[ \"$*\" == '-u +%Y%m%d' ]] || return 99; printf '%s\\n' '{today}'; }}\n"
        f"pip-audit() {{ printf '%s\\n' \"$*\" >> '{calls}'; return {audit_rc}; }}\n"
    )
    rows_decl = "MOCK_ROWS=(" + " ".join("'" + r + "'" for r in rows) + ")\n"
    body = rows_decl + stubs + script.replace("/tmp/locked.txt", export)
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT") if k in os.environ}
    result = subprocess.run(
        [bash, "-c", body], capture_output=True, text=True, timeout=30, env=env, check=False
    )
    path = tmp_path / "audit-calls"
    audit_calls = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    return result, audit_calls


def strict_call(tmp_path: Path) -> str:
    return f"--strict --require-hashes -r {(tmp_path / 'locked.txt').as_posix()}"


def suppressed_call(tmp_path: Path) -> str:
    # The whole argv, not a suffix: a second --ignore-vuln must fail here.
    return f"{strict_call(tmp_path)} {IGNORE}"


@needs_bash
def test_sole_pillow_13_0_0_is_suppressed_before_expiry(audit_step: str, tmp_path: Path) -> None:
    result, calls = run_step(audit_step, tmp_path, [PIN + " \\", "weasyprint==70.0 \\"])
    assert result.returncode == 0, result.stderr
    assert calls == [suppressed_call(tmp_path)]


@needs_bash
def test_duplicate_marker_rows_of_the_same_version_are_still_one_version(
    audit_step: str, tmp_path: Path
) -> None:
    rows = [PIN + ' ; sys_platform == "win32"', PIN + ' ; sys_platform == "linux"']
    result, calls = run_step(audit_step, tmp_path, rows)
    assert result.returncode == 0, result.stderr
    assert calls == [suppressed_call(tmp_path)]


@pytest.mark.parametrize(
    "rows",
    [
        pytest.param(
            [PIN + ' ; sys_platform == "win32"', 'pillow==12.0.0 ; sys_platform == "linux"'],
            id="mixed-versions",
        ),
        pytest.param(["pillow==13.0.1 \\"], id="changed-version"),
        pytest.param(["weasyprint==70.0 \\"], id="pillow-absent"),
    ],
)
@needs_bash
def test_no_suppression_unless_13_0_0_is_the_only_version(
    audit_step: str, tmp_path: Path, rows: list[str]
) -> None:
    result, calls = run_step(audit_step, tmp_path, rows, today="20270301")
    assert result.returncode == 0, result.stderr
    assert calls == [strict_call(tmp_path)]


@pytest.mark.parametrize("today", ["20270105", "20270106", "20280101"])
@needs_bash
def test_exception_fails_closed_from_the_utc_expiry(
    audit_step: str, tmp_path: Path, today: str
) -> None:
    result, calls = run_step(audit_step, tmp_path, [PIN], today=today)
    assert result.returncode != 0
    assert "exception expired" in result.stdout
    assert calls == []


@needs_bash
def test_last_day_before_expiry_still_applies(audit_step: str, tmp_path: Path) -> None:
    result, calls = run_step(audit_step, tmp_path, [PIN], today="20270104")
    assert result.returncode == 0, result.stderr
    assert calls == [suppressed_call(tmp_path)]


@pytest.mark.parametrize("rows", [[PIN], ["pillow==13.0.1"]], ids=["suppressed", "unsuppressed"])
@needs_bash
def test_other_scanner_failures_still_fail_the_job(
    audit_step: str, tmp_path: Path, rows: list[str]
) -> None:
    result, calls = run_step(audit_step, tmp_path, rows, audit_rc=1)
    assert result.returncode == 1
    expected = suppressed_call(tmp_path) if rows == [PIN] else strict_call(tmp_path)
    assert calls == [expected]
