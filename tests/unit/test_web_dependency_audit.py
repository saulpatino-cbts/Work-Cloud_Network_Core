"""Static and synthetic checks of the web dependency-audit workflow wiring."""

import re
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/300-test-codebase.yml"
SHA_PIN = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
NPM_CONFIG_FILES = (ROOT / ".npmrc", ROOT / "apps/cna-web/.npmrc")


def assert_no_dev_dependency_omission(
    workflow: dict, npmrc_overrides: dict[Path, str] | None = None
) -> None:
    scopes = [workflow, *workflow.get("jobs", {}).values()]
    scopes.extend(
        step for job in workflow.get("jobs", {}).values() for step in job.get("steps", [])
    )
    for scope in scopes:
        for name, value in scope.get("env", {}).items():
            name, value = name.lower(), str(value).strip().lower()
            if name == "node_env":
                assert value != "production"
            elif name in {"npm_config_omit", "npm_config_omit[]"}:
                assert "dev" not in value.replace(",", " ").split()
            elif name == "npm_config_production":
                assert value not in {"true", "1", "yes", "on"}
            elif name == "npm_config_only":
                assert value not in {"prod", "production"}

    npmrc_overrides = npmrc_overrides or {}
    for path in NPM_CONFIG_FILES:
        content = npmrc_overrides.get(
            path, path.read_text(encoding="utf-8") if path.is_file() else ""
        )
        for line in content.splitlines():
            setting = line.partition("#")[0].strip()
            if not setting or "=" not in setting:
                continue
            name, value = (part.strip().lower() for part in setting.split("=", 1))
            value = value.replace(",", " ").split()
            if name in {"omit", "omit[]"}:
                assert "dev" not in value
            elif name == "production":
                assert not any(item in {"true", "1", "yes", "on"} for item in value)
            elif name == "only":
                assert not any(item in {"prod", "production"} for item in value)


def assert_web_audit(workflow: dict, npmrc_overrides: dict[Path, str] | None = None) -> None:
    assert_no_dev_dependency_omission(workflow, npmrc_overrides)
    events = workflow.get("on", workflow.get(True))
    for event in ("push", "pull_request"):
        assert events[event] == {"branches": ["main", "develop"]}
    assert "workflow_dispatch" in events
    assert "env" not in workflow
    assert workflow["permissions"] == {"contents": "read", "pull-requests": "read"}

    job = workflow["jobs"]["web"]
    assert not ({"if", "needs", "continue-on-error", "env", "permissions"} & job.keys())
    assert job["defaults"]["run"] == {"working-directory": "apps/cna-web"}
    steps = job["steps"]
    assert all(SHA_PIN.fullmatch(step["uses"]) for step in steps if "uses" in step)
    cache = next(step for step in steps if step.get("name") == "Cache npm")
    assert "apps/cna-web/package-lock.json" in cache["with"]["key"]
    assert (ROOT / "apps/cna-web/package-lock.json").is_file()
    installs = [i for i, step in enumerate(steps) if step.get("name") == "Install"]
    audits = [i for i, step in enumerate(steps) if step.get("name") == "Audit npm dependencies"]
    assert len(installs) == len(audits) == 1
    install, audit = steps[installs[0]], steps[audits[0]]
    assert installs[0] < audits[0]
    assert audits[0] == installs[0] + 1
    assert install["run"].splitlines() == ["node --version", "npm ci --no-audit --no-fund"]
    assert audit["run"] == "npm audit --audit-level=high"
    for step in (install, audit):
        assert not ({"if", "continue-on-error", "working-directory", "shell", "env"} & step.keys())


def test_web_audit_contract() -> None:
    assert_web_audit(yaml.safe_load(WORKFLOW.read_text(encoding="utf-8")))


@pytest.mark.parametrize(
    "mutation",
    [
        "job_condition",
        "job_soft_fail",
        "audit_condition",
        "audit_soft_fail",
        "audit_fallback",
        "omit_dev",
        "intervening_failure",
        "workflow_production_env",
        "job_production_env",
        "step_production_env",
        "npm_config_omit_dev",
        "npmrc_omit_dev",
        "before_install",
        "install_without_ci",
        "wrong_directory",
        "narrow_trigger",
        "mutable_action",
        "wrong_lockfile",
    ],
)
def test_web_audit_rejects_bypasses(mutation: str) -> None:
    workflow = deepcopy(yaml.safe_load(WORKFLOW.read_text(encoding="utf-8")))
    job = workflow["jobs"]["web"]
    steps = job["steps"]
    install = next(step for step in steps if step.get("name") == "Install")
    audit = next(step for step in steps if step.get("name") == "Audit npm dependencies")
    npmrc_overrides = None
    if mutation == "job_condition":
        job["if"] = False
    elif mutation == "job_soft_fail":
        job["continue-on-error"] = True
    elif mutation == "audit_condition":
        audit["if"] = False
    elif mutation == "audit_soft_fail":
        audit["continue-on-error"] = True
    elif mutation == "audit_fallback":
        audit["run"] += " || true"
    elif mutation == "omit_dev":
        audit["run"] += " --omit=dev"
    elif mutation == "intervening_failure":
        steps.insert(
            steps.index(install) + 1,
            {"name": "Fail before audit", "run": "exit 1"},
        )
    elif mutation == "workflow_production_env":
        workflow["env"] = {"NODE_ENV": "production"}
    elif mutation == "job_production_env":
        job["env"] = {"NODE_ENV": "production"}
    elif mutation == "step_production_env":
        steps[0]["env"] = {"NODE_ENV": "production"}
    elif mutation == "npm_config_omit_dev":
        steps[0]["env"] = {"npm_config_omit": "dev"}
    elif mutation == "npmrc_omit_dev":
        npmrc_overrides = {ROOT / "apps/cna-web/.npmrc": "omit=dev\n"}
    elif mutation == "before_install":
        steps.remove(audit)
        steps.insert(steps.index(install), audit)
    elif mutation == "install_without_ci":
        install["run"] = "npm install"
    elif mutation == "wrong_directory":
        audit["working-directory"] = "."
    elif mutation == "narrow_trigger":
        workflow[True]["pull_request"]["paths"] = ["apps/cna-web/**"]
    elif mutation == "mutable_action":
        steps[0]["uses"] = "actions/checkout@v7"
    elif mutation == "wrong_lockfile":
        next(step for step in steps if step.get("name") == "Cache npm")["with"]["key"] = "web"

    with pytest.raises(AssertionError):
        assert_web_audit(workflow, npmrc_overrides)
