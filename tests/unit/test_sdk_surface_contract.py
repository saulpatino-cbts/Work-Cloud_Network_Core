"""Guard against drift between a declared dependency bound and the SDK surface
the code actually calls (board CORE #214).

The failure this exists to prevent: `pyproject.toml` declared
`azure-ai-projects>=2.11.0,<3` while `cna/ai_engine/foundry_agent_client.py`
drove `agents.threads` / `.messages` / `.runs`, which only the 1.x surface has —
and the comment directly above the bound still said "Pinned to 1.x
deliberately". Nothing in the repository compared the two, so the contradiction
survived a major bump. Three more of the same kind were live at the same time
(`azure-mgmt-monitor`, `azure-mgmt-managementgroups`,
`azure-mgmt-costmanagement`).

Board CORE #228 then resolved that contradiction the other way: the client was
migrated onto the 2.x Responses protocol and the bound moved to `>=2.3.0,<3`.
The probe below moved with it, and it asserts both halves — that the 2.x
surface the code now calls is present, and that the retired 1.x surface is
*not*. The negative half is what keeps this test able to fail if the surface
moves again: a probe that only checked `get_openai_client` would keep passing
on a hypothetical package that still carried threads, and so would not notice a
downgrade back to 1.x, where `get_openai_client` also exists.

Why this is a test and not a type-checker rule: `ty check` catches the *static*
half, but only for code it can resolve, and only for the installed
distribution's shape — it says nothing about which version `pyproject.toml`
permits. `test_installed_version_satisfies_every_declared_bound` is the half no
checker covers.

Everything here is offline. Azure SDK clients do no I/O in ``__init__``, the
OpenAI client `get_openai_client()` builds does no I/O either (the credential
is wrapped in a bearer-token provider that is called per request, not at
construction), and the credential below raises if anything asks it for a token,
so a probe that tried to reach the network would fail loudly rather than pass
slowly.
"""

from __future__ import annotations

import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.version import Version

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"


# A credential that cannot be used. Every probe below constructs a client purely
# to read its operation-group attributes; none of them is allowed to authenticate.
class _NoNetworkCredential:
    def get_token(self, *scopes: str, **kwargs: object) -> object:
        raise AssertionError("an SDK surface probe must never request a token")


_FAKE_ENDPOINT = "https://surface-probe.invalid"


def _probe_foundry_agents() -> None:
    """cna/ai_engine/foundry_agent_client.py drives the 2.x Responses surface.

    The client makes exactly two SDK calls: `AIProjectClient.get_openai_client()`
    and `responses.create(...)` on what it returns. Both are asserted here
    against the real installed distribution.
    """
    from azure.ai.projects import AIProjectClient

    project = AIProjectClient(endpoint=_FAKE_ENDPOINT, credential=_NoNetworkCredential())

    assert callable(getattr(project, "get_openai_client", None)), (
        "AIProjectClient has no callable `.get_openai_client`. "
        "foundry_agent_client.py reaches the agent through it; it is the "
        "2.x entry point to the OpenAI Responses protocol."
    )
    openai_client = project.get_openai_client()
    assert callable(getattr(openai_client.responses, "create", None)), (
        "the OpenAI client from `get_openai_client()` has no callable "
        "`.responses.create`; foundry_agent_client.py invokes the agent with it."
    )

    # The retired half. `agents` still exists in 2.x, but as AgentsOperations —
    # agent *management*, not invocation. If any of these three reappears on it,
    # the installed package is 1.x (or the service brought classic back) and the
    # bound has drifted away from the code again, which is the exact failure
    # CORE #214 recorded.
    for retired in ("threads", "messages", "runs"):
        assert not hasattr(project.agents, retired), (
            f"AIProjectClient.agents has `.{retired}` again. That is the "
            "'Agents (classic)' surface azure-ai-projects 2.x removed and board "
            "CORE #228 migrated off. Either the installed distribution is 1.x "
            "or the declared bound moved backwards."
        )
    # The management surface the 2.x client really is, asserted positively so
    # the negative check above cannot pass merely because `agents` vanished.
    assert callable(getattr(project.agents, "create_version", None)), (
        "AIProjectClient.agents has no `.create_version`; that is the 2.x "
        "AgentsOperations surface, so this is neither 1.x nor 2.x as shipped."
    )


