"""Discovery must stay read-only, and the module permission lists must stay true.

CNA assesses a customer's own cloud account. Discovery therefore reads and never
writes: it must not create, tag, start, modify or delete anything in the account
it is pointed at. That promise used to be prose. `cna/modules/network/discovery/
aws_network_depth.py` carried a Reachability Analyzer collector that created a
billable `network-insights-path` plus an analysis, tagged both, and deleted them
again — and `module.yaml` duly listed the write actions as required. Nothing
failed, because nothing checked (CORE ARCH-02).

These guards check, and they *discover* the call sites rather than listing them,
because a listed inventory is what went stale in the first place:

  1. `test_no_mutating_cloud_api_call_in_the_module_layer` scans every `.py`
     under `cna/modules/` for any attribute whose name is an operation of an
     in-use AWS service that does *not* begin with a read verb. It needs no
     knowledge of which variable holds which client, so a write cannot hide
     behind a receiver the resolver fails to type. The read allow-list is
     deliberate: a denylist of mutating verbs cannot be complete, and the gaps
     are not obscure — `securityhub:BatchUpdateFindings`,
     `guardduty:ArchiveFindings` and `organizations:CloseAccount` each begin
     with a verb nobody thinks to add.
  2. `test_module_yaml_aws_permissions_match_the_calls_the_code_makes` resolves
     each receiver back to its `.client("<service>")` string and rebuilds the
     required-permission list from botocore's own service models, so the IAM
     action spelling (`wafv2:ListWebACLs`, not `ListWebAcls`) is authoritative
     rather than guessed. Drift in either direction fails.
  3. `test_every_boto3_looking_call_resolves_to_a_service` stops guard 2 from
     being satisfied by making the code less analyzable: an attribute that is a
     known operation name but whose receiver cannot be traced fails by file and
     line, instead of quietly vanishing from the derived list and inviting
     someone to delete the action from the manifest.
  4. `test_every_service_in_use_has_a_vetted_iam_prefix` forces a human to
     confirm a new service's IAM prefix, which is usually but not always the
     `boto3.client()` string (`elbv2` is `elasticloadbalancing`). A wrong guess
     would put a non-existent action into a customer's role.
  5. For Azure, any `begin_*` call that is not one of the three gateway BGP
     lookups fails — resolution-free as well, because `begin_` is Azure's
     long-running-operation prefix and its writes are long-running operations.
     The allow-list and the manifest's Azure list both come from
     `azure_permissions.py`, the module that already resolves Azure's RBAC
     facts at runtime, so none of the three can drift from the others.

What these guards do NOT prove, stated plainly so the green tick is not read as
more than it is:

  * Nothing here runs against a live AWS account or Azure tenant. They say what
    the code calls, not what a role actually grants or what the provider does.
  * They cover `cna/modules/` only. `cna/delivery_portal` writes to CNA's *own*
    S3 bucket by design, and `cna/ai_engine` calls Bedrock in CNA's own account;
    both are out of scope. A collector placed outside the module layer escapes.
  * They read names, so deliberate obfuscation defeats them: a method fetched
    through a variable (`getattr(ec2, op)`) or called through
    `client.meta.client._make_api_call("CreateVpc", ...)` is invisible. A literal
    `getattr(ec2, "create_vpc")` is caught.
  * boto3's resource API (`vpc.delete()`, `instance.terminate()`) is not modelled:
    its mutators are single words, which are dropped to avoid colliding with
    ordinary Python. The repository uses `.client()` throughout.
  * A service the repository never names cannot contribute its operations to the
    forbidden set, so a write to such a service is caught only if its method name
    collides with one of an in-use service.
"""

from __future__ import annotations

import ast
import functools
import pathlib

import botocore.session
import pytest
import yaml
from botocore import xform_name

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
_MODULE_LAYER = _REPO_ROOT / "cna" / "modules"
_CNA = _REPO_ROOT / "cna"

_BOTO_SESSION = botocore.session.get_session()
_AVAILABLE_SERVICES = frozenset(_BOTO_SESSION.get_available_services())

#: Attributes of a boto3 client that are not API operations.
_NON_OPERATION_ATTRS = frozenset(
    {"get_paginator", "get_waiter", "can_paginate", "exceptions", "meta", "client", "close"}
)

