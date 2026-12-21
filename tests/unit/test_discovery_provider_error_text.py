"""Raw provider error text never reaches stored or displayed discovery data (CORE #312).

AWS's ``Error.Message`` and Azure's ``str(HttpResponseError)`` can carry account
and subscription ids, ARNs, policy fragments and request ids. Discovery records
a fixed category plus static remediation in ``block_reason`` /
``collection_error`` / the progress log, and keeps the raw text in the
server-side logger only. Every test raises an error whose text is a sentinel and
asserts the sentinel is absent from what is persisted or shown, and present in
the log.

All SDK calls are mocked; no cloud credentials are used.
"""

from __future__ import annotations

import json
import logging
from unittest.mock import MagicMock, patch

import botocore.exceptions
import pytest
from azure.core.exceptions import HttpResponseError, ServiceRequestError

from cna.core.auth import AwsCredentialSource
from cna.core.exceptions import CNAAuthError
from cna.core.topology_schema import AWSAccount, AWSTopology, AzureTopology, NetworkMetrics
from cna.modules.network.discovery.aws_discovery import (
    AWS_REGION_BLOCK_REMEDIATION,
    AWSDiscovery,
    DiscoveryOptions,
    aws_region_error_category,
)
from cna.modules.network.discovery.azure_discovery import (
    AZURE_BLOCK_REMEDIATION,
    AzureDiscovery,
    AzureDiscoveryOptions,
    _MetricsContext,
    azure_error_category,
)
from cna.modules.network.discovery.provider_errors import (
    ACCESS_DENIED,
    OPT_IN_REQUIRED,
    OTHER,
    THROTTLED,
    format_block_reason,
    primary_category,
)

#: Shaped like what a provider message can carry: an account id, an ARN and a
#: request id. Nothing outside the server-side log may contain any part of it.
SENTINEL = "SENTINEL-312 arn:aws:iam::999988887777:role/LeakedRole RequestId: 0f0e0d0c-sentinel-312"
SENTINEL_MARKER = "SENTINEL-312"
ENGAGEMENT_ID = "test-20261221-0312"


