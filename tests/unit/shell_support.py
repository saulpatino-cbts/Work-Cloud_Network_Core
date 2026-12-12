"""One way to find a shell that these guards can actually run a script with.

Several unit tests prove a workflow step's behaviour by extracting its `run:`
body and executing it. They need a real shell, and on a Windows checkout the
obvious way to get one is wrong twice over:

* A bare `bash` on PATH resolves to the WSL launcher, which is present but has
  no distro behind it. It prints `execvpe(/bin/bash) failed` and exits non-zero
  without running the script. `shutil.which("bash")` finds the working Git Bash
  instead, which is why resolution goes through it here.
* Probing a candidate with `exit 0` does not prove it ran anything, because a
  launcher that silently succeeds would pass. The probe therefore asks for a
  distinctive exit code and insists on getting it back.

Getting this wrong is not merely inconvenient. A shell that always fails makes
every test asserting a NON-zero exit — the fail-closed cases, the ones that
matter most — pass without the guard ever executing, so a real regression looks
green. That is how two of these tests sat red and three others sat green for
the wrong reason.

Skipping is a developer convenience on a machine with no usable shell. Under CI
it would delete the only behavioural evidence these guards have, so `needs_bash`
does not skip there, and `test_ci_has_a_usable_shell` fails loudly instead.
"""

from __future__ import annotations

import os
import shutil
import subprocess

import pytest

PROBE_EXIT_CODE = 7


def working_bash() -> str | None:
    """Path to a bash that runs the script it is given, or None."""
    candidate = shutil.which("bash")
    if candidate is None:
        return None
    try:
        probe = subprocess.run(
            [candidate, "-c", f"exit {PROBE_EXIT_CODE}"],
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return candidate if probe.returncode == PROBE_EXIT_CODE else None


BASH = working_bash()

needs_bash = pytest.mark.skipif(
    BASH is None and not os.environ.get("CI"),
    reason="no bash that runs the script it is given (this is an error under CI)",
)


def assert_bash_available() -> str:
    """The resolved shell, asserting it exists — used inside a `needs_bash` test
    so that CI, where the mark does not skip, fails with a clear message."""
    assert BASH is not None, (
        "these guards need a bash that runs the script it is given; see tests/unit/shell_support.py"
    )
    return BASH
