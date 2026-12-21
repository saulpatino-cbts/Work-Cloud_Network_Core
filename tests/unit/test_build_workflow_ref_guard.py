"""CORE #175: 200-build-images requests a registry token only on refs/heads/main.

Every job in 200 that logs in to Docker Hub must either be gated to main at job
level or refuse a non-main ref in a step that runs before its first login. This
reads the workflow as data; the control that holds against an edited branch copy
is the Docker Hub connection's ruleset (subject claim on refs/heads/main), which
no test here can see.
"""

from pathlib import Path

import pytest
import yaml

BUILD_FILE = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "200-build-images.yml"
LOGIN_ACTION = "docker/login-action@"
MAIN_REF = "refs/heads/main"


@pytest.fixture(scope="module")
def jobs() -> dict:
    return yaml.safe_load(BUILD_FILE.read_text(encoding="utf-8"))["jobs"]


def _login_jobs(jobs: dict) -> dict:
    return {
        name: job
        for name, job in jobs.items()
        if any(step.get("uses", "").startswith(LOGIN_ACTION) for step in job["steps"])
    }


def _guard_index(steps: list[dict]) -> int | None:
    for index, step in enumerate(steps):
        run = step.get("run", "")
        if (
            step.get("env", {}).get("RUN_REF") == "${{ github.ref }}"
            and f'"$RUN_REF" != "{MAIN_REF}"' in run
            and "exit 1" in run
            and "if" not in step
        ):
            return index
    return None


def test_every_registry_login_is_main_only(jobs: dict) -> None:
    login_jobs = _login_jobs(jobs)
    assert {"build-images", "build-web", "tag-images"} <= set(login_jobs)

    for name, job in login_jobs.items():
        if job.get("if") == f"github.ref == '{MAIN_REF}'":
            continue
        steps = job["steps"]
        guard = _guard_index(steps)
        assert guard is not None, f"{name} logs in to Docker Hub without a main-only guard"
        first_login = next(
            i for i, s in enumerate(steps) if s.get("uses", "").startswith(LOGIN_ACTION)
        )
        assert guard < first_login, f"{name}: the ref guard must precede the first login"


def test_build_jobs_refuse_before_checkout(jobs: dict) -> None:
    for name in ("build-images", "build-web"):
        assert _guard_index(jobs[name]["steps"]) == 0, f"{name}: the ref guard must be step 0"
