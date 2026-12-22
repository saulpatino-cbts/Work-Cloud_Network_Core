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


# The AWS refusals, as whole templates (apps/cna-web/lib/aws-refusal-messages.ts).
_ROLE_FIELD = "{role}"
_MODE_FIELD = "{mode}"
_AWS_REFUSALS: dict[str, dict] = _MESSAGES["aws_refusals"]
_CREDENTIAL_REFUSALS: list[str] = _MESSAGES["aws_credential_refusals"]
_CREDENTIAL_MODE_REFUSED: str = _MESSAGES["aws_credential_mode_refused"]
_CREDENTIAL_MODES: list[str] = _MESSAGES["aws_credential_modes"]
_ROLE_ARN = _MESSAGES["aws_role_arn_pattern"]
_STORED_CREDENTIAL_PREFIX = "Re-save this AWS credential on Cloud Credentials:"


def _template_pattern(template: str) -> str:
    return _ROLE_ARN.join(re.escape(part) for part in template.split(_ROLE_FIELD))


_AWS_REFUSAL_RE = re.compile(
    "|".join(
        re.escape(f"AWS discovery refused ({category}): ")
        + "(?:"
        + "|".join(_template_pattern(m) for m in refusal["messages"])
        + ")"
        + f"(?:{re.escape(' Fix: ' + refusal['remediation'])})?"
        for category, refusal in _AWS_REFUSALS.items()
    )
)
_CREDENTIAL_REFUSED_MESSAGES = frozenset(
    f"{_STORED_CREDENTIAL_PREFIX} {body.replace(_MODE_FIELD, mode)}"
    for body in [*_CREDENTIAL_REFUSALS, _CREDENTIAL_MODE_REFUSED]
    for mode in _CREDENTIAL_MODES
)


def _allowed(message: str) -> bool:
    return (
        message in _EXACT
        or any(pattern.search(message) for pattern in _PATTERNS)
        or _AWS_REFUSAL_RE.fullmatch(message) is not None
        or message in _CREDENTIAL_REFUSED_MESSAGES
    )


# The open tails of "AWS discovery refused (<category>): " and "Re-save this AWS
# credential on Cloud Credentials: " are safe only while every AwsAssumeRoleError
# and CredentialSourceError is built from fixed text. These are the only values
# an f-string message or remediation may format (ast.unparse form): the role ARN
# (the operator's own input), the probe text built from it, the mode name, and
# module constants. Never an exception, str(e) or a botocore .response.
_REFUSAL_SOURCES = (
    _REPO_ROOT / "cna" / "modules" / "network" / "discovery" / "aws_discovery.py",
    _REPO_ROOT / "cna" / "core" / "auth.py",
)
_REFUSAL_ERRORS = frozenset({"AwsAssumeRoleError", "CredentialSourceError"})
_ALLOWED_FORMATTED_VALUES = frozenset(
    {
        "role",
        "role_arn",
        "self.opts.org_role_arn",
        "accepted",
        "source.value",
        "' / '.join(AWS_PARTITIONS)",
        "APPLIANCE_CLOUD_ENV",
        "APPLIANCE_CLOUD_AWS",
    }
)
# `accepted` is a loop variable over these functions' own f-strings; every
# f-string in them is held to the same allowlist.
_FUNCTIONS_FEEDING_LOCALS = frozenset({"refuse_unsafe_appliance_trust"})


def _module_constant_names(tree: ast.Module) -> set[str]:
    """Upper-case module names bound to string text built from no call or attribute."""
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        textual = isinstance(value, ast.Constant | ast.JoinedStr | ast.BinOp) and not any(
            isinstance(part, ast.Call | ast.Attribute | ast.Subscript) for part in ast.walk(value)
        )
        if textual:
            names.update(t.id for t in targets if isinstance(t, ast.Name) and t.id.isupper())
    return names


def _fstring_violations(node: ast.JoinedStr) -> list[str]:
    return [
        ast.unparse(part.value)
        for part in node.values
        if isinstance(part, ast.FormattedValue)
        and ast.unparse(part.value) not in _ALLOWED_FORMATTED_VALUES
    ]


def _refusal_arg_violations(arg: ast.expr, constants: set[str]) -> list[str]:
    """Why ``arg`` is not fixed text; empty when it is."""
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return []
    if isinstance(arg, ast.Name) and (arg.id in constants or arg.id in _ALLOWED_FORMATTED_VALUES):
        return []
    if isinstance(arg, ast.JoinedStr):
        return _fstring_violations(arg)
    return [ast.unparse(arg)]


