"""Guard: every publishing image build in 200 runs under scripts/ci/retry_image_build.sh (CORE #262).

A transient reset from a Debian or Alpine mirror used to fail a publish outright. apt cannot be
allowed to retry the download itself — `Acquire::Retries=0` is the mitigation for CVE-2026-109518
and `tests/unit/test_image_security_upgrade.py` pins it — so the *build step* is retried instead:
each attempt re-runs the whole build from a clean state, with no resume for the CVE to use.

Two things can silently undo that, and this file exists to make both loud:

* the wrapper disappearing from a build step (a future edit moving back to a plain command, or to
  `docker/build-push-action`, which is a JavaScript action and cannot be wrapped in a loop at all);
* the wrapper staying in place but losing its teeth — one attempt, no backoff, or a classifier that
  treats every failure as transient and burns three full rebuilds on a real defect.

The second is the expensive one. An attempt is a FULL rebuild, because PUBLISH_CACHE_BUST busts the
cache from the upgrade layer onwards, so the tests below exercise the script's actual behaviour with
stub commands rather than only reading it: a transient failure is retried, a non-transient one is
not, and an unrecognised one is not.

The flags the shell build now has to spell out for itself — the ones `docker/build-push-action` used
to supply — are pinned here too. `provenance` carrying `builder-id` is the dangerous one: the
appliances verify `predicate.builder.id` before every deploy (CLAUDE.md contract item 5), and losing
it would publish images that no appliance will deploy.
"""

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_200 = ROOT / ".github" / "workflows" / "200-build-images.yml"
WRAPPER = ROOT / "scripts" / "ci" / "retry_image_build.sh"
WRAPPER_CALL = "scripts/ci/retry_image_build.sh"

from tests.unit.shell_support import BASH, assert_bash_available, needs_bash  # noqa: E402


def load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def build_commands() -> list[tuple[str, str]]:
    """(step name, joined command) for every `docker buildx build` in a `run:` script of 200."""
    workflow = load(WORKFLOW_200)
    commands = []
    for job in (workflow.get("jobs") or {}).values():
        for step in job.get("steps") or []:
            script = re.sub(r"\\\n\s*", " ", str(step.get("run", "")))
            for line in script.splitlines():
                if re.search(r"\bdocker\s+(?:buildx\s+)?build\b", line):
                    commands.append((str(step.get("name", "")), line.strip()))
    return commands


