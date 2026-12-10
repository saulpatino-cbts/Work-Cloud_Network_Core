"""Pin the Azure discovery RBAC facts, and hold Python and TypeScript together.

The literals in ``VECTORS`` are duplicated verbatim in
``apps/cna-web/lib/azure-discovery-permissions.test.ts``. Neither side can drift
without one of the two suites failing. Change both together.

Why these values (Microsoft Learn, checked 2026-12-10):
  * ``Reader`` is exactly ``"actions": ["*/read"]`` with no NotActions.
  * Azure's role-definition grammar makes ``read`` (GET) and ``action`` (POST)
    distinct verb classes, so ``*/read`` cannot match an ``.../action`` operation.
  * ``Network Contributor`` is ``Microsoft.Network/*`` with no NotActions — full
    write and delete on every network resource.
"""

from __future__ import annotations

import inspect
from pathlib import Path

from cna.modules.network.discovery import azure_discovery
from cna.modules.network.discovery.azure_permissions import (
    AZURE_BGP_CUSTOM_ROLE_NAME,
    AZURE_COST_QUERY_PERMISSION,
    AZURE_DISCOVERY_BROAD_ALTERNATIVE_ROLE,
    AZURE_DISCOVERY_BROAD_ALTERNATIVE_WARNING,
    AZURE_DISCOVERY_OPTIONAL_BGP_ACTIONS,
    AZURE_DISCOVERY_REQUIRED_ROLE,
    AZURE_DISCOVERY_REQUIRED_ROLE_SCOPE,
    describe_missing_without_bgp_actions,
    discovery_blocked_recommendation,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
TS_MODULE = REPO_ROOT / "apps" / "cna-web" / "lib" / "azure-discovery-permissions.ts"

# ── Shared vector table (mirrored in azure-discovery-permissions.test.ts) ──────
VECTORS = {
    "required_role": "Reader",
    "required_role_scope": "subscription",
    "broad_alternative_role": "Network Contributor",
    "cost_query_permission": "Microsoft.CostManagement/query/read",
    "custom_role_name": "CNA Gateway BGP Reader",
    "optional_actions": [
        (
            "Microsoft.Network/virtualNetworkGateways/getBgpPeerStatus/action",
            "begin_get_bgp_peer_status",
            "BGP peer status",
        ),
        (
            "Microsoft.Network/virtualNetworkGateways/getLearnedRoutes/action",
            "begin_get_learned_routes",
            "learned routes",
        ),
        (
            "Microsoft.Network/virtualNetworkGateways/getAdvertisedRoutes/action",
            "begin_get_advertised_routes",
            "advertised routes",
        ),
    ],
}

#: Azure built-in roles that grant write or delete — never a documented minimum.
WRITE_ROLES = {"Network Contributor", "Contributor", "Owner"}


def test_required_role_is_read_only_reader():
    assert AZURE_DISCOVERY_REQUIRED_ROLE == VECTORS["required_role"]
    assert AZURE_DISCOVERY_REQUIRED_ROLE_SCOPE == VECTORS["required_role_scope"]
    assert AZURE_DISCOVERY_REQUIRED_ROLE not in WRITE_ROLES


def test_broad_alternative_is_distinct_and_is_a_write_role():
    assert AZURE_DISCOVERY_BROAD_ALTERNATIVE_ROLE == VECTORS["broad_alternative_role"]
    assert AZURE_DISCOVERY_BROAD_ALTERNATIVE_ROLE != AZURE_DISCOVERY_REQUIRED_ROLE
    assert AZURE_DISCOVERY_BROAD_ALTERNATIVE_ROLE in WRITE_ROLES


def test_optional_actions_match_the_shared_vector_table():
    assert [tuple(a) for a in AZURE_DISCOVERY_OPTIONAL_BGP_ACTIONS] == VECTORS["optional_actions"]


def test_optional_actions_are_post_actions_on_virtual_network_gateways():
    for entry in AZURE_DISCOVERY_OPTIONAL_BGP_ACTIONS:
        assert entry.action.startswith("Microsoft.Network/virtualNetworkGateways/")
        # Virtual WAN's vpnGateways has a parallel set that this code never calls.
        assert "vpnGateways" not in entry.action
        assert entry.action.endswith("/action")
        assert not entry.action.endswith("/read")


def test_each_optional_action_names_an_sdk_call_the_engine_actually_makes():
    """The action strings are only honest if they map to the real SDK calls."""
    source = inspect.getsource(azure_discovery)
    for entry in AZURE_DISCOVERY_OPTIONAL_BGP_ACTIONS:
        assert f"virtual_network_gateways.{entry.sdk_method}(" in source, (
            f"{entry.sdk_method} is no longer called on virtual_network_gateways; "
            f"re-check whether {entry.action} is still the right action."
        )


def test_gateway_enumeration_is_a_plain_read_not_a_write_role_operation():
    """The defect this module fixes: listing gateways needs no write role."""
    source = inspect.getsource(azure_discovery)
    assert "net.virtual_network_gateways.list(rg_name)" in source


def test_cost_query_permission_is_a_read_action_reader_covers():
    assert AZURE_COST_QUERY_PERMISSION == VECTORS["cost_query_permission"]
    assert AZURE_COST_QUERY_PERMISSION.endswith("/read")


def test_custom_role_name_matches_the_shared_vector_table():
    assert AZURE_BGP_CUSTOM_ROLE_NAME == VECTORS["custom_role_name"]


def test_describe_missing_without_bgp_actions():
    assert (
        describe_missing_without_bgp_actions()
        == "BGP peer status, learned routes and advertised routes"
    )


def _sentences(text: str) -> list[str]:
    """Split on sentence boundaries, keeping it crude but deterministic."""
    return [s for s in text.replace("\n", " ").split(". ") if s.strip()]


def test_blocked_recommendation_leads_with_reader_and_names_every_optional_action():
    text = discovery_blocked_recommendation()
    assert f"Assign the {AZURE_DISCOVERY_REQUIRED_ROLE} role" in text
    assert "read-only" in text
    for entry in AZURE_DISCOVERY_OPTIONAL_BGP_ACTIONS:
        assert entry.action in text


def test_every_mention_of_the_write_role_carries_its_cost():
    """The broad role may appear, but never without the warning in the same sentence.

    Asserted as a property rather than as an exact phrase, so a reworded
    recommendation that quietly drops the warning fails instead of passing.
    """
    text = discovery_blocked_recommendation()
    mentions = [s for s in _sentences(text) if AZURE_DISCOVERY_BROAD_ALTERNATIVE_ROLE in s]
    assert mentions, "the alternative is offered somewhere, so its cost must be stated"
    for sentence in mentions:
        assert AZURE_DISCOVERY_BROAD_ALTERNATIVE_WARNING in sentence


def test_no_sentence_claims_a_read_resource_needs_the_write_role():
    """The defect: NSG and route-table detail were said to need Network Contributor.

    Both are read through `.../read`, inside Reader's `*/read`. Any sentence that
    names one of them must not also name the write role.
    """
    read_only_resources = ("nsg", "route table", "gateway", "cost")
    for sentence in _sentences(discovery_blocked_recommendation()):
        lowered = sentence.lower()
        if any(resource in lowered for resource in read_only_resources):
            if AZURE_DISCOVERY_BROAD_ALTERNATIVE_ROLE in sentence:
                # Allowed only when the sentence is the warning about that role.
                assert AZURE_DISCOVERY_BROAD_ALTERNATIVE_WARNING in sentence, sentence


def test_typescript_module_carries_the_same_values():
    """A real cross-language pin: Python fails if the TypeScript source drifts.

    `azure-discovery-permissions.test.ts` performs the mirror check, so a rename
    on either side breaks a suite instead of silently splitting the product's
    guidance in two.
    """
    assert TS_MODULE.is_file(), f"TypeScript source of truth missing: {TS_MODULE}"
    ts = TS_MODULE.read_text(encoding="utf-8")
    expected = [
        f'"{AZURE_DISCOVERY_REQUIRED_ROLE}"',
        f'"{AZURE_DISCOVERY_REQUIRED_ROLE_SCOPE}"',
        f'"{AZURE_DISCOVERY_BROAD_ALTERNATIVE_ROLE}"',
        f'"{AZURE_COST_QUERY_PERMISSION}"',
        f'"{AZURE_BGP_CUSTOM_ROLE_NAME}"',
        *[f'"{entry.action}"' for entry in AZURE_DISCOVERY_OPTIONAL_BGP_ACTIONS],
        *[f'"{entry.sdk_method}"' for entry in AZURE_DISCOVERY_OPTIONAL_BGP_ACTIONS],
        *[f'"{entry.missing_without}"' for entry in AZURE_DISCOVERY_OPTIONAL_BGP_ACTIONS],
    ]
    missing = [value for value in expected if value not in ts]
    assert not missing, f"TypeScript module has drifted from Python: {missing}"
    # The warning string is wrapped across lines in TS, so compare without newlines.
    assert AZURE_DISCOVERY_BROAD_ALTERNATIVE_WARNING in " ".join(ts.split())