def _probe_management_groups() -> None:
    """azure_discovery._collect_management_groups constructs this client."""
    from azure.mgmt.managementgroups import ManagementGroupsMgmtClient

    client = ManagementGroupsMgmtClient(_NoNetworkCredential())
    assert hasattr(client, "management_groups")


def _probe_monitor_operation_groups() -> None:
    """azure_discovery reads two operation groups off MonitorManagementClient.

    It used to read three. `diagnostic_settings` was the one that pinned the
    whole distribution to 6.x: azure-mgmt-monitor 7.0.0 "only targets the
    latest Api-Version available on Azure and removes APIs of other
    Api-Version" (CHANGELOG 7.0.0), which took it out of the package. Board
    CORE #229 moved that read to generic ARM — see
    ``_probe_generic_arm_diagnostic_settings`` — so this probe now covers only
    the two alert groups, which are present in the current major.

    `diagnostic_settings` is deliberately *not* asserted absent. The bound has
    no upper edge to defend on its account any more, and 8.0.0b4 restored the
    group, so asserting its absence would fail on a package that is fine.

    Read off an *instance*, like every other probe here, and not off the class.
    6.0.2 was the multi-api client and exposed its operation groups as class
    properties, so a class-level ``hasattr`` would pass on that implementation
    detail rather than on the surface; from 7.0.0 the groups are instance
    attributes.
    """
    from azure.mgmt.monitor import MonitorManagementClient

    client = MonitorManagementClient(_NoNetworkCredential(), "00000000-0000-0000-0000-000000000000")
    for operation_group in ("metric_alerts", "activity_log_alerts"):
        assert hasattr(client, operation_group), (
            f"MonitorManagementClient has no `.{operation_group}`; azure_discovery.py calls it."
        )


def _probe_generic_arm_diagnostic_settings() -> None:
    """azure_discovery._check_la_diagnostic reads diagnosticSettings through ARM.

    `Microsoft.Insights/diagnosticSettings` has no stable ARM api-version, only
    `2021-05-01-preview`, so a generated package whose policy is "latest
    Api-Version only" keeps dropping it. The read therefore goes through
    `ResourceManagementClient.send_request`, the generic protocol method, which
    carries the configured credential, endpoint and retry policies (board CORE
    #229).

    What this asserts is the one thing only the INSTALLED distribution can
    answer: that `ResourceManagementClient` still offers a callable
    `send_request`, the surface that replaced the pinned one. No network call:
    the credential above raises if anything asks for a token.

    It deliberately does NOT rebuild the request and assert the api-version is
    in it. An earlier version did, and it was a tautology — it interpolated two
    module constants into a URL and then asserted one of them was in the
    result, against a path shape the implementation does not even build. It
    passed with `_check_la_diagnostic` deleted. The request is covered where it
    can fail for a real reason instead: `test_azure_diagnostic_settings_arm.py`
    drives the real method through a real SDK pipeline and asserts on the URL
    the SDK produced.
    """
    from azure.mgmt.resource.resources import ResourceManagementClient

    client = ResourceManagementClient(
        _NoNetworkCredential(), "00000000-0000-0000-0000-000000000000"
    )
    assert callable(getattr(client, "send_request", None)), (
        "ResourceManagementClient has no callable `.send_request`; "
        "azure_discovery._check_la_diagnostic reads diagnosticSettings through it."
    )


def _probe_cost_management_filter() -> None:
    """azure_discovery builds a cost query filter with the 5.x keyword name."""
    from azure.mgmt.costmanagement.models import QueryComparisonExpression

    expression = QueryComparisonExpression(
        name="MeterCategory", operator="In", values_property=["Virtual Network"]
    )
    # The constructor call above is the positive half of the check; this asserts
    # the 5.x hybrid model still serializes to the `values` wire key.
    assert expression["values"] == ["Virtual Network"]
    with pytest.raises(TypeError):
        # The pre-5.0.0 spelling. If this ever stops raising, the bound has gone
        # back to 4.x and the call site must go back with it.
        QueryComparisonExpression(name="MeterCategory", operator="In", values=["Virtual Network"])