#: An operation is a read only if its name starts with one of these. Everything
#: else is treated as changing state. This is an allow-list on purpose: a
#: denylist of mutating verbs cannot be complete, and the gaps are not obscure —
#: `securityhub:BatchUpdateFindings`, `guardduty:ArchiveFindings` and
#: `organizations:CloseAccount` all start with a verb nobody thinks to add.
_READ_VERBS = (
    "describe",
    "get",
    "list",
    "search",
    "lookup",
    "head",
    "select",
    "query",
    "scan",
    "count",
    "estimate",
    "preview",
    "simulate",
    "validate",
    "check",
    "view",
    "retrieve",
)

#: The only operations allowed to carry a non-read verb, each with the reason.
#: Keep this short. "It is only a little bit of a write" is not a reason.
_READ_ONLY_OPERATIONS: dict[str, str] = {
    "logs:StartQuery": (
        "Starts a CloudWatch Logs Insights query. It reads log data and creates "
        "no resource; it is billable per GB scanned, which is why its call site "
        "is marked idempotent=False, but it changes nothing in the account."
    ),
    "sts:AssumeRole": (
        "Issues temporary credentials for the role the operator already granted. "
        "No resource in the assessed account is created or changed."
    ),
    "sts:AssumeRoleWithWebIdentity": (
        "The OIDC form of AssumeRole, for the same reason. Listed ahead of need "
        "so that moving the appliance to workload identity is not blocked here."
    ),
}

#: Services whose IAM prefix is not the string passed to `boto3.client()`.
#: AWS has a dozen of these and getting one wrong puts a non-existent action in
#: a customer's role, so a new service must be vetted rather than assumed.
_IAM_PREFIX_OVERRIDES: dict[str, str] = {
    "elbv2": "elasticloadbalancing",
    "elb": "elasticloadbalancing",
    "efs": "elasticfilesystem",
    "stepfunctions": "states",
    "resourcegroupstaggingapi": "tag",
    "dynamodbstreams": "dynamodb",
    "apigatewayv2": "apigateway",
}

#: Services whose IAM prefix has been confirmed to equal the client string.
#: `test_every_service_in_use_has_a_vetted_iam_prefix` fails when a new service
#: appears, so adding one is a deliberate act with a documentation check behind it.
_VETTED_SERVICES = frozenset(
    {
        "ce",
        "cloudwatch",
        "config",
        "directconnect",
        "ec2",
        "guardduty",
        "logs",
        "network-firewall",
        "organizations",
        "s3",
        "securityhub",
        "sts",
        "wafv2",
        "bedrock-runtime",
    }
)

#: Mutating prefixes for the Azure SDK, applied after stripping a `begin_`
#: long-running-operation prefix. Azure's read operations are get/list/check.
_AZURE_MUTATING_VERBS = (
    "create",
    "delete",
    "update",
    "put",
    "set",
    "start",
    "stop",
    "restart",
    "add",
    "remove",
    "move",
    "reset",
    "generate",
    "regenerate",
    "swap",
    "restore",
    "disconnect",
)


def _starts_with(name: str, verbs: tuple[str, ...]) -> bool:
    lowered = xform_name(name)
    return any(lowered == v or lowered.startswith(v + "_") for v in verbs)


def _is_mutating(operation_name: str) -> bool:
    """True unless the operation name begins with a read verb."""
    return not _starts_with(operation_name, _READ_VERBS)


# ---------------------------------------------------------------------------
# Source discovery
# ---------------------------------------------------------------------------


def _module_layer_sources() -> list[pathlib.Path]:
    """Every Python file of the module layer, found by walking, never listed."""
    return sorted(_MODULE_LAYER.rglob("*.py"))


