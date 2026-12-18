"""Static and synthetic regression checks for the existing Python source gate.

These checks do not execute Ruff or establish GitHub branch protection.
"""

import re
import tomllib
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/300-test-codebase.yml"
HOOKS = ROOT / ".pre-commit-config.yaml"
PROJECT = ROOT / "pyproject.toml"
SHA_PIN = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")


def load_contract() -> tuple[dict, dict, dict]:
    return (
        yaml.safe_load(WORKFLOW.read_text(encoding="utf-8")),
        yaml.safe_load(HOOKS.read_text(encoding="utf-8")),
        tomllib.loads(PROJECT.read_text(encoding="utf-8")),
    )


def assert_source_gate(workflow: dict, hooks: dict, project: dict) -> None:
    """Reject changes that silently bypass or narrow the existing Ruff gate."""
    events = workflow.get("on", workflow.get(True))
    for event in ("push", "pull_request"):
        assert events[event] == {"branches": ["main", "develop"]}
    assert "workflow_dispatch" in events

    job = workflow["jobs"]["lint"]
    assert job.get("permissions") == {"contents": "read"}
    assert not ({"if", "continue-on-error", "needs"} & job.keys())
    steps = job["steps"]
    assert all(not ({"if", "continue-on-error"} & step.keys()) for step in steps)
    assert all(SHA_PIN.fullmatch(step["uses"]) for step in steps if "uses" in step)
    checkout = next(step for step in steps if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["persist-credentials"] is False
    scripts = [step["run"] for step in steps if "run" in step]
    assert "pre-commit run ruff --all-files --show-diff-on-failure" in scripts

    ruff_repo = next(
        repo
        for repo in hooks["repos"]
        if repo["repo"] == "https://github.com/astral-sh/ruff-pre-commit"
    )
    assert re.fullmatch(r"v\d+\.\d+\.\d+", ruff_repo["rev"])
    hook = next(hook for hook in ruff_repo["hooks"] if hook["id"] == "ruff")
    assert hook["args"] == ["--fix", "--exit-non-zero-on-fix"]
    assert not ({"files", "exclude", "stages", "types", "types_or"} & hook.keys())
    assert not ({"files", "exclude", "default_stages"} & hooks.keys())

    config = project["tool"]["ruff"]
    lint = config["lint"]
    assert "S" in lint["select"]
    assert not ({"extend-ignore"} & lint.keys())
    assert set(lint["ignore"]) == {"E501", "S101", "S603", "S607", "N818", "S108", "S311"}
    assert lint["per-file-ignores"] == {"tests/*": ["S", "N"]}
    assert "exclude" not in config
    assert set(config["extend-exclude"]) == {".claude", ".agents", ".codex", ".kiro", "*.md"}


def test_existing_source_gate_contract() -> None:
    assert_source_gate(*load_contract())


@pytest.mark.parametrize(
    "mutation",
    [
        "disable_job",
        "ignore_failure",
        "mutable_action",
        "narrow_trigger",
        "narrow_hook",
        "drop_security_rules",
        "ignore_all_security_rules",
        "widen_file_exclusion",
        "root_exclude_narrowing",
        "write_permissions",
        "persist_credentials",
    ],
)
def test_contract_rejects_bypasses(mutation: str) -> None:
    workflow, hooks, project = deepcopy(load_contract())
    job = workflow["jobs"]["lint"]
    ruff_repo = next(repo for repo in hooks["repos"] if repo["repo"].endswith("/ruff-pre-commit"))
    if mutation == "disable_job":
        job["if"] = False
    elif mutation == "ignore_failure":
        job["steps"][-2]["continue-on-error"] = True
    elif mutation == "mutable_action":
        job["steps"][0]["uses"] = "actions/checkout@v7"
    elif mutation == "narrow_trigger":
        workflow[True]["pull_request"]["paths"] = ["cna/**"]
    elif mutation == "narrow_hook":
        ruff_repo["hooks"][0]["files"] = "^cna/"
    elif mutation == "drop_security_rules":
        project["tool"]["ruff"]["lint"]["select"].remove("S")
    elif mutation == "ignore_all_security_rules":
        project["tool"]["ruff"]["lint"]["ignore"].append("S")
    elif mutation == "widen_file_exclusion":
        project["tool"]["ruff"]["lint"]["per-file-ignores"]["apps/*"] = ["S"]
    elif mutation == "root_exclude_narrowing":
        project["tool"]["ruff"]["exclude"] = ["cna/**"]
    elif mutation == "write_permissions":
        job["permissions"] = {"contents": "write"}
    elif mutation == "persist_credentials":
        job["steps"][0]["with"]["persist-credentials"] = True

    with pytest.raises(AssertionError):
        assert_source_gate(workflow, hooks, project)
