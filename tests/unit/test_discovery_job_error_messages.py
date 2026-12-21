"""CORE #319: every DiscoveryJob.errorMessage the API writes is on the web allow-list.

The web shows a stored ``errorMessage`` as-is only when it is one of the
messages in ``tests/fixtures/discovery_job_error_messages.json`` (``exact``)
or matches one of its ``patterns``; anything else is shown as fixed text. This
pins the API's writers in ``apps/cna-api/main.py`` against that fixture, so a
new or reworded message cannot silently become "unknown" — or a raw one shown.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import re
import sys
import types
from pathlib import Path

import pytest

from cna.api_errors import _CLIENT_MESSAGE

_REPO_ROOT = Path(__file__).resolve().parents[2]
_API_MAIN = _REPO_ROOT / "apps" / "cna-api" / "main.py"
_FIXTURE = _REPO_ROOT / "tests" / "fixtures" / "discovery_job_error_messages.json"
_MESSAGES = json.loads(_FIXTURE.read_text(encoding="utf-8"))
_EXACT: frozenset[str] = frozenset(_MESSAGES["exact"])
_PATTERNS = tuple(re.compile(pattern) for pattern in _MESSAGES["patterns"])

# main.py's errorMessage writers that are not a module-level constant: the
# sanitized client message (Azure) and the AWS refusal or sanitized message
# (AWS). Both are checked below by value.
_DYNAMIC_WRITER_ARGS = frozenset({"sanitized.client_message", "error_message"})
# Detail strings /discovery/start answers with that the web stores verbatim.
_START_DETAIL_CONSTANTS = ("_DISCOVERY_BUSY_ERROR", "_RESTARTING_JOB_ERROR")


def _allowed(message: str) -> bool:
    return message in _EXACT or any(pattern.search(message) for pattern in _PATTERNS)


def _module_str_constants(tree: ast.Module) -> dict[str, str]:
    constants: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        else:
            continue
        if isinstance(target, ast.Name) and isinstance(value, ast.Constant):
            if isinstance(value.value, str):
                constants[target.id] = value.value
    return constants


def _writer_args(tree: ast.Module) -> list[ast.expr]:
    """The message argument of every ``_fail_job`` call and ``errorMessage=`` keyword."""
    args: list[ast.expr] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name) and node.func.id == "_fail_job" and len(node.args) >= 2:
            args.append(node.args[1])
        args.extend(kw.value for kw in node.keywords if kw.arg == "errorMessage")
    return args


@pytest.fixture(scope="module")
def main_tree() -> ast.Module:
    return ast.parse(_API_MAIN.read_text(encoding="utf-8"))


def test_every_job_message_constant_is_allowed(main_tree):
    constants = _module_str_constants(main_tree)
    job_messages = {
        name: value
        for name, value in constants.items()
        if name.endswith(("_JOB_ERROR", "_JOB_MESSAGE")) or name in _START_DETAIL_CONSTANTS
    }
    assert set(job_messages) >= {
        "_STALE_JOB_ERROR",
        "_SHUTDOWN_JOB_ERROR",
        "_RESTARTING_JOB_ERROR",
        "_CANCELLED_JOB_MESSAGE",
        "_NEVER_STARTED_JOB_ERROR",
        "_DISCOVERY_BUSY_ERROR",
    }
    for name, value in job_messages.items():
        assert value in _EXACT, f"{name} is not on the web allow-list: {value!r}"


def test_every_literal_writer_produces_an_allowed_value(main_tree):
    constants = _module_str_constants(main_tree)
    args = _writer_args(main_tree)
    assert args, "no errorMessage writers found in main.py"
    for arg in args:
        if isinstance(arg, ast.Name) and arg.id in constants:
            assert constants[arg.id] in _EXACT, f"{arg.id} is not on the web allow-list"
        elif isinstance(arg, ast.Constant):
            assert _allowed(arg.value), f"literal errorMessage not allowed: {arg.value!r}"
        else:
            assert ast.unparse(arg) in _DYNAMIC_WRITER_ARGS, f"unknown writer: {ast.unparse(arg)}"


@pytest.mark.parametrize("category", list(_CLIENT_MESSAGE))
def test_sanitized_client_messages_are_allowed(category):
    assert _CLIENT_MESSAGE[category] in _EXACT


@pytest.mark.skipif(
    importlib.util.find_spec("fastapi") is None or importlib.util.find_spec("boto3") is None,
    reason="needs the API extra",
)
class TestAwsRefusalMessages:
    @pytest.fixture
    def api_main(self, monkeypatch) -> types.ModuleType:
        monkeypatch.setenv("DATABASE_URL", "")
        monkeypatch.delenv("CNA_API_TOKEN", raising=False)
        monkeypatch.delenv("CNA_APPLIANCE_CLOUD", raising=False)
        if str(_REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(_REPO_ROOT))
        name = "cna_api_main_under_test_job_error_messages"
        spec = importlib.util.spec_from_file_location(name, _API_MAIN)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module

    @pytest.mark.parametrize(
        "category",
        [
            "assume_role_denied",
            "own_account_refused",
            "external_id_not_enforced",
            "trust_probe_failed",
            "list_accounts_denied",
        ],
    )
    def test_every_refusal_category_is_allowed(self, api_main, category):
        from cna.modules.network.discovery import aws_discovery

        assert category in {
            aws_discovery.ASSUME_ROLE_DENIED,
            aws_discovery.OWN_ACCOUNT_REFUSED,
            aws_discovery.EXTERNAL_ID_NOT_ENFORCED,
            aws_discovery.TRUST_PROBE_FAILED,
            aws_discovery.LIST_ACCOUNTS_DENIED,
        }
        exc = aws_discovery.AwsAssumeRoleError(
            "arn:aws:iam::123456789012:role/CNADiscovery is refused.",
            category=category,
            remediation="Fix the role.",
        )
        message = api_main._aws_refusal_message(exc)
        assert message is not None
        assert _allowed(message)

    def test_start_detail_prefix_is_allowed(self, api_main):
        prefix = api_main.STORED_AWS_CREDENTIAL_REFUSED_PREFIX
        assert _allowed(f"{prefix} AWS credential mode AMBIENT is not accepted by the API.")