def _parse(path: pathlib.Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _client_service_literals(source: str) -> set[str]:
    """Services named in a `.client("<service>")` call anywhere in `source`."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("client", "resource")
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            found.add(node.args[0].value)
    return found


def _service_of_parameter(name: str) -> str | None:
    """`ec2_client` -> `ec2`. Only the explicit `_client` suffix, so an Azure
    variable that happens to share an AWS service name is not mistyped."""
    if not name.endswith("_client"):
        return None
    candidate = name[: -len("_client")]
    return candidate if candidate in _AVAILABLE_SERVICES else None


@functools.cache
def _services_in_use() -> frozenset[str]:
    """Every AWS service this repository talks to, discovered from `cna/`."""
    services: set[str] = set()
    for path in sorted(_CNA.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        services |= {s for s in _client_service_literals(source) if s in _AVAILABLE_SERVICES}
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for arg in node.args.args + node.args.kwonlyargs:
                    service = _service_of_parameter(arg.arg)
                    if service:
                        services.add(service)
    return frozenset(services)


_OPERATION_LUTS: dict[str, dict[str, str]] = {}


def _operations(service: str) -> dict[str, str]:
    """snake_case method name -> the service's own operation name."""
    if service not in _OPERATION_LUTS:
        model = _BOTO_SESSION.get_service_model(service)
        _OPERATION_LUTS[service] = {xform_name(op): op for op in model.operation_names}
    return _OPERATION_LUTS[service]


def _iam_action(service: str, method: str) -> str | None:
    """`("wafv2", "list_web_acls")` -> `"wafv2:ListWebACLs"`, or None if the
    method is not an operation of that service.

    The IAM prefix is the service string passed to `boto3.client()`. That is not
    botocore's `endpointPrefix` (CloudWatch's is `monitoring`, its IAM prefix is
    `cloudwatch`), so the client string is what is used here.
    """
    operation = _operations(service).get(method)
    if operation is None:
        return None
    return f"{_IAM_PREFIX_OVERRIDES.get(service, service)}:{operation}"


# ---------------------------------------------------------------------------
# Guard 1 — resolution-free: no mutating boto3 operation name, anywhere
# ---------------------------------------------------------------------------


@functools.cache
def _forbidden_operation_methods() -> dict[str, frozenset[str]]:
    """snake_case method name -> the IAM action it would need.

    Built from botocore for every service the repository uses, so it covers
    operations nobody has written a call for yet. Single-word operation names
    are dropped: they would collide with ordinary Python (`set`, `update`).
    """
    forbidden: dict[str, set[str]] = {}
    for service in sorted(_services_in_use()):
        for method, operation in _operations(service).items():
            if "_" not in method or not _is_mutating(operation):
                continue
            action = f"{_IAM_PREFIX_OVERRIDES.get(service, service)}:{operation}"
            if action in _READ_ONLY_OPERATIONS:
                continue
            forbidden.setdefault(method, set()).add(action)
    return {method: frozenset(actions) for method, actions in forbidden.items() if actions}


def _attribute_names(tree: ast.Module) -> list[tuple[str, int]]:
    """Every attribute name used in the tree, plus every `get_paginator("op")`
    literal, with its line number."""
    names: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            names.append((node.attr, node.lineno))
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("get_paginator", "get_waiter")
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            names.append((node.args[0].value, node.lineno))
        # getattr(client, "create_vpc")() names the operation in a literal
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
        ):
            names.append((node.args[1].value, node.lineno))
    return names


def find_mutating_operation_uses(tree: ast.Module, label: str) -> list[str]:
    """Return a located message for every mutating boto3 operation name used."""
    forbidden = _forbidden_operation_methods()
    return [
        f"{label}:{line} calls `{name}` ({', '.join(sorted(forbidden[name]))})"
        for name, line in _attribute_names(tree)
        if name in forbidden
    ]


def test_no_mutating_cloud_api_call_in_the_module_layer():
    """Discovery reads. A write to the assessed account fails here.

    This is the guard that CORE ARCH-02 was missing: it would have named
    `create_network_insights_path` the day it was added.
    """
    offenders: list[str] = []
    for path in _module_layer_sources():
        offenders += find_mutating_operation_uses(
            _parse(path), path.relative_to(_REPO_ROOT).as_posix()
        )
    assert not offenders, (
        "discovery must not change the account it assesses; found:\n  "
        + "\n  ".join(offenders)
        + "\nIf an operation truly leaves the account unchanged, add it to "
        "_READ_ONLY_OPERATIONS with the reason."
    )


