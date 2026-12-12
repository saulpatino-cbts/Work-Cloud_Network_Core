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

Why this is a test and not a type-checker rule: `ty check cna/` catches the
*static* half, but only for code it can resolve. It missed nothing here by
luck — azure-ai-projects 1.0.0's generated `__init__.py` rebinds
`AIProjectClient` to the unpatched generated class after the `TYPE_CHECKING`
import of the patched one, so the checker cannot see `.agents` at all and that
call site carries a narrow, documented suppression. A suppression is only safe
if something else asserts the fact it hides, which is what
``test_declared_sdk_surface_exists`` does: it builds the real client objects
from the real installed distributions and reads the real attributes.

Everything here is offline. Azure SDK clients do no I/O in ``__init__``, and the
credential below raises if anything asks it for a token, so a probe that tried
to reach the network would fail loudly rather than pass slowly.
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
    """cna/ai_engine/foundry_agent_client.py drives the 1.x agents surface."""
    from azure.ai.projects import AIProjectClient

    project = AIProjectClient(endpoint=_FAKE_ENDPOINT, credential=_NoNetworkCredential())
    agents = project.agents
    for operation_group in ("threads", "messages", "runs"):
        assert hasattr(agents, operation_group), (
            f"AIProjectClient.agents has no `.{operation_group}`. "
            "foundry_agent_client.py calls it; azure-ai-projects 2.x removed it "
            "in favour of the OpenAI Responses protocol. Either the bound moved "
            "off 1.x or the client was not migrated with it."
        )
    assert callable(agents.runs.create_and_process)


def _probe_management_groups() -> None:
    """azure_discovery._collect_management_groups constructs this client."""
    from azure.mgmt.managementgroups import ManagementGroupsMgmtClient

    client = ManagementGroupsMgmtClient(_NoNetworkCredential())
    assert hasattr(client, "management_groups")


def _probe_monitor_operation_groups() -> None:
    """azure_discovery reads three operation groups off MonitorManagementClient.

    `diagnostic_settings` is the one that matters: azure-mgmt-monitor 7.0.0
    "only targets the latest Api-Version available on Azure and removes APIs of
    other Api-Version" (CHANGELOG 7.0.0), which took it out of the package.

    Read off an *instance*, like every other probe here, and not off the class.
    6.0.2 is the multi-api client and exposes its operation groups as class
    properties, so a class-level ``hasattr`` would pass on that implementation
    detail rather than on the surface: against 7.0.0 and the single-api 8.x
    line the groups are instance attributes, so the class check reports all
    three missing when only ``diagnostic_settings`` actually is — and it would
    fail spuriously on the 8.x upgrade this bound is waiting for.
    """
    from azure.mgmt.monitor import MonitorManagementClient

    client = MonitorManagementClient(_NoNetworkCredential(), "00000000-0000-0000-0000-000000000000")
    for operation_group in ("diagnostic_settings", "metric_alerts", "activity_log_alerts"):
        assert hasattr(client, operation_group), (
            f"MonitorManagementClient has no `.{operation_group}`; azure_discovery.py calls it."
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
        distribution="azure-ai-agents",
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