class TestTheWorkflowIsWired:
    def test_the_wrapper_script_exists_and_is_executable_shell(self) -> None:
        assert WRAPPER.is_file()
        assert WRAPPER.read_text(encoding="utf-8").startswith("#!/usr/bin/env bash")

    def test_every_publishing_build_is_wrapped(self) -> None:
        commands = build_commands()
        # CLI/API (one matrix step), web, migrator.
        assert len(commands) == 3, [name for name, _ in commands]
        for name, command in commands:
            assert WRAPPER_CALL in command, f"{name!r} runs a build outside the retry wrapper"
            assert command.index(WRAPPER_CALL) < command.index("docker buildx build"), (
                f"{name!r} calls the wrapper after the build instead of around it"
            )

    def test_no_build_push_action_step_remains(self) -> None:
        # A build-push-action step cannot be wrapped in a retry loop; reintroducing one would be an
        # unretried publishing build that `test_every_publishing_build_is_wrapped` cannot see.
        workflow = load(WORKFLOW_200)
        uses = [
            str(step.get("uses", ""))
            for job in (workflow.get("jobs") or {}).values()
            for step in job.get("steps") or []
        ]
        assert not [u for u in uses if u.lower().startswith("docker/build-push-action@")]

    @pytest.mark.parametrize(
        "flag",
        [
            "--output",
            "push-by-digest=true",
            "name-canonical=true",
            "push=true",
            "--provenance",
            "version=v0.2",
            "builder-id=${BUILDER_ID}",
            "--sbom true",
            "--cache-from type=gha",
            "--metadata-file",
        ],
    )
    def test_each_build_keeps_what_the_action_used_to_supply(self, flag: str) -> None:
        for name, command in build_commands():
            assert flag in command, f"{name!r} lost {flag!r} when the build became a shell command"

    def test_the_builder_id_is_this_runs_url(self) -> None:
        # What the appliances verify as `predicate.builder.id` (CLAUDE.md contract item 5), and what
        # build-push-action appended on its own before CORE #262.
        workflow = load(WORKFLOW_200)
        builder_ids = {
            str((step.get("env") or {}).get("BUILDER_ID", ""))
            for job in (workflow.get("jobs") or {}).values()
            for step in job.get("steps") or []
            if (step.get("env") or {}).get("BUILDER_ID")
        }
        assert builder_ids == {
            "${{ github.server_url }}/${{ github.repository }}"
            "/actions/runs/${{ github.run_id }}/attempts/${{ github.run_attempt }}"
        }

    def test_each_build_proves_the_builder_id_reached_the_provenance(self) -> None:
        workflow = load(WORKFLOW_200)
        checks = [
            step
            for job in (workflow.get("jobs") or {}).values()
            for step in job.get("steps") or []
            if 'grep -qF -- "$BUILDER_ID"' in str(step.get("run", ""))
        ]
        # One per build step: CLI/API, web, migrator.
        assert len(checks) == 3

    def test_the_actions_cache_runtime_is_exposed_and_sha_pinned(self) -> None:
        # Without it `--cache-to type=gha` has no credentials in a plain `run:` step.
        workflow = load(WORKFLOW_200)
        uses = [
            str(step.get("uses", ""))
            for job in (workflow.get("jobs") or {}).values()
            for step in job.get("steps") or []
            if str(step.get("uses", "")).startswith("crazy-max/ghaction-github-runtime@")
        ]
        assert len(uses) == 2, uses  # build-images and build-web
        for ref in uses:
            assert re.fullmatch(r"crazy-max/ghaction-github-runtime@[0-9a-f]{40}", ref), ref


class TestTheWrapperParameters:
    def test_more_than_one_attempt_and_a_real_backoff_are_the_default(self) -> None:
        text = WRAPPER.read_text(encoding="utf-8")
        attempts = re.search(r"ATTEMPTS=\"\$\{RETRY_IMAGE_BUILD_ATTEMPTS:-(\d+)\}\"", text)
        backoff = re.search(
            r"BACKOFF_SECONDS=\"\$\{RETRY_IMAGE_BUILD_BACKOFF_SECONDS:-(\d+)\}\"", text
        )
        assert attempts and int(attempts.group(1)) >= 2, "one attempt is not a retry"
        assert backoff and int(backoff.group(1)) >= 1, "retrying with no backoff hits the same node"

    def test_the_observed_failure_is_classified_transient(self) -> None:
        # The line that failed the publish in CORE #166.
        text = WRAPPER.read_text(encoding="utf-8")
        assert "Connection reset by peer" in text
        assert "E: Failed to fetch" in text

    @pytest.mark.parametrize(
        "pattern",
        [
            "Hash Sum mismatch",  # integrity failure, never papered over
            "404 +Not Found",  # the package is gone
            "Unable to locate package",
            "no space left on device",
            "unknown instruction",  # a Dockerfile defect
        ],
    )
    def test_the_never_retry_list_names_the_failures_that_must_fail_fast(
        self, pattern: str
    ) -> None:
        never_retry = WRAPPER.read_text(encoding="utf-8").split("NEVER_RETRY_PATTERNS=(", 1)
        assert len(never_retry) == 2, "the never-retry list is gone"
        assert pattern in never_retry[1].split(")\n", 1)[0]