def test_the_mutating_call_guard_actually_fires():
    """Negative self-test: the guard is worthless if it cannot fail.

    This is the collector CORE ARCH-02 removed, reduced to its write path.
    """
    fixture = ast.parse(
        "def collect(ec2):\n"
        "    created = ec2.create_network_insights_path(Source='a', Destination='b')\n"
        "    ec2.delete_network_insights_path(NetworkInsightsPathId='x')\n"
    )
    offenders = find_mutating_operation_uses(fixture, "fixture.py")
    assert len(offenders) == 2, offenders
    assert any("ec2:CreateNetworkInsightsPath" in o for o in offenders)
    assert any("ec2:DeleteNetworkInsightsPath" in o for o in offenders)


def test_the_mutating_call_guard_sees_through_a_paginator_and_a_wrapper():
    """A write reached through `get_paginator` or `with_retry` still fails."""
    fixture = ast.parse(
        "def collect(ec2):\n"
        "    ec2.get_paginator('delete_network_insights_analysis')\n"
        "    with_retry(idempotent=False)(ec2.modify_vpc_attribute)(VpcId='v')\n"
    )
    offenders = find_mutating_operation_uses(fixture, "fixture.py")
    assert any("ec2:DeleteNetworkInsightsAnalysis" in o for o in offenders), offenders
    assert any("ec2:ModifyVpcAttribute" in o for o in offenders), offenders


def test_the_mutating_call_guard_does_not_fire_on_ordinary_python():
    """Negative self-test the other way: no false positive on plain code."""
    fixture = ast.parse(
        "def build(out, topo):\n"
        "    out.append(1)\n"
        "    topo.tags.update({'a': 'b'})\n"
        "    topo.vpcs.add(1)\n"
        "    logger.setLevel(10)\n"
    )
    assert find_mutating_operation_uses(fixture, "fixture.py") == []


def test_read_only_exceptions_are_justified_and_real():
    """Every allow-list entry must name a real operation and carry a reason."""
    reverse = {v: k for k, v in _IAM_PREFIX_OVERRIDES.items()}
    for action, reason in _READ_ONLY_OPERATIONS.items():
        prefix, _, operation = action.partition(":")
        service = reverse.get(prefix, prefix)
        assert service in _AVAILABLE_SERVICES, action
        assert operation in _operations(service).values(), f"{action} is not a real operation"
        assert _is_mutating(operation), f"{action} is already a read; drop the exception"
        assert len(reason) > 40, f"{action} needs a real reason, not {reason!r}"


def test_every_service_in_use_has_a_vetted_iam_prefix():
    """A new AWS service must have its IAM prefix confirmed, not assumed.

    The prefix is usually the string passed to `boto3.client()`, but not always
    (`elbv2` is `elasticloadbalancing`). An unvetted guess would put an action
    that does not exist into a customer's role and deny their discovery run.
    """
    unvetted = sorted(
        service
        for service in _services_in_use()
        if service not in _VETTED_SERVICES and service not in _IAM_PREFIX_OVERRIDES
    )
    assert not unvetted, (
        f"new AWS service(s) in use: {unvetted}. Confirm each one's IAM prefix "
        "against the AWS service authorization reference, then add it to "
        "_VETTED_SERVICES, or to _IAM_PREFIX_OVERRIDES if it differs."
    )


# ---------------------------------------------------------------------------
# Guard 2 — the AWS permission list is rebuilt from the resolved call sites
# ---------------------------------------------------------------------------