def _refusal_violations(source: str) -> list[str]:
    tree = ast.parse(source)
    constants = _module_constant_names(tree)
    violations: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in _REFUSAL_ERRORS
        ):
            for arg in [*node.args, *(kw.value for kw in node.keywords)]:
                violations += [
                    f"line {node.lineno}: {v}" for v in _refusal_arg_violations(arg, constants)
                ]
        if isinstance(node, ast.FunctionDef) and node.name in _FUNCTIONS_FEEDING_LOCALS:
            for inner in ast.walk(node):
                if isinstance(inner, ast.JoinedStr):
                    violations += [f"line {inner.lineno}: {v}" for v in _fstring_violations(inner)]
    return violations


def _refusal_constructions(source: str) -> int:
    return sum(
        1
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in _REFUSAL_ERRORS
    )


@pytest.mark.parametrize("path", _REFUSAL_SOURCES, ids=lambda p: p.name)
def test_refusal_errors_are_built_from_fixed_text(path):
    source = path.read_text(encoding="utf-8")
    assert _refusal_constructions(source) > 0
    assert _refusal_violations(source) == []


@pytest.mark.parametrize(
    "construction",
    [
        'AwsAssumeRoleError(f"AssumeRole failed: {e}", category="x")',
        'AwsAssumeRoleError("denied", category="x", remediation=str(e))',
        'AwsAssumeRoleError(f"{role}: {e.response}", category="x")',
        "CredentialSourceError(e)",
        'CredentialSourceError("bad", remediation=f"{exc}")',
    ],
)
def test_refusal_check_catches_provider_text(construction):
    assert _refusal_violations(construction) != []


# How each allowed formatted value renders in a template: the role ARN becomes
# {role}, the mode {mode}; module constants take their value.
def _template_values() -> dict[str, str]:
    from cna.core import auth

    return {
        "role": _ROLE_FIELD,
        "role_arn": _ROLE_FIELD,
        "self.opts.org_role_arn": _ROLE_FIELD,
        "source.value": _MODE_FIELD,
        "' / '.join(AWS_PARTITIONS)": " / ".join(auth.AWS_PARTITIONS),
        "APPLIANCE_CLOUD_ENV": auth.APPLIANCE_CLOUD_ENV,
        "APPLIANCE_CLOUD_AWS": auth.APPLIANCE_CLOUD_AWS,
    }


def _render(node: ast.expr, constants: dict[str, str], locals_: dict[str, list[str]]) -> list[str]:
    """Every text ``node`` can produce, its formatted values as template fields."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.Name) and node.id in constants:
        return [constants[node.id]]
    if isinstance(node, ast.Name) and node.id in locals_:
        return locals_[node.id]
    assert isinstance(node, ast.JoinedStr), ast.unparse(node)
    texts = [""]
    for part in node.values:
        if isinstance(part, ast.FormattedValue):
            options = (
                _render(part.value, constants, locals_)
                if (isinstance(part.value, ast.Name) and part.value.id in locals_)
                else [_template_values()[ast.unparse(part.value)]]
            )
        else:
            options = _render(part, constants, locals_)
        texts = [text + option for text in texts for option in options]
    return texts


def _probe_texts(tree: ast.Module, constants: dict[str, str]) -> dict[str, list[str]]:
    """``accepted``: the second element of each probe in refuse_unsafe_appliance_trust."""
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in _FUNCTIONS_FEEDING_LOCALS:
            for inner in ast.walk(node):
                if (
                    isinstance(inner, ast.AnnAssign)
                    and isinstance(inner.target, ast.Name)
                    and inner.target.id == "probes"
                    and isinstance(inner.value, ast.Tuple)
                ):
                    return {
                        "accepted": [
                            text
                            for probe in inner.value.elts
                            for text in _render(probe.elts[1], constants, {})
                        ]
                    }
    raise AssertionError("refuse_unsafe_appliance_trust probes not found")


def _keyword(call: ast.Call, name: str) -> ast.expr:
    return next(kw.value for kw in call.keywords if kw.arg == name)


def test_every_aws_refusal_construction_is_a_pinned_template():
    path = _REFUSAL_SOURCES[0]
    tree = ast.parse(path.read_text(encoding="utf-8"))
    constants = _module_str_constants(tree)
    locals_ = _probe_texts(tree, constants)
    built: dict[str, dict] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "AwsAssumeRoleError":
            category = _render(_keyword(node, "category"), constants, {})[0]
            entry = built.setdefault(category, {"messages": [], "remediation": None})
            entry["messages"] += _render(node.args[0], constants, locals_)
            (remediation,) = _render(_keyword(node, "remediation"), constants, {})
            assert entry["remediation"] in (None, remediation), category
            entry["remediation"] = remediation
    assert built == _AWS_REFUSALS


def test_every_credential_refusal_construction_is_a_pinned_template():
    tree = ast.parse(_REFUSAL_SOURCES[1].read_text(encoding="utf-8"))
    constants = _module_str_constants(tree)
    built = [
        f"{message} {remediation}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "CredentialSourceError"
        for message in _render(node.args[0], constants, {})
        for remediation in _render(_keyword(node, "remediation"), constants, {})
    ]
    assert sorted(built) == sorted(_CREDENTIAL_REFUSALS)


def test_credential_mode_refusal_is_the_pinned_template(main_tree):
    rendered = [
        text
        for node in ast.walk(main_tree)
        if isinstance(node, ast.JoinedStr)
        and any(
            isinstance(p, ast.Constant) and "is not accepted by the API" in str(p.value)
            for p in node.values
        )
        for text in _render(node, {}, {})
    ]
    assert rendered == [_CREDENTIAL_MODE_REFUSED]


def test_credential_modes_are_the_enum_values():
    from cna.core.auth import AwsCredentialSource

    assert _CREDENTIAL_MODES == [mode.value for mode in AwsCredentialSource]


_PRISMA_SCHEMA = _REPO_ROOT / "apps" / "cna-web" / "prisma" / "schema.prisma"
_NOT_QUEUED_TEMPLATE = "job is {status}, not QUEUED — it cannot be started again"


def test_not_queued_detail_allows_only_the_job_status_enum():
    """CORE #324: start_discovery's 409 status slot is the Prisma enum, nothing wider."""
    schema = _PRISMA_SCHEMA.read_text(encoding="utf-8")
    body = re.search(r"enum DiscoveryJobStatus \{([^}]*)\}", schema)
    assert body is not None
    statuses = [token for token in body.group(1).split() if re.fullmatch(r"[A-Z_]+", token)]
    assert statuses == ["QUEUED", "RUNNING", "COMPLETED", "FAILED", "CANCELLED"]
    for status in statuses:
        assert _allowed(_NOT_QUEUED_TEMPLATE.format(status=status))
    for forged in ("RG_SECRET_324", "ACCOUNT_123456789012", "QUEUEDX"):
        assert not _allowed(_NOT_QUEUED_TEMPLATE.format(status=forged))


