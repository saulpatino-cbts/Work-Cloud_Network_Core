"""CORE #175: 200-build-images requests a registry token only on refs/heads/main.

Every job in 200 that can log in to Docker Hub must either be gated to main at
job level or refuse a non-main ref in a step that runs before its first login and
can actually fail the job. This reads the workflow as data; the control that holds
against an edited branch copy is the Docker Hub connection's rulesets (subject
claim on refs/heads/main), which no test here can see.
"""

import re
from pathlib import Path

import pytest
import yaml

BUILD_FILE = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "200-build-images.yml"
LOGIN_ACTION = "docker/login-action@"
MAIN_REF = "refs/heads/main"
GUARD_TEST = f'if [ "$RUN_REF" != "{MAIN_REF}" ]; then'
EXIT_LINE = re.compile(r"^\s*exit 1\s*$", re.MULTILINE)


@pytest.fixture(scope="module")
def jobs() -> dict:
    return yaml.safe_load(BUILD_FILE.read_text(encoding="utf-8"))["jobs"]


def _is_login(step: dict) -> bool:
    return step.get("uses", "").startswith(LOGIN_ACTION) or "docker login" in step.get("run", "")


def _can_log_in(job: dict) -> bool:
    return job.get("permissions", {}).get("id-token") == "write" or any(
        _is_login(step) for step in job["steps"]
    )


def _guard_index(job: dict) -> int | None:
    if job.get("continue-on-error"):
        return None
    for index, step in enumerate(job["steps"]):
        run = step.get("run", "")
        if (
            step.get("env", {}).get("RUN_REF") == "${{ github.ref }}"
            and GUARD_TEST in run
            and EXIT_LINE.search(run)
            and "if" not in step
            and not step.get("continue-on-error")
        ):
            return index
    return None


def test_every_registry_login_is_main_only(jobs: dict) -> None:
    login_jobs = {name: job for name, job in jobs.items() if _can_log_in(job)}
    assert {"build-images", "build-web", "tag-images"} <= set(login_jobs)

    for name, job in login_jobs.items():
        if job.get("if") == f"github.ref == '{MAIN_REF}'":
            continue
        guard = _guard_index(job)
        assert guard is not None, f"{name} can log in to Docker Hub without a main-only guard"
        logins = [i for i, s in enumerate(job["steps"]) if _is_login(s)]
        assert logins, f"{name} holds id-token: write; keep it main-only"
        assert guard < logins[0], f"{name}: the ref guard must precede the first login"


def test_build_jobs_refuse_before_checkout(jobs: dict) -> None:
    for name in ("build-images", "build-web"):
        assert _guard_index(jobs[name]) == 0, f"{name}: the ref guard must be step 0"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda job: job["steps"][0].update({"continue-on-error": True}),
        lambda job: job.update({"continue-on-error": True}),
        lambda job: job["steps"][0].update(
            {"run": job["steps"][0]["run"].replace("exit 1", "exit 1 || true")}
        ),
        lambda job: job["steps"].pop(0),
    ],
    ids=["step-continue-on-error", "job-continue-on-error", "softened-exit", "removed"],
)
def test_guard_detection_rejects_a_guard_that_cannot_fail(jobs: dict, mutate) -> None:
    job = yaml.safe_load(yaml.safe_dump(jobs["build-web"]))
    mutate(job)
    assert _guard_index(job) != 0
