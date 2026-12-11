"""Azure discovery permissions — the RBAC facts the Python side resolves at runtime.

Discovery only reads. Azure's ``Reader`` built-in role is exactly
``"actions": ["*/read"]`` with no NotActions, so it covers every ARM call the
discovery engine makes: VNets, subnets, NSG rules, route tables, firewalls,
virtual network gateways, load balancers, private DNS, peerings, and the
subscription-scope Cost Management query (``Microsoft.CostManagement/query/read``,
a *read* operation at an RBAC scope).

The only exceptions are the three virtual-network-gateway BGP lookups. Azure's
role-definition grammar makes ``read`` (GET) and ``action`` (POST) distinct verb
classes, so ``*/read`` cannot match an ``.../action`` operation. Each call is
wrapped in its own ``try`` block in :mod:`azure_discovery`, so discovery succeeds
without them and only those fields stay empty.

``Network Contributor`` is ``Microsoft.Network/*`` with no NotActions: full write
**and delete** on every network resource. It is never the documented minimum.

These values are mirrored in TypeScript at
``apps/cna-web/lib/azure-discovery-permissions.ts``; the two are held together by
``tests/unit/test_azure_permissions.py`` and
``apps/cna-web/lib/azure-discovery-permissions.test.ts``. Change all four together.
"""

from __future__ import annotations

from typing import NamedTuple

#: Built-in role that is the documented minimum for Azure discovery.
AZURE_DISCOVERY_REQUIRED_ROLE = "Reader"

#: Scope at which the required role is assigned (a management group propagates down).
AZURE_DISCOVERY_REQUIRED_ROLE_SCOPE = "subscription"

#: Built-in role that also carries the optional BGP actions. Never the minimum.
AZURE_DISCOVERY_BROAD_ALTERNATIVE_ROLE = "Network Contributor"

#: The cost of choosing the built-in alternative, stated wherever it is offered.
AZURE_DISCOVERY_BROAD_ALTERNATIVE_WARNING = (
    "grants write and delete on every network resource in the subscription"
)

#: Permission behind the month-to-date network cost query. A read action, so
#: ``Reader`` covers it — neither "Billing Reader" nor "Cost Management Reader"
#: is required at subscription scope.
AZURE_COST_QUERY_PERMISSION = "Microsoft.CostManagement/query/read"


class OptionalBgpAction(NamedTuple):
    """One optional BGP lookup: RBAC action, SDK call, and what is lost without it."""

    action: str
    sdk_method: str
    missing_without: str


#: The only operations Azure discovery performs that ``Reader`` does not cover.
#: All three are POST actions on ``Microsoft.Network/virtualNetworkGateways``.
#: Virtual WAN's ``vpnGateways`` has a parallel set — those are NOT used here.
AZURE_DISCOVERY_OPTIONAL_BGP_ACTIONS: tuple[OptionalBgpAction, ...] = (
    OptionalBgpAction(
        "Microsoft.Network/virtualNetworkGateways/getBgpPeerStatus/action",
        "begin_get_bgp_peer_status",
        "BGP peer status",
    ),
    OptionalBgpAction(
        "Microsoft.Network/virtualNetworkGateways/getLearnedRoutes/action",
        "begin_get_learned_routes",
        "learned routes",
    ),
    OptionalBgpAction(
        "Microsoft.Network/virtualNetworkGateways/getAdvertisedRoutes/action",
        "begin_get_advertised_routes",
        "advertised routes",
    ),
)

#: Name of the least-privilege custom role that carries only the optional actions.
AZURE_BGP_CUSTOM_ROLE_NAME = "CNA Gateway BGP Reader"


def describe_missing_without_bgp_actions() -> str:
    """Return e.g. ``"BGP peer status, learned routes and advertised routes"``."""
    parts = [a.missing_without for a in AZURE_DISCOVERY_OPTIONAL_BGP_ACTIONS]
    if len(parts) < 2:
        return "".join(parts)
    return f"{', '.join(parts[:-1])} and {parts[-1]}"


def discovery_blocked_recommendation() -> str:
    """Remediation text for a subscription discovery could not read.

    Resolved at runtime from the constants above so the API, the CLI progress
    messages and the web help cannot drift apart.
    """
    actions = ", ".join(a.action for a in AZURE_DISCOVERY_OPTIONAL_BGP_ACTIONS)
    return (
        f"Assign the {AZURE_DISCOVERY_REQUIRED_ROLE} role at the "
        f"{AZURE_DISCOVERY_REQUIRED_ROLE_SCOPE} scope. It is read-only and covers every "
        "call discovery makes, including NSG rules, route tables and month-to-date "
        f"network cost ({AZURE_COST_QUERY_PERMISSION}). The only operations it does not "
        f"cover are three optional virtual network gateway BGP lookups ({actions}); "
        f"without them discovery still completes and only {describe_missing_without_bgp_actions()} "
        f"are left empty. Grant those through a custom role such as "
        f"'{AZURE_BGP_CUSTOM_ROLE_NAME}' rather than "
        f"{AZURE_DISCOVERY_BROAD_ALTERNATIVE_ROLE}, which "
        f"{AZURE_DISCOVERY_BROAD_ALTERNATIVE_WARNING}."
    )