def _logged(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(r.getMessage() for r in caplog.records)


def _http(status: int) -> HttpResponseError:
    err = HttpResponseError(message=SENTINEL)
    err.status_code = status
    return err


# ---------------------------------------------------------------------- AWS


def _client_error(code: str) -> botocore.exceptions.ClientError:
    return botocore.exceptions.ClientError(
        {"Error": {"Code": code, "Message": SENTINEL}}, "DescribeVpcs"
    )


@pytest.fixture
def aws_store():
    s = MagicMock()
    s.engagement_id = ENGAGEMENT_ID
    s.list_completed_checkpoints.return_value = []
    return s


@pytest.fixture
def aws_discovery(aws_store):
    d = AWSDiscovery(
        store=aws_store,
        options=DiscoveryOptions(
            org_role_arn="arn:aws:iam::123456789012:role/CNA-ReadOnly",
            credential_source=AwsCredentialSource.AMBIENT,
            regions=["us-east-1"],
            account_ids=["123456789012"],
        ),
    )
    d._mgmt_session = MagicMock()
    return d


def _failing_session(code: str) -> MagicMock:
    session = MagicMock()
    session.client.return_value.get_paginator.side_effect = _client_error(code)
    return session


class TestAwsRegionBlockReason:
    @pytest.mark.parametrize(
        ("code", "category"),
        [
            ("UnauthorizedOperation", ACCESS_DENIED),
            ("AccessDenied", ACCESS_DENIED),
            ("AccessDeniedException", ACCESS_DENIED),
            ("OptInRequired", OPT_IN_REQUIRED),
            ("RequestLimitExceeded", THROTTLED),
            ("ThrottlingException", THROTTLED),
            ("InternalError", OTHER),
        ],
    )
    def test_block_reason_is_category_and_remediation_only(
        self, aws_discovery, caplog, code, category
    ):
        caplog.set_level(logging.WARNING, logger="cna.discovery.aws")

        topo = aws_discovery._discover_region(_failing_session(code), "123456789012", "us-east-1")

        assert topo.discovery_blocked is True
        assert topo.block_reason == format_block_reason(
            category, AWS_REGION_BLOCK_REMEDIATION[category]
        )
        assert SENTINEL_MARKER not in topo.model_dump_json()
        # The raw text is not lost: it is in the server-side log.
        assert SENTINEL in _logged(caplog)

    def test_sentinel_never_reaches_the_topology_or_the_checkpoint(
        self, aws_discovery, aws_store, caplog
    ):
        """End to end through `_discover_account`: what is persisted is clean."""
        caplog.set_level(logging.WARNING, logger="cna.discovery.aws")
        aws_discovery._mgmt_session = _failing_session("UnauthorizedOperation")
        account = AWSAccount(account_id="123456789012", is_management_account=True)
        topology = AWSTopology(engagement_id=ENGAGEMENT_ID, accounts=[account])

        with (
            patch.object(aws_discovery, "_get_enabled_regions", return_value=["us-east-1"]),
            patch.object(aws_discovery, "_collect_account_cost", return_value=[]),
        ):
            aws_discovery._discover_account(account, topology, ENGAGEMENT_ID)

        assert topology.regions[0].discovery_blocked is True
        assert SENTINEL_MARKER not in topology.model_dump_json()
        checkpoint = aws_store.write_discovery_checkpoint.call_args.args[3]
        assert SENTINEL_MARKER not in json.dumps(checkpoint)
        assert SENTINEL in _logged(caplog)

    def test_auth_failure_exception_carries_no_aws_text(self, aws_discovery, caplog):
        caplog.set_level(logging.WARNING, logger="cna.discovery.aws")

        with pytest.raises(CNAAuthError) as excinfo:
            aws_discovery._discover_region(
                _failing_session("AuthFailure"), "123456789012", "us-east-1"
            )

        assert SENTINEL_MARKER not in str(excinfo.value)
        assert SENTINEL in _logged(caplog)

    def test_every_category_has_remediation(self):
        assert set(AWS_REGION_BLOCK_REMEDIATION) == {
            ACCESS_DENIED,
            OPT_IN_REQUIRED,
            THROTTLED,
            OTHER,
        }


class TestCategories:
    @pytest.mark.parametrize(
        ("code", "category"),
        [
            ("UnauthorizedOperation", ACCESS_DENIED),
            ("OptInRequired", OPT_IN_REQUIRED),
            ("Throttling", THROTTLED),
            ("", OTHER),
            ("SomethingNew", OTHER),
        ],
    )
    def test_aws_region_error_category(self, code, category):
        assert aws_region_error_category(code) == category

    @pytest.mark.parametrize(
        ("exc", "category"),
        [
            (_http(401), ACCESS_DENIED),
            (_http(403), ACCESS_DENIED),
            (_http(429), THROTTLED),
            (_http(404), OTHER),
            (RuntimeError("x"), OTHER),
        ],
    )
    def test_azure_error_category(self, exc, category):
        assert azure_error_category(exc) == category

    def test_primary_category_prefers_the_most_actionable(self):
        assert primary_category([OTHER, THROTTLED, ACCESS_DENIED]) == ACCESS_DENIED
        assert primary_category([OTHER, THROTTLED]) == THROTTLED
        assert primary_category([]) == OTHER

    def test_every_azure_category_has_remediation(self):
        assert set(AZURE_BLOCK_REMEDIATION) == {ACCESS_DENIED, THROTTLED, OTHER}


# -------------------------------------------------------------------- Azure


class _Arm:
    """Stand-in for an ARM SDK model object; unset attributes read as None."""

    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)

    def __getattr__(self, name):
        return None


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

_PHASE2_METHODS = [
    "_collect_nvas",
    "_collect_bgp_data",
    "_collect_observability",
    "_collect_network_metrics",
    "_collect_front_door_waf_policies",
    "_collect_defender_assessments",
]