def _resolve_aws_call_sites(tree: ast.Module) -> list[tuple[str, str, int]]:
    """Return `(service, method, lineno)` for every resolvable boto3 call.

    Receivers are typed by following the data flow:
      * `x = <anything>.client("ec2")`              -> local variable
      * `<anything>.client("sts").get_caller_identity` -> inline
      * `self.x = <param>` in `__init__`            -> instance attribute
      * a `*_client` parameter name                 -> by convention
      * a parameter bound at a call site inside this file to a typed value
    """
    functions = [
        n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    owning_class: dict[ast.AST, ast.ClassDef] = {}
    for cls in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
        for inner in ast.walk(cls):
            if isinstance(inner, (ast.FunctionDef, ast.AsyncFunctionDef)):
                owning_class[inner] = cls

    def client_literal(node: ast.AST) -> str | None:
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("client", "resource")
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value in _AVAILABLE_SERVICES
        ):
            return node.args[0].value
        return None

    # locals, per function
    local_types: dict[ast.AST, dict[str, str]] = {}
    for fn in functions:
        types: dict[str, str] = {}
        for arg in fn.args.args + fn.args.kwonlyargs:
            service = _service_of_parameter(arg.arg)
            if service:
                types[arg.arg] = service
        for node in ast.walk(fn):
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                service = client_literal(node.value)
                if service and isinstance(node.targets[0], ast.Name):
                    types[node.targets[0].id] = service
        local_types[fn] = types

    # instance attributes, from __init__ parameter names
    class_types: dict[ast.ClassDef, dict[str, str]] = {}
    for cls in set(owning_class.values()):
        types = {}
        for fn in [f for f in cls.body if isinstance(f, ast.FunctionDef) and f.name == "__init__"]:
            params = {a.arg: a.arg for a in fn.args.args + fn.args.kwonlyargs}
            for node in ast.walk(fn):
                if (
                    isinstance(node, ast.Assign)
                    and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Attribute)
                    and isinstance(node.targets[0].value, ast.Name)
                    and node.targets[0].value.id == "self"
                    and isinstance(node.value, ast.Name)
                    and node.value.id in params
                ):
                    service = _service_of_parameter(node.value.id)
                    if service:
                        types[node.targets[0].attr] = service
        class_types[cls] = types

    # propagate across call sites until nothing new is learned
    by_name: dict[str, list[ast.AST]] = {}
    for fn in functions:
        by_name.setdefault(fn.name, []).append(fn)
    for cls in set(owning_class.values()):
        for fn in [f for f in cls.body if isinstance(f, ast.FunctionDef) and f.name == "__init__"]:
            by_name.setdefault(cls.name, []).append(fn)

    for _ in range(8):
        learned = False
        for caller in functions:
            caller_types = local_types[caller]
            caller_cls = owning_class.get(caller)
            for node in ast.walk(caller):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                name = (
                    func.attr
                    if isinstance(func, ast.Attribute)
                    else func.id
                    if isinstance(func, ast.Name)
                    else None
                )
                for callee in by_name.get(name or "", []):
                    params = [a.arg for a in callee.args.args]
                    offset = 1 if params and params[0] == "self" else 0
                    for index, arg in enumerate(node.args):
                        if not isinstance(arg, ast.Name):
                            continue
                        service = caller_types.get(arg.id) or (
                            class_types.get(caller_cls, {}).get(arg.id) if caller_cls else None
                        )
                        if not service or index + offset >= len(params):
                            continue
                        target = params[index + offset]
                        if local_types[callee].get(target) != service:
                            local_types[callee][target] = service
                            learned = True
                        # a constructor parameter also types the attribute it is stored on
                        callee_cls = owning_class.get(callee)
                        if callee_cls is not None and callee.name == "__init__":
                            for inner in ast.walk(callee):
                                if (
                                    isinstance(inner, ast.Assign)
                                    and len(inner.targets) == 1
                                    and isinstance(inner.targets[0], ast.Attribute)
                                    and isinstance(inner.targets[0].value, ast.Name)
                                    and inner.targets[0].value.id == "self"
                                    and isinstance(inner.value, ast.Name)
                                    and inner.value.id == target
                                ):
                                    attr = inner.targets[0].attr
                                    if class_types[callee_cls].get(attr) != service:
                                        class_types[callee_cls][attr] = service
                                        learned = True
        if not learned:
            break

    found: list[tuple[str, str, int]] = []
    for fn in functions:
        types = local_types[fn]
        cls_types = class_types.get(owning_class.get(fn), {})  # type: ignore[arg-type]
        for node in ast.walk(fn):
            if not isinstance(node, ast.Attribute):
                continue
            value = node.value
            service = None
            if isinstance(value, ast.Name):
                service = types.get(value.id)
            elif (
                isinstance(value, ast.Attribute)
                and isinstance(value.value, ast.Name)
                and value.value.id == "self"
            ):
                service = cls_types.get(value.attr)
            else:
                service = client_literal(value)
            if service is None:
                continue
            if node.attr in _NON_OPERATION_ATTRS:
                continue
            found.append((service, node.attr, node.lineno))
        # paginators name their operation as a string
        for node in ast.walk(fn):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("get_paginator", "get_waiter")
                and node.args
                and isinstance(node.args[0], ast.Constant)
            ):
                value = node.func.value
                service = None
                if isinstance(value, ast.Name):
                    service = types.get(value.id)
                elif (
                    isinstance(value, ast.Attribute)
                    and isinstance(value.value, ast.Name)
                    and value.value.id == "self"
                ):
                    service = cls_types.get(value.attr)
                if service:
                    found.append((service, node.args[0].value, node.lineno))
    return found


