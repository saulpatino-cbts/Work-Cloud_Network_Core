"""Characterization tests for Azure discovery error handling (CORE T-404).

Every test here pins what one guarded call does when the Azure SDK raises a
*realistic* ``azure.core.exceptions`` type rather than the stand-in
``RuntimeError`` the older tests used:

  - a permission denial      → ``HttpResponseError`` with status 403
  - a missing resource       → ``ResourceNotFoundError`` (404)
  - a credential rejection   → ``ClientAuthenticationError`` (401)
  - a transport failure      → ``ServiceRequestError`` / ``ServiceResponseError``
  - a throttle               → ``HttpResponseError`` with status 429

These were written against the module *before* its handlers were narrowed, so
they are the baseline the narrowing is measured against. The three cases where
narrowing deliberately changed behaviour are marked ``BEHAVIOUR CHANGE`` and say
what the module used to do.

All Azure SDK calls are mocked. No Azure credentials are required or used.
"""

from __future__ import annotations

import socket
from unittest.mock import MagicMock, patch

import pytest
from azure.core.exceptions import (
    ClientAuthenticationError,
    HttpResponseError,
    ResourceNotFoundError,
    ServiceRequestError,
    ServiceResponseError,
)

from cna.core.exceptions import CNAAuthError
from cna.core.topology_schema import NetworkMetrics, ObservabilityData
from cna.modules.network.discovery.azure_discovery import (
    AzureDiscovery,
    AzureDiscoveryOptions,
    DiagnosticCheck,
    _MetricsContext,
    _safe_list,
)

MODULE = "cna.modules.network.discovery.azure_discovery"


def _http(status: int, message: str) -> HttpResponseError:
    """An ARM error response with a status code, as the pipeline raises it."""
    err = HttpResponseError(message=message)
    err.status_code = status
    return err


def _not_found(message: str = "ResourceNotFound") -> ResourceNotFoundError:
    err = ResourceNotFoundError(message=message)
    err.status_code = 404
    return err


def _auth_rejected(
    message: str = "AADSTS700016: application not found",
) -> ClientAuthenticationError:
    err = ClientAuthenticationError(message=message)
    err.status_code = 401
    return err


class _Arm:
    """Stand-in for an ARM SDK model object; unset attributes read as None."""

    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)

    def __getattr__(self, name):  # only reached when the attribute was not set
        return None


@pytest.fixture
def store():
    s = MagicMock()
    s.engagement_id = "test-20261212-0001"
    s.list_completed_checkpoints.return_value = []
    return s


@pytest.fixture
def discovery(store):
    return AzureDiscovery(
        store=store,
        options=AzureDiscoveryOptions(
            tenant_id="00000000-0000-0000-0000-000000000001",
            subscription_ids=["sub-0001"],
        ),
    )


# --------------------------------------------------------------- per-collector


_PHASE1_METHODS = [
    "_collect_public_ips",
    "_collect_nsgs",
    "_collect_route_tables",
    "_collect_nat_gateways",
    "_collect_vnets",
    "_collect_vwans",
    "_collect_route_servers",
    "_collect_firewalls",
    "_collect_appgws",
    "_collect_load_balancers",
    "_collect_vnet_gateways",
    "_collect_private_endpoints",
    "_collect_bastion_hosts",
    "_collect_private_dns",
    "_collect_er_circuits",
]


def _stub_subscription(discovery, raises=None, returns=None):
    """Patch the ARM clients and every phase-1 collector; return the ExitStack."""
    import contextlib

    raises = raises or {}
    returns = returns or {}
    discovery._credential = MagicMock()
    stack = contextlib.ExitStack()
    stack.enter_context(patch("azure.mgmt.network.NetworkManagementClient"))
    rmc = stack.enter_context(patch("azure.mgmt.resource.resources.ResourceManagementClient"))
    rg = MagicMock()
    rg.name = "rg-net"
    rmc.return_value.resource_groups.list.return_value = [rg]
    for method in _PHASE1_METHODS:
        if method in raises:
            stack.enter_context(patch.object(discovery, method, side_effect=raises[method]))
        else:
            stack.enter_context(
                patch.object(discovery, method, return_value=returns.get(method, []))
            )
    stack.enter_context(patch.object(discovery, "_run_phase2_collectors"))
    return stack