@needs_bash
class TestTheWrapperBehaves:
    """The script is run for real: a guard that only reads the file cannot see a broken loop."""

    def run(
        self,
        *,
        script: str,
        attempts: str = "3",
        backoff: str = "1",
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess:
        shell = assert_bash_available()
        return subprocess.run(
            [shell, str(WRAPPER), "test image", shell, "-c", script],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
            env={
                **os.environ,
                "RETRY_IMAGE_BUILD_ATTEMPTS": attempts,
                "RETRY_IMAGE_BUILD_BACKOFF_SECONDS": backoff,
                **(extra_env or {}),
            },
        )

    def test_a_build_that_succeeds_runs_once(self) -> None:
        done = self.run(script="echo built; exit 0")
        assert done.returncode == 0, done.stderr
        assert done.stdout.count("attempt 1/3") == 1
        assert "attempt 2/3" not in done.stdout

    def test_a_transient_failure_is_retried_and_can_succeed(self, tmp_path: Path) -> None:
        # Fails with a mirror reset once, then succeeds — the CORE #166 failure exactly.
        script = (
            'if [ -f "$MARK" ]; then echo built; exit 0; fi; '
            'touch "$MARK"; '
            "echo 'E: Failed to fetch http://deb.debian.org/libgvc6.deb  "
            "Error reading from server - read (104: Connection reset by peer)'; exit 100"
        )
        done = self.run(script=script, extra_env={"MARK": (tmp_path / "attempted").as_posix()})
        assert done.returncode == 0, done.stdout + done.stderr
        assert "attempt 2/3" in done.stdout
        assert "succeeded on attempt 2" in done.stdout

    def test_a_persistent_transient_failure_stops_at_the_attempt_limit(self) -> None:
        done = self.run(script="echo 'Connection reset by peer'; exit 100")
        assert done.returncode == 100, done.stdout
        assert done.stdout.count("Building test image") == 3
        assert "after 3 attempts" in done.stdout

    def test_a_non_transient_failure_fails_on_the_first_attempt(self) -> None:
        # The anti-masking property: a real defect must not cost three full rebuilds.
        done = self.run(script="echo 'ERROR: tsc: Type error in app/page.tsx'; exit 2")
        assert done.returncode == 2, done.stdout
        assert done.stdout.count("Building test image") == 1
        assert "not a transient network error" in done.stdout

    def test_a_fatal_line_beats_a_transient_one_in_the_same_log(self) -> None:
        # "E: Failed to fetch ... 404  Not Found" is a package that is gone, not a hiccup.
        done = self.run(
            script="echo 'E: Failed to fetch http://deb.debian.org/x.deb  404  Not Found'; exit 100"
        )
        assert done.returncode == 100, done.stdout
        assert done.stdout.count("Building test image") == 1

    def test_an_unrecognised_failure_is_not_retried(self) -> None:
        done = self.run(script="echo 'something nobody has seen before'; exit 3")
        assert done.returncode == 3, done.stdout
        assert done.stdout.count("Building test image") == 1

    def test_an_attempt_count_that_would_disable_the_retry_is_refused(self) -> None:
        for bad in ("1", "0", "three"):
            done = self.run(script="exit 0", attempts=bad)
            assert done.returncode == 2, f"attempts={bad!r} was accepted"
            assert "must be an integer >= 2" in done.stderr

    def test_an_empty_override_falls_back_to_the_default_rather_than_to_one(self) -> None:
        # `${VAR:-3}` treats empty as unset. An unset or blank variable must not be a way to end up
        # with a single attempt by accident.
        done = self.run(script="exit 0", attempts="")
        assert done.returncode == 0, done.stderr
        assert "attempt 1/3" in done.stdout

    def test_the_wrapper_needs_a_command(self) -> None:
        shell = assert_bash_available()
        done = subprocess.run(
            [shell, str(WRAPPER), "test image"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert done.returncode == 2
        assert "usage:" in done.stderr


def test_ci_has_a_usable_shell() -> None:
    if os.environ.get("CI"):
        assert BASH is not None, "CI must run the behavioural guards, not skip them"