def derive_aws_actions(paths: list[pathlib.Path]) -> set[str]:
    """The IAM actions the given sources actually call, from botocore's models."""
    actions: set[str] = set()
    for path in paths:
        for service, method, _ in _resolve_aws_call_sites(_parse(path)):
            action = _iam_action(service, method)
            if action is not None:
                actions.add(action)
    return actions


def _module_manifest(name: str) -> dict:
    return yaml.safe_load((_MODULE_LAYER / name / "module.yaml").read_text(encoding="utf-8"))


def test_every_boto3_looking_call_resolves_to_a_service():
    """Guard the guard: an unresolvable receiver must fail, not disappear.

    Without this, making the code less analyzable — a client kept in a dict, or
    built by a factory — would quietly shrink the derived set, and the way to
    get the suite green again would be to delete the action from `module.yaml`.
    That is the stale-inventory bug wearing a new coat.
    """
    in_use = _services_in_use()
    known_methods = {
        method for service in in_use for method in _operations(service) if "_" in method
    }
    unresolved: list[str] = []
    for path in _module_layer_sources():
        tree = _parse(path)
        label = path.relative_to(_REPO_ROOT).as_posix()
        resolved = {(method, line) for _, method, line in _resolve_aws_call_sites(tree)}
        resolved_methods = {method for method, _ in resolved}
        for name, line in _attribute_names(tree):
            if name in known_methods and name not in resolved_methods:
                unresolved.append(f"{label}:{line} calls `{name}` on an unresolved receiver")
    assert not unresolved, (
        "these look like boto3 calls but their client could not be traced back to a "
        '`.client("<service>")` string, so they contribute nothing to the derived '
        "permission list:\n  " + "\n  ".join(unresolved)
    )


@pytest.mark.parametrize("module_name", ["network", "security"])
def test_module_yaml_aws_permissions_match_the_calls_the_code_makes(module_name):
    """Stale in either direction fails: an action nobody calls, or a call nobody declared."""
    sources = sorted((_MODULE_LAYER / module_name).rglob("*.py"))
    derived = derive_aws_actions(sources)
    declared = set(_module_manifest(module_name)["required_permissions"].get("aws") or [])
    problems = compare_permissions(declared, derived)
    assert not problems, (
        f"cna/modules/{module_name}/module.yaml is out of step with the code.\n  "
        + "\n  ".join(problems)
    )


def test_the_permission_derivation_resolves_clients_through_helpers_and_constructors():
    """Negative/positive self-test for the resolver, on a fixture, not the repo.

    Covers the three shapes the real code uses: a client passed down into a
    helper, one stored on `self` by a constructor, and an inline `.client(...)`.
    """
    fixture = ast.parse(
        "class Depth:\n"
        "    def __init__(self, ec2_client):\n"
        "        self.ec2 = ec2_client\n"
        "    def go(self):\n"
        "        return with_retry()(self.ec2.describe_flow_logs)()\n"
        "\n"
        "class Discovery:\n"
        "    def run(self, session):\n"
        "        dc = session.client('directconnect')\n"
        "        self._dx(dc)\n"
        "        return session.client('sts').get_caller_identity()\n"
        "    def _dx(self, dc):\n"
        "        return dc.describe_connections()\n"
    )
    resolved = {
        _iam_action(service, method) for service, method, _ in _resolve_aws_call_sites(fixture)
    }
    resolved.discard(None)
    assert resolved == {
        "ec2:DescribeFlowLogs",
        "directconnect:DescribeConnections",
        "sts:GetCallerIdentity",
    }, sorted(resolved)


def compare_permissions(declared: set[str], derived: set[str]) -> list[str]:
    """The comparison behind the manifest test, so a fixture can exercise it."""
    problems = []
    if declared - derived:
        problems.append(f"declared but never called: {sorted(declared - derived)}")
    if derived - declared:
        problems.append(f"called but not declared: {sorted(derived - declared)}")
    return problems