class TestCollectorErrorDiscrimination:
    """`_discover_subscription._run` — one collector failing, by failure kind."""

    def test_a_permission_denial_degrades_that_collector_only(self, discovery):
        with _stub_subscription(
            discovery,
            returns={"_collect_nsgs": [_Arm(id="nsg-1")]},
            raises={"_collect_firewalls": _http(403, "AuthorizationFailed")},
        ):
            topo = discovery._discover_subscription("sub-0001", "Prod")

        assert topo.discovery_blocked is False
        assert topo.block_reason.startswith("access_denied: ")
        assert "firewalls: access_denied" in topo.block_reason
        assert "AuthorizationFailed" not in topo.block_reason

    def test_a_missing_resource_degrades_that_collector_only(self, discovery):
        with _stub_subscription(
            discovery,
            returns={"_collect_nsgs": [_Arm(id="nsg-1")]},
            raises={"_collect_vwans": _not_found()},
        ):
            topo = discovery._discover_subscription("sub-0001", "Prod")

        assert topo.discovery_blocked is False
        assert "virtual_wans:" in topo.block_reason

    def test_a_throttle_degrades_that_collector_only(self, discovery):
        with _stub_subscription(
            discovery,
            returns={"_collect_nsgs": [_Arm(id="nsg-1")]},
            raises={"_collect_vnets": _http(429, "TooManyRequests")},
        ):
            topo = discovery._discover_subscription("sub-0001", "Prod")

        assert "vnets: throttled" in topo.block_reason
        assert "TooManyRequests" not in topo.block_reason

    def test_a_transport_failure_degrades_that_collector_only(self, discovery):
        with _stub_subscription(
            discovery,
            returns={"_collect_nsgs": [_Arm(id="nsg-1")]},
            raises={"_collect_vnets": ServiceRequestError(message="connection reset")},
        ):
            topo = discovery._discover_subscription("sub-0001", "Prod")

        assert topo.discovery_blocked is False
        assert "vnets: other" in topo.block_reason
        assert "connection reset" not in topo.block_reason

    def test_a_rejected_credential_aborts_discovery(self, discovery):
        """BEHAVIOUR CHANGE (T-404).

        Before: a 401 from one collector was recorded as that collector's
        warning, discovery carried on, and an all-but-empty topology was
        checkpointed as if the subscription had simply held nothing.
        After: it raises CNAAuthError, matching AWS `_discover_region`, which
        raises CNAAuthError on `AuthFailure`.
        """
        with (
            _stub_subscription(discovery, raises={"_collect_vnets": _auth_rejected()}),
            pytest.raises(CNAAuthError, match="sub-0001"),
        ):
            discovery._discover_subscription("sub-0001", "Prod")

    def test_a_non_azure_fault_is_still_contained(self, discovery):
        """The deliberate broad catch: a mapping bug must not lose the sweep."""
        with _stub_subscription(
            discovery,
            returns={"_collect_nsgs": [_Arm(id="nsg-1")]},
            raises={"_collect_vnets": TypeError("unsupported operand")},
        ):
            topo = discovery._discover_subscription("sub-0001", "Prod")

        assert topo.discovery_blocked is False
        assert "vnets: other" in topo.block_reason
        assert "unsupported operand" not in topo.block_reason


class TestSubscriptionClientConstruction:
    def test_a_transport_failure_blocks_the_subscription(self, discovery):
        discovery._credential = MagicMock()
        with patch(
            "azure.mgmt.network.NetworkManagementClient",
            side_effect=ServiceRequestError(message="DNS failure"),
        ):
            topo = discovery._discover_subscription("sub-0001", "Prod")

        assert topo.discovery_blocked is True
        assert topo.block_reason.startswith("other: ")
        assert "DNS failure" not in topo.block_reason

    def test_a_rejected_credential_aborts_discovery(self, discovery):
        """BEHAVIOUR CHANGE (T-404).

        Before: a 401 while building the ARM clients marked this one
        subscription blocked and the run continued through every other
        subscription, each failing the same way.
        After: it raises CNAAuthError — the credential, not the subscription,
        is the thing that is broken.
        """
        discovery._credential = MagicMock()
        with (
            patch("azure.mgmt.network.NetworkManagementClient", side_effect=_auth_rejected()),
            pytest.raises(CNAAuthError, match="sub-0001"),
        ):
            discovery._discover_subscription("sub-0001", "Prod")