@pytest.fixture
def azure_discovery():
    store = MagicMock()
    store.engagement_id = ENGAGEMENT_ID
    store.list_completed_checkpoints.return_value = []
    d = AzureDiscovery(
        store=store,
        options=AzureDiscoveryOptions(
            tenant_id="00000000-0000-0000-0000-000000000001",
            subscription_ids=["sub-0001"],
        ),
    )
    d._credential = MagicMock()
    return d


def _stub_subscription(discovery, phase1_raises=None, phase2_raises=None):
    import contextlib

    phase1_raises = phase1_raises or {}
    stack = contextlib.ExitStack()
    stack.enter_context(patch("azure.mgmt.network.NetworkManagementClient"))
    rmc = stack.enter_context(patch("azure.mgmt.resource.resources.ResourceManagementClient"))
    rmc.return_value.resource_groups.list.return_value = []
    for method in _PHASE1_METHODS:
        if method in phase1_raises:
            stack.enter_context(patch.object(discovery, method, side_effect=phase1_raises[method]))
        else:
            stack.enter_context(patch.object(discovery, method, return_value=[]))
    for method in _PHASE2_METHODS:
        if phase2_raises is not None:
            stack.enter_context(patch.object(discovery, method, side_effect=phase2_raises))
        else:
            stack.enter_context(patch.object(discovery, method, return_value=None))
    return stack


def _azure_topology(sub_topo) -> str:
    return AzureTopology(
        engagement_id=ENGAGEMENT_ID,
        tenant_id="00000000-0000-0000-0000-000000000001",
        subscriptions=[sub_topo],
    ).model_dump_json()


class TestAzureSubscriptionBlockReason:
    @pytest.mark.parametrize(
        ("exc", "category"),
        [
            (_http(403), ACCESS_DENIED),
            (_http(429), THROTTLED),
            (_http(500), OTHER),
            (ServiceRequestError(message=SENTINEL), OTHER),
            (RuntimeError(SENTINEL), OTHER),
        ],
    )
    def test_collector_errors_record_category_not_text(
        self, azure_discovery, caplog, exc, category
    ):
        caplog.set_level(logging.WARNING, logger="cna.discovery.azure")
        progress: list[str] = []
        azure_discovery._progress = progress.append
        raises = dict.fromkeys(_PHASE1_METHODS, exc)

        with _stub_subscription(azure_discovery, phase1_raises=raises):
            topo = azure_discovery._discover_subscription("sub-0001", "Prod")

        assert topo.discovery_blocked is True
        assert topo.block_reason.startswith(
            format_block_reason(category, AZURE_BLOCK_REMEDIATION[category])
        )
        assert f"vnets: {category}" in topo.block_reason
        assert SENTINEL_MARKER not in _azure_topology(topo)
        assert not any(SENTINEL_MARKER in m for m in progress)
        assert SENTINEL in _logged(caplog)

    def test_mixed_failures_summarise_the_most_actionable_category(self, azure_discovery):
        raises = {"_collect_vnets": _http(429), "_collect_nsgs": _http(403)}

        with _stub_subscription(azure_discovery, phase1_raises=raises):
            topo = azure_discovery._discover_subscription("sub-0001", "Prod")

        assert topo.block_reason.startswith(f"{ACCESS_DENIED}: ")
        assert "vnets: throttled" in topo.block_reason
        assert "nsgs: access_denied" in topo.block_reason

    def test_arm_client_failure_records_category_not_text(self, azure_discovery, caplog):
        caplog.set_level(logging.WARNING, logger="cna.discovery.azure")
        with patch("azure.mgmt.network.NetworkManagementClient", side_effect=_http(403)):
            topo = azure_discovery._discover_subscription("sub-0001", "Prod")

        assert topo.discovery_blocked is True
        assert topo.block_reason == format_block_reason(
            ACCESS_DENIED, AZURE_BLOCK_REMEDIATION[ACCESS_DENIED]
        )
        assert SENTINEL_MARKER not in _azure_topology(topo)
        assert SENTINEL in _logged(caplog)

    def test_optional_scan_failures_keep_text_out_of_progress(self, azure_discovery, caplog):
        caplog.set_level(logging.WARNING, logger="cna.discovery.azure")
        progress: list[str] = []
        azure_discovery._progress = progress.append

        with _stub_subscription(azure_discovery, phase2_raises=_http(403)):
            topo = azure_discovery._discover_subscription("sub-0001", "Prod")

        skipped = [m for m in progress if "skipped" in m]
        assert len(skipped) == len(_PHASE2_METHODS)
        assert all(m.endswith(f"({ACCESS_DENIED})") for m in skipped)
        assert not any(SENTINEL_MARKER in m for m in progress)
        assert SENTINEL_MARKER not in _azure_topology(topo)
        assert SENTINEL in _logged(caplog)

    def test_preflight_progress_carries_no_azure_text(self, azure_discovery, caplog):
        caplog.set_level(logging.WARNING, logger="cna.discovery.azure")
        progress: list[str] = []
        azure_discovery._progress = progress.append
        azure_discovery._sub_client = MagicMock()
        azure_discovery._credential.get_token.return_value = MagicMock(expires_on=1)
        azure_discovery._sub_client.subscriptions.get.side_effect = _http(403)

        with patch.object(azure_discovery, "_init_credentials"):
            azure_discovery.validate_access()

        assert any(f"NOT accessible ({ACCESS_DENIED})" in m for m in progress)
        assert not any(SENTINEL_MARKER in m for m in progress)
        assert SENTINEL in _logged(caplog)