@dataclass(frozen=True)
class SdkSurface:
    """One distribution, the bound that must provide its surface, and the probe."""

    distribution: str
    call_sites: tuple[str, ...]
    probe: Callable[[], None]


# Declared once, here, rather than at the call sites: adding an SDK that the
# platform depends on for a specific operation group means adding a row.
SDK_SURFACES: tuple[SdkSurface, ...] = (
    SdkSurface(
        distribution="azure-ai-projects",
        call_sites=("cna/ai_engine/foundry_agent_client.py",),
        probe=_probe_foundry_agents,
    ),
    SdkSurface(
        distribution="azure-mgmt-managementgroups",
        call_sites=("cna/modules/network/discovery/azure_discovery.py",),
        probe=_probe_management_groups,
    ),
    SdkSurface(
        distribution="azure-mgmt-monitor",
        call_sites=("cna/modules/network/discovery/azure_discovery.py",),
        probe=_probe_monitor_operation_groups,
    ),
    SdkSurface(
        distribution="azure-mgmt-resource",
        call_sites=("cna/modules/network/discovery/azure_discovery.py",),
        probe=_probe_generic_arm_diagnostic_settings,
    ),
    SdkSurface(
        distribution="azure-mgmt-costmanagement",
        call_sites=("cna/modules/network/discovery/azure_discovery.py",),
        probe=_probe_cost_management_filter,
    ),
)


def _declared_specifiers(distribution: str) -> list[tuple[str, Requirement]]:
    """Every place pyproject.toml declares a bound for one distribution.

    A package can appear in `dependencies` and in more than one extra — which is
    exactly how `azure-mgmt-monitor` came to be bound differently in `api` and
    `enrichment`. All of them are returned so the mismatch cannot hide.
    """
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    project = data["project"]
    sources: list[tuple[str, list[str]]] = [("dependencies", project.get("dependencies", []))]
    for extra, requirements in project.get("optional-dependencies", {}).items():
        sources.append((f"optional-dependencies.{extra}", requirements))

    found: list[tuple[str, Requirement]] = []
    for where, requirements in sources:
        for raw in requirements:
            requirement = Requirement(raw)
            if requirement.name == distribution:
                found.append((where, requirement))
    return found


@pytest.mark.parametrize("surface", SDK_SURFACES, ids=lambda s: s.distribution)
def test_declared_sdk_surface_exists(surface: SdkSurface) -> None:
    """The installed distribution really exposes what the call sites use."""
    surface.probe()


@pytest.mark.parametrize("surface", SDK_SURFACES, ids=lambda s: s.distribution)
def test_installed_version_satisfies_every_declared_bound(surface: SdkSurface) -> None:
    """The version the probe just vouched for is the version the bounds allow.

    Without this, a probe could pass against a locally installed version that
    `pyproject.toml` does not permit, and the image would still ship the broken
    one.
    """
    declarations = _declared_specifiers(surface.distribution)
    assert declarations, (
        f"{surface.distribution} is probed here but declared nowhere in "
        f"pyproject.toml, although {', '.join(surface.call_sites)} imports it."
    )
    installed = Version(version(surface.distribution))
    for where, requirement in declarations:
        assert requirement.specifier.contains(installed, prereleases=True), (
            f"{surface.distribution} {installed} is installed and its surface "
            f"passes, but pyproject.toml [{where}] declares "
            f"`{requirement}`, which excludes it."
        )


def test_every_declared_bound_for_a_probed_package_is_identical() -> None:
    """One package declared in two places must carry the same bound in both.

    `azure-mgmt-monitor` sat at `>=7.0.0,<8` in both `api` and `enrichment`
    while the code needed 6.x; the point here is that a future fix to one of
    them cannot silently leave the other behind.
    """
    for surface in SDK_SURFACES:
        specifiers = {str(req.specifier) for _, req in _declared_specifiers(surface.distribution)}
        assert len(specifiers) <= 1, (
            f"{surface.distribution} is declared with conflicting bounds "
            f"{sorted(specifiers)}; the image that installs the looser one will "
            "not match the surface this suite verified."
        )