class TestValidateAccessPreflight:
    def _wire(self, discovery):
        discovery._credential = MagicMock()
        discovery._sub_client = MagicMock()
        discovery._credential.get_token.return_value = MagicMock(expires_on=123)

    def test_a_subscription_the_principal_cannot_see_is_reported_not_raised(self, discovery):
        messages = []
        discovery._progress = messages.append
        with patch.object(discovery, "_init_credentials"):
            self._wire(discovery)
            discovery._sub_client.subscriptions.get.side_effect = _not_found()
            discovery.validate_access()

        assert any("NOT accessible" in m for m in messages)

    def test_a_forbidden_subscription_is_reported_not_raised(self, discovery):
        messages = []
        discovery._progress = messages.append
        with patch.object(discovery, "_init_credentials"):
            self._wire(discovery)
            discovery._sub_client.subscriptions.get.side_effect = _http(403, "AuthorizationFailed")
            discovery.validate_access()

        assert any("NOT accessible" in m for m in messages)

    def test_a_rejected_credential_is_fatal(self, discovery):
        """BEHAVIOUR CHANGE (T-404).

        Before: a 401 on `subscriptions.get` printed
        "subscription … NOT accessible — verify the SP has the Reader role",
        which sends the operator after an RBAC assignment when the credential
        itself was rejected.
        After: it raises CNAAuthError.
        """
        with patch.object(discovery, "_init_credentials"):
            self._wire(discovery)
            discovery._sub_client.subscriptions.get.side_effect = _auth_rejected()
            with pytest.raises(CNAAuthError):
                discovery.validate_access()


# ------------------------------------------------------- degrading collectors


class TestDegradingCollectors:
    """Handlers that log and degrade. Narrowing must not change what they do."""

    def test_direct_subscription_lookup_returns_none_when_forbidden(self, discovery):
        discovery._sub_client = MagicMock()
        discovery._sub_client.subscriptions.get.side_effect = _http(403, "AuthorizationFailed")

        assert discovery._get_subscription_direct("sub-1") is None

    def test_management_group_enumeration_returns_empty_when_forbidden(self, discovery):
        discovery._credential = MagicMock()
        api = MagicMock()
        api.return_value.management_groups.list.side_effect = _http(403, "AuthorizationFailed")
        with patch.dict(
            "sys.modules",
            {"azure.mgmt.managementgroups": MagicMock(ManagementGroupsMgmtClient=api)},
        ):
            assert discovery._collect_management_groups() == []

    def test_gateway_connections_return_empty_when_forbidden(self, discovery):
        net = MagicMock()
        net.virtual_network_gateway_connections.list.side_effect = _http(403, "AuthorizationFailed")

        assert discovery._collect_gateway_connections(net, "rg-net", "vgw-1") == []

    def test_a_missing_private_endpoint_nic_is_skipped(self, discovery):
        net = MagicMock()
        net.network_interfaces.get.side_effect = _not_found()
        pe = _Arm(network_interfaces=[_Arm(id="/subscriptions/s/resourceGroups/rg/x/nic-1")])

        assert AzureDiscovery._pe_private_ips(net, pe) == []

    def test_an_unreadable_vm_nic_is_skipped(self, discovery):
        net = MagicMock()
        net.network_interfaces.get.side_effect = _http(403, "AuthorizationFailed")
        vm = _Arm(
            id="/subscriptions/s/resourceGroups/rg/providers/x/vm-1",
            network_profile=_Arm(
                network_interfaces=[_Arm(id="/subscriptions/s/resourceGroups/rg/x/nic-1")]
            ),
        )

        assert discovery._collect_vm_nics(net, vm) == ([], False)

    def test_private_dns_returns_empty_when_forbidden(self, discovery):
        discovery._credential = MagicMock()
        client = MagicMock()
        client.return_value.private_zones.list.side_effect = _http(403, "AuthorizationFailed")
        with patch.dict(
            "sys.modules",
            {"azure.mgmt.privatedns": MagicMock(PrivateDnsManagementClient=client)},
        ):
            assert discovery._collect_private_dns("sub-0001") == []

    def test_bgp_timeouts_are_recorded_on_the_gateway_item(self, discovery):
        net = MagicMock()
        net.virtual_network_gateways.begin_get_bgp_peer_status.side_effect = ServiceResponseError(
            message="operation timed out"
        )
        net.virtual_network_gateways.begin_get_learned_routes.side_effect = _http(
            403, "AuthorizationFailed"
        )
        gw = _Arm(
            id="/subscriptions/s/resourceGroups/rg-net/providers/x/vgw-1",
            name="vgw-1",
            gateway_type="Vpn",
            enable_bgp=True,
            bgp_asn=65515,
        )

        item = discovery._collect_bgp_data(net, "sub-0001", [gw])[0]

        assert "BGP peers" in item.collection_error
        assert "Learned routes" in item.collection_error

    def test_network_watcher_listing_degrades_when_forbidden(self, discovery):
        net = MagicMock()
        net.network_watchers.list_all.side_effect = _http(403, "AuthorizationFailed")
        obs = ObservabilityData()

        discovery._obs_collect_network_watchers(net, "sub-1", obs)

        assert obs.network_watchers == []

    def test_diagnostic_settings_read_is_not_checked_when_forbidden(self, discovery):
        """A 403 degrades to NOT_CHECKED, not to "the control is absent"."""
        discovery._credential = MagicMock()
        client = MagicMock()
        client.send_request.side_effect = _http(403, "AuthorizationFailed")

        outcome = discovery._check_la_diagnostic(client, "/subscriptions/s/x/fw-1")

        assert outcome is DiagnosticCheck.NOT_CHECKED

    def test_gateway_metrics_still_record_the_gateway_when_throttled(self, discovery):
        metrics = NetworkMetrics()
        monitor = MagicMock()
        monitor.metrics.list.side_effect = _http(429, "TooManyRequests")
        gw = _Arm(id="vgw-1", name="vgw-1", gateway_type="Vpn", sku_name="VpnGw2")

        discovery._collect_gateway_metrics("sub-1", [gw], monitor, "ts", metrics)

        assert len(metrics.gateway_metrics) == 1

    def test_firewall_metrics_record_the_error_in_band(self, discovery):
        metrics = NetworkMetrics()
        monitor = MagicMock()
        monitor.metrics.list.side_effect = _http(403, "no Microsoft.Insights read")

        discovery._collect_firewall_metrics(
            "sub-1", [_Arm(id="fw-1", name="afw-1")], monitor, "ts", metrics
        )

        assert metrics.firewall_metrics[0].collection_error == "access_denied"

    def test_monitor_client_failure_is_recorded_and_vnet_math_still_runs(self, discovery):
        discovery._credential = MagicMock()
        ctx = _MetricsContext(
            sub_id="sub-1",
            gateways=[],
            vnets=[
                _Arm(
                    id="vnet-1",
                    address_space=["10.0.0.0/16"],
                    subnets=[_Arm(address_prefix="10.0.1.0/24")],
                )
            ],
        )
        with patch(
            "azure.mgmt.monitor.MonitorManagementClient",
            side_effect=_http(403, "AuthorizationFailed"),
        ):
            metrics = discovery._collect_network_metrics(ctx)

        assert metrics.collection_error
        assert metrics.vnet_utilization["vnet-1"] == 0.4

    def test_front_door_waf_enumeration_returns_empty_when_forbidden(self, discovery):
        discovery._credential = MagicMock()
        net = MagicMock()
        net.return_value.web_application_firewall_policies.list_all.side_effect = _http(
            403, "AuthorizationFailed"
        )
        with patch("azure.mgmt.network.NetworkManagementClient", net):
            assert discovery._collect_front_door_waf_policies("sub-0001") == []

    def test_defender_assessments_return_empty_when_forbidden(self, discovery):
        discovery._credential = MagicMock()
        sc = MagicMock()
        sc.return_value.assessments.list.side_effect = _http(403, "AuthorizationFailed")
        with patch.dict("sys.modules", {"azure.mgmt.security": MagicMock(SecurityCenter=sc)}):
            assert discovery._collect_defender_assessments("sub-0001") == []