def test_the_permission_guard_notices_a_doctored_manifest():
    """Negative self-test: run the real comparison against a doctored manifest.

    Both directions of drift must be reported, because both are what went wrong:
    the old manifests named actions nobody called *and* omitted ones they did.
    """
    derived = derive_aws_actions(sorted((_MODULE_LAYER / "security").rglob("*.py")))
    assert derived, "the security module should call at least one AWS operation"
    assert compare_permissions(derived, derived) == []

    dropped = sorted(derived)[0]
    doctored = (derived - {dropped}) | {"ec2:DeleteVpc"}
    problems = compare_permissions(doctored, derived)
    assert len(problems) == 2, problems
    assert "ec2:DeleteVpc" in problems[0]
    assert dropped in problems[1]


# ---------------------------------------------------------------------------
# Guard 3 — Azure: one source of truth, and no mutating SDK call
# ---------------------------------------------------------------------------


def _azure_client_names(tree: ast.Module) -> set[str]:
    """Variables and `self` attributes holding an Azure SDK client."""
    azure_callables = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("azure")
        for alias in node.names
    }
    names: set[str] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Assign) and len(node.targets) == 1):
            continue
        value = node.value
        if not (isinstance(value, ast.Call) and isinstance(value.func, ast.Name)):
            continue
        if value.func.id not in azure_callables:
            continue
        target = node.targets[0]
        if isinstance(target, ast.Name):
            names.add(target.id)
        elif isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
            names.add(target.attr)
    return names


def _azure_long_running_allow_list() -> frozenset[str]:
    """The `begin_*` methods discovery is allowed to call, from the one module
    that states Azure's RBAC facts — so this guard and the manifest cannot drift
    apart or be widened in only one place."""
    from cna.modules.network.discovery import azure_permissions as perms

    return frozenset(a.sdk_method for a in perms.AZURE_DISCOVERY_OPTIONAL_BGP_ACTIONS)