@pytest.mark.parametrize(
    "message",
    [
        f"{_STORED_CREDENTIAL_PREFIX} RequestId: 5e1f-SENTINEL-319",
        f"{_STORED_CREDENTIAL_PREFIX} AWS credential mode LEAK is not accepted by the API.",
        "AWS discovery refused (assume_role_denied): RequestId: 5e1f-SENTINEL-319",
        "AWS discovery refused (assume_role_denied): AssumeRole failed for "
        "arn:aws:iam::123456789012:role/R: access denied. Fix: RequestId: SENTINEL",
        "AWS discovery refused (list_accounts_denied): arn:aws:iam::123456789012:role/R "
        "may not call organizations:ListAccounts. RequestId: SENTINEL",
        "AWS discovery refused (own_account_refused): arn:aws:iam::12345:role/R is in this "
        "appliance's own AWS account; refusing to assume it.",
    ],
)
def test_refusal_shaped_provider_text_is_not_allowed(message):
    assert not _allowed(message)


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
        refusal = _AWS_REFUSALS[category]
        for template in refusal["messages"]:
            text = template.replace(_ROLE_FIELD, "arn:aws:iam::123456789012:role/CNADiscovery")
            for remediation in (refusal["remediation"], ""):
                exc = aws_discovery.AwsAssumeRoleError(
                    text, category=category, remediation=remediation
                )
                message = api_main._aws_refusal_message(exc)
                assert message is not None
                assert _allowed(message)
            tampered = aws_discovery.AwsAssumeRoleError(
                text, category=category, remediation="RequestId: SENTINEL"
            )
            assert not _allowed(api_main._aws_refusal_message(tampered))

    def test_start_detail_prefix_is_the_pinned_prefix(self, api_main):
        assert api_main.STORED_AWS_CREDENTIAL_REFUSED_PREFIX == _STORED_CREDENTIAL_PREFIX

    @pytest.mark.parametrize(
        ("mode", "role_arn", "key_id", "secret", "external_id"),
        [
            ("AMBIENT", "arn:aws:iam::123456789012:role/R", None, None, None),
            ("ACCESS_KEY", "not-an-arn", "AKIA", "s", None),
            ("ACCESS_KEY", "arn:aws:iam::123456789012:role/R", "AKIA", None, None),
            ("APPLIANCE_IDENTITY", "arn:aws:iam::123456789012:role/R", "AKIA", "s", None),
            ("APPLIANCE_IDENTITY", "arn:aws:iam::123456789012:role/R", None, None, None),
            ("ACCESS_KEY", "arn:aws:iam::123456789012:role/R", "AKIA", "s", "x"),
        ],
    )
    def test_start_refusal_details_are_allowed(
        self, api_main, mode, role_arn, key_id, secret, external_id
    ):
        from fastapi import HTTPException

        from cna.core.auth import AwsCredentialSource

        with pytest.raises(HTTPException) as caught:
            api_main._refuse_aws_credential_source(
                AwsCredentialSource(mode),
                role_arn=role_arn,
                access_key_id=key_id,
                secret_access_key=secret,
                external_id=external_id,
                detail_prefix=api_main.STORED_AWS_CREDENTIAL_REFUSED_PREFIX,
            )
        assert caught.value.detail in _CREDENTIAL_REFUSED_MESSAGES