class TestAzureCollectionError:
    def test_metric_items_record_category_not_text(self, azure_discovery):
        monitor = MagicMock()
        monitor.metrics.list.side_effect = _http(403)
        metrics = NetworkMetrics()
        item = _Arm(id="res-1", name="res-1", bandwidth_mbps=100)

        azure_discovery._collect_firewall_metrics("sub-1", [item], monitor, "ts", metrics)
        azure_discovery._collect_lb_metrics("sub-1", [item], monitor, "ts", metrics)
        azure_discovery._collect_er_metrics("sub-1", [item], monitor, "ts", metrics)
        azure_discovery._collect_appgw_metrics("sub-1", [item], monitor, "ts", metrics)

        errors = [
            metrics.firewall_metrics[0].collection_error,
            metrics.lb_metrics[0].collection_error,
            metrics.er_circuit_metrics[0].collection_error,
            metrics.appgw_metrics[0].collection_error,
        ]
        assert errors == [ACCESS_DENIED] * 4
        assert SENTINEL_MARKER not in metrics.model_dump_json()

    def test_monitor_client_failure_records_category_not_text(self, azure_discovery, caplog):
        caplog.set_level(logging.WARNING, logger="cna.discovery.azure")
        ctx = _MetricsContext(sub_id="sub-1", gateways=[])
        with (
            patch("azure.mgmt.monitor.MonitorManagementClient", side_effect=_http(429)),
            patch.object(azure_discovery, "_collect_nta_metrics"),
            patch.object(azure_discovery, "_collect_cost_metrics"),
        ):
            metrics = azure_discovery._collect_network_metrics(ctx)

        assert metrics.collection_error == THROTTLED
        assert SENTINEL_MARKER not in metrics.model_dump_json()
        assert SENTINEL in _logged(caplog)

    def test_bgp_errors_record_category_not_text(self, azure_discovery, caplog):
        caplog.set_level(logging.WARNING, logger="cna.discovery.azure")
        net = MagicMock()
        net.virtual_network_gateways.begin_get_bgp_peer_status.side_effect = _http(403)
        net.virtual_network_gateways.begin_get_learned_routes.side_effect = _http(429)
        gw = _Arm(
            id="/subscriptions/s/resourceGroups/rg-net/providers/x/vgw-1",
            name="vgw-1",
            resource_group="rg-net",
            gateway_type="Vpn",
            enable_bgp=True,
            bgp_asn=65515,
        )

        item = azure_discovery._collect_bgp_data(net, "sub-0001", [gw])[0]

        assert item.collection_error == "BGP peers: access_denied; Learned routes: throttled"
        assert SENTINEL_MARKER not in item.model_dump_json()
        assert SENTINEL in _logged(caplog)