def _imports_azure(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("azure"):
            return True
        if isinstance(node, ast.Import) and any(a.name.startswith("azure") for a in node.names):
            return True
    return False


def find_mutating_azure_calls(tree: ast.Module, label: str) -> list[str]:
    """Locate Azure SDK calls that would change the tenant being assessed.

    Two rules, because one of them has to work without knowing which variable
    holds a client:

    1. Resolution-free. Any `begin_*` call that is not one of the three gateway
       BGP lookups. `begin_` is Azure's long-running-operation prefix: ARM's
       writes are long-running operations (`begin_create_or_update`,
       `begin_delete`), and so are the Network Watcher probes that are Azure's
       nearest equivalent of the collector CORE ARCH-02 removed
       (`begin_verify_ip_flow`, `begin_check_connectivity`,
       `begin_get_troubleshooting` — which writes its result to a storage
       account, despite the `get`). Reads are not long-running, so the prefix is
       a reliable signal and it needs no receiver typing. Ordinary Python does
       not name methods `begin_*`.
    2. Typed receivers. A client assigned from an `azure.*` constructor is also
       checked for the synchronous write verbs, which rule 1 would miss.
    """
    if not _imports_azure(tree):
        return []
    allowed = _azure_long_running_allow_list()
    clients = _azure_client_names(tree)
    offenders: list[str] = []
    seen: set[tuple[int, str]] = set()

    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        method = node.func.attr
        receiver = node.func.value
        root = receiver
        while isinstance(root, ast.Attribute):
            root = root.value
        root_name = root.id if isinstance(root, ast.Name) else None

        if method.startswith("begin_") and method not in allowed:
            key = (node.lineno, method)
            if key not in seen:
                seen.add(key)
                offenders.append(
                    f"{label}:{node.lineno} calls `{method}` — an Azure long-running "
                    "operation that is not one of the allowed gateway BGP lookups"
                )
            continue

        # rule 2: a typed client, synchronous write verbs
        if (
            isinstance(receiver, ast.Attribute)
            and root_name in clients
            and _starts_with(method, _AZURE_MUTATING_VERBS)
        ):
            key = (node.lineno, method)
            if key not in seen:
                seen.add(key)
                offenders.append(f"{label}:{node.lineno} calls `{receiver.attr}.{method}`")
    return offenders


def test_no_mutating_azure_sdk_call_in_the_module_layer():
    offenders: list[str] = []
    for path in _module_layer_sources():
        offenders += find_mutating_azure_calls(
            _parse(path), path.relative_to(_REPO_ROOT).as_posix()
        )
    assert not offenders, "Azure discovery must not write:\n  " + "\n  ".join(offenders)


def test_the_azure_guard_actually_fires():
    """Negative self-test, including the probes a `begin_get_*` name would hide."""
    fixture = ast.parse(
        "from azure.mgmt.network import NetworkManagementClient\n"
        "def go(cred, sub):\n"
        "    net = NetworkManagementClient(cred, sub)\n"
        "    net.virtual_networks.list_all()\n"
        "    net.virtual_network_gateways.begin_get_learned_routes('rg', 'n')\n"
        "    net.virtual_networks.begin_create_or_update('rg', 'n', {})\n"
        "    net.virtual_networks.begin_delete('rg', 'n')\n"
        "    net.network_watchers.begin_check_connectivity('rg', 'w', {})\n"
        "    net.network_watchers.begin_get_troubleshooting('rg', 'w', {})\n"
    )
    offenders = find_mutating_azure_calls(fixture, "fixture.py")
    for expected in (
        "begin_create_or_update",
        "begin_delete",
        "begin_check_connectivity",
        "begin_get_troubleshooting",
    ):
        assert any(expected in o for o in offenders), (expected, offenders)
    assert len(offenders) == 4, offenders
    assert not any("list_all" in o or "learned_routes" in o for o in offenders)


def test_the_azure_guard_does_not_need_the_client_to_be_resolvable():
    """The gap this closes: a client arriving as a parameter typed nothing.

    `_azure_client_names` can only see a client assigned from a constructor in
    the same file. Rule 1 does not care.
    """
    fixture = ast.parse(
        "from azure.mgmt.network import NetworkManagementClient\n"
        "def collect(client):\n"
        "    client.packet_captures.begin_create('rg', 'w', 'n', {})\n"
    )
    offenders = find_mutating_azure_calls(fixture, "fixture.py")
    assert len(offenders) == 1 and "begin_create" in offenders[0], offenders


def test_the_azure_guard_is_silent_on_files_that_do_not_touch_azure():
    assert find_mutating_azure_calls(ast.parse("x = [].append(1)\n"), "fixture.py") == []


def test_the_azure_long_running_allow_list_matches_the_calls_in_the_code():
    """The three allowed `begin_*` methods must be exactly the three called.

    If a gateway BGP lookup is dropped from the code, the allow-list entry goes
    with it rather than sitting there permitting a method nobody calls.
    """
    called = {
        node.func.attr
        for path in _module_layer_sources()
        for node in ast.walk(_parse(path))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr.startswith("begin_")
    }
    assert called == _azure_long_running_allow_list(), sorted(called)


def test_module_yaml_azure_permissions_come_from_azure_permissions_module():
    """`azure_permissions.py` is the one place Azure RBAC facts are stated.

    Enumerating them a second time in `module.yaml` is what let the two drift.
    The manifest now carries exactly what that module resolves, and this test is
    what keeps it that way.
    """
    from cna.modules.network.discovery import azure_permissions as perms

    expected = ["*/read"] + [a.action for a in perms.AZURE_DISCOVERY_OPTIONAL_BGP_ACTIONS]
    declared = _module_manifest("network")["required_permissions"].get("azure") or []
    assert declared == expected, (
        "cna/modules/network/module.yaml no longer matches azure_permissions.py.\n"
        f"  declared: {declared}\n  expected: {expected}"
    )


def test_the_security_module_declares_no_azure_permissions():
    """It has no Azure collector. Its Azure list used to name eight actions that
    are read by the *network* module's Azure discovery, if at all."""
    declared = _module_manifest("security")["required_permissions"].get("azure")
    assert not declared, declared
    importers = [
        path.relative_to(_REPO_ROOT).as_posix()
        for path in sorted((_MODULE_LAYER / "security").rglob("*.py"))
        for node in ast.walk(_parse(path))
        if (isinstance(node, ast.ImportFrom) and (node.module or "").startswith("azure"))
        or (isinstance(node, ast.Import) and any(a.name.startswith("azure") for a in node.names))
    ]
    assert not importers, (
        f"the security module now imports the Azure SDK ({importers}); its manifest "
        "must declare the Azure permissions those calls need."
    )