# CORE #319 review (PRRT_kwDOUbVS1c7HPIQ0): BearerTokenMiddleware answers a
# mismatched CNA_API_TOKEN with {"detail": "unauthorized"}, which the web stores
# as the job's errorMessage (sanitizeBackendDetail). It must stay displayable.
def test_api_token_middleware_detail_is_allowed() -> None:
    tree = ast.parse((_REPO_ROOT / "apps" / "cna-api" / "auth.py").read_text(encoding="utf-8"))
    details = [
        value.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
        for key, value in zip(node.keys, node.values, strict=True)
        if isinstance(key, ast.Constant)
        and key.value == "detail"
        and isinstance(value, ast.Constant)
        and isinstance(value.value, str)
    ]
    assert details == ["unauthorized"]
    assert all(detail in _EXACT for detail in details)


def _expand(value: object) -> str:
    """The aws_credential_vectors.json ``repeat`` / ``concat`` encodings, as in test_auth.py."""
    if isinstance(value, dict) and "repeat" in value:
        return value["repeat"] * value["count"]
    if isinstance(value, dict) and "concat" in value:
        return "".join(_expand(part) for part in value["concat"])
    assert isinstance(value, str)
    return value


_VALID_ROLE_ARNS = [
    f"arn:{v['partition']}:iam::{v['account_id']}:role{_expand(v['path'])}{_expand(v['name'])}"
    for v in json.loads(
        (_REPO_ROOT / "tests" / "fixtures" / "aws_credential_vectors.json").read_text(
            encoding="utf-8"
        )
    )["role_arns"]
    if v["ok"]
]


# CORE #319 review (PRRT_kwDOUbVS1c7HPIQK): the {role} slot accepts every role
# ARN the shared validators accept, so no current refusal loses its remediation.
@pytest.mark.parametrize("role_arn", _VALID_ROLE_ARNS)
def test_every_valid_role_arn_fills_a_refusal_template(role_arn: str) -> None:
    from cna.core.auth import parse_aws_role_arn

    parse_aws_role_arn(role_arn)
    for category, refusal in _AWS_REFUSALS.items():
        for template in refusal["messages"]:
            message = (
                f"AWS discovery refused ({category}): {template.replace(_ROLE_FIELD, role_arn)}"
            )
            assert _allowed(message), message
            assert _allowed(f"{message} Fix: {refusal['remediation']}")


_REJECTED_ROLE_ARNS = [
    _expand(v["value"])
    for v in json.loads(
        (_REPO_ROOT / "tests" / "fixtures" / "aws_credential_vectors.json").read_text(
            encoding="utf-8"
        )
    )["role_arns"]
    if not v["ok"] and v["value"] is not None
]


# The other direction: a refusal naming an ARN the validators reject (a 65-char
# name, an over-long path, a wildcard, a space, an empty path segment) is not
# shown, so the slot is no wider than the role grammar.
@pytest.mark.parametrize("role_arn", _REJECTED_ROLE_ARNS, ids=lambda v: repr(v)[:60])
def test_a_rejected_role_arn_does_not_fill_a_refusal_template(role_arn: str) -> None:
    from cna.core.auth import CredentialSourceError, parse_aws_role_arn

    with pytest.raises(CredentialSourceError):
        parse_aws_role_arn(role_arn)
    for category, refusal in _AWS_REFUSALS.items():
        for template in refusal["messages"]:
            if _ROLE_FIELD not in template:
                continue
            message = (
                f"AWS discovery refused ({category}): {template.replace(_ROLE_FIELD, role_arn)}"
            )
            assert not _allowed(message), message
            assert not _allowed(f"{message} Fix: {refusal['remediation']}")