class TestNonAzureFaults:
    """Handlers whose guarded call is not an Azure SDK call at all."""

    def test_an_unresolvable_endpoint_name_is_inconclusive(self):
        with patch("socket.gethostbyname", side_effect=socket.gaierror("NXDOMAIN")):
            assert AzureDiscovery._validate_pe_dns(["nope.example"], []) is None

    def test_an_unparseable_vnet_prefix_is_skipped(self, discovery):
        metrics = NetworkMetrics()
        vnets = [_Arm(id="vnet-bad", address_space=["not-a-cidr"], subnets=[])]

        discovery._compute_vnet_utilization(vnets, metrics)

        assert metrics.vnet_utilization == {}

    def test_an_unreadable_assessment_status_falls_back(self):
        class _Hostile:
            @property
            def status(self):
                raise AttributeError("status")

        assert AzureDiscovery._defender_status(_Hostile()) == "Unknown"

    def test_unreadable_assessment_resource_details_fall_back(self):
        class _Hostile:
            @property
            def resource_details(self):
                raise AttributeError("resource_details")

        assert AzureDiscovery._defender_resource(_Hostile()) == (None, None)


class TestDeliberateBroadCatches:
    """The handlers T-404 deliberately left broad, pinned so they stay broad."""

    def test_safe_list_swallows_anything(self):
        def _boom():
            raise TypeError("not iterable the way we thought")
            yield

        assert _safe_list(_boom()) == []

    def test_a_phase_two_scan_fault_does_not_lose_the_subscription(self, discovery):
        messages = []
        discovery._progress = messages.append
        topo = MagicMock()
        with patch.object(discovery, "_collect_nvas", side_effect=TypeError("mapping bug")):
            discovery._run_nva_scan(topo, MagicMock(), "sub-1", "Prod")

        assert any("NVA scan skipped" in m for m in messages)
