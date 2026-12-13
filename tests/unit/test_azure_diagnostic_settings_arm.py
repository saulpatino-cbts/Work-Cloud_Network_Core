"""The generic-ARM diagnosticSettings read (board CORE #229).

``_check_la_diagnostic`` stopped using ``MonitorManagementClient`` and now issues
a request through ``ResourceManagementClient.send_request``. A MagicMock would
prove only that the method was called; what has to be right is the URL, the
api-version and the handling of a non-200, and all three are produced by the
SDK's own pipeline rather than by this repository's code.

So these tests drive a **real** ``ResourceManagementClient`` whose transport is
a canned HTTP adapter. The request therefore goes through the real credential,
endpoint-formatting, retry and logging policies and the assertions are made on
the URL the SDK actually produced. Nothing reaches the network: the adapter is
the only thing mounted on the session, so an unmatched host raises rather than
dials out.

What these tests cannot establish, stated rather than implied: that Azure
answers this request as documented. That needs a live call against a real
subscription, which is out of scope here. The shape of the 200 body is taken
from https://learn.microsoft.com/rest/api/monitor/diagnostic-settings/list
(read 2026-12-12).
"""

from __future__ import annotations

import datetime as dt
import io
import json
import logging
from unittest.mock import MagicMock, patch

import pytest
import requests
import urllib3
from azure.core.credentials import AccessToken
from azure.core.pipeline.transport import RequestsTransport

# Bound here, before any test patches the module attribute: the canned-client
# helper below must build a REAL client even while the constructor is patched.
from azure.mgmt.resource.resources import (
    ResourceManagementClient as _RealResourceManagementClient,
)

from cna.core.topology_schema import ObservabilityData
from cna.modules.network.discovery import azure_discovery
from cna.modules.network.discovery.azure_discovery import (
    AzureDiscovery,
    AzureDiscoveryOptions,
    DiagnosticCheck,
    _ObservabilityContext,
)

RESOURCE_ID = (
    "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-net"
    "/providers/Microsoft.Network/azureFirewalls/afw-1"
)
WORKSPACE_ID = (
    "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-obs"
    "/providers/Microsoft.OperationalInsights/workspaces/law-1"
)


class _FixedCredential:
    """A credential whose token is plainly fabricated and never leaves the test."""

    def get_token(self, *scopes: str, **kwargs: object) -> AccessToken:
        expires = int((dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)).timestamp())
        return AccessToken("placeholder-not-a-token", expires)  # noqa: S106


class _CannedAdapter(requests.adapters.BaseAdapter):
    """Answers every request with one canned response and records the URL."""

    def __init__(self, status: int, body: str, content_type: str = "application/json"):
        super().__init__()
        self.status = status
        self.body = body
        self.content_type = content_type
        self.urls: list[str] = []

    def send(self, request, **kwargs):  # noqa: ANN001, ANN003
        self.urls.append(request.url)
        payload = self.body.encode("utf-8")
        headers = {
            "Content-Type": self.content_type,
            "Content-Length": str(len(payload)),
        }
        # A real urllib3 response, not a bare `requests.Response`: azure-core's
        # requests transport sets `response.raw.enforce_content_length` before
        # it reads anything, so a response with no `raw` never gets as far as
        # the code under test.
        response = requests.Response()
        response.raw = urllib3.HTTPResponse(
            body=io.BytesIO(payload),
            headers=headers,
            status=self.status,
            preload_content=False,
        )
        response.status_code = self.status
        response.headers.update(headers)
        response.url = request.url
        response.request = request
        return response

    def close(self) -> None:
        return None


def _discovery() -> AzureDiscovery:
    store = MagicMock()
    store.engagement_id = "test-20261212-0001"
    store.list_completed_checkpoints.return_value = []
    discovery = AzureDiscovery(
        store=store,
        options=AzureDiscoveryOptions(
            tenant_id="00000000-0000-0000-0000-000000000001",
            subscription_ids=["sub-0001"],
        ),
    )
    discovery._credential = _FixedCredential()
    return discovery


def _canned_client(adapter: _CannedAdapter, sub_id: str = "sub-1"):  # noqa: ANN201
    """A real ResourceManagementClient whose only transport is *adapter*."""
    session = requests.Session()
    session.adapters.clear()
    session.mount("https://", adapter)
    transport = RequestsTransport(session=session, session_owner=False)

    return _RealResourceManagementClient(
        _FixedCredential(), sub_id, transport=transport, retry_total=0
    )


def _run(adapter: _CannedAdapter, resource_id: str = RESOURCE_ID) -> DiagnosticCheck:
    client = _canned_client(adapter)
    try:
        return _discovery()._check_la_diagnostic(client, resource_id)
    finally:
        client.close()


def _collection(*settings: dict) -> str:
    return json.dumps({"value": list(settings)})


class TestRequestShape:
    def test_it_asks_arm_for_the_preview_api_version_at_the_resource_scope(self):
        adapter = _CannedAdapter(200, _collection())

        _run(adapter)

        assert len(adapter.urls) == 1
        url = adapter.urls[0]
        # The endpoint is supplied by the SDK's cloud settings, not by this
        # repository: that is the point of going through send_request.
        assert url.startswith("https://management.azure.com/subscriptions/")
        assert RESOURCE_ID in url
        assert "/providers/Microsoft.Insights/diagnosticSettings" in url
        assert "api-version=2021-05-01-preview" in url

    def test_the_resource_id_is_not_doubled_up_on_its_leading_slash(self):
        adapter = _CannedAdapter(200, _collection())

        _run(adapter)

        assert "//subscriptions" not in adapter.urls[0].removeprefix("https://")


class TestVerdict:
    def test_a_log_analytics_sink_reports_present(self):
        adapter = _CannedAdapter(200, _collection({"properties": {"workspaceId": WORKSPACE_ID}}))

        assert _run(adapter) is DiagnosticCheck.PRESENT

    def test_no_settings_at_all_reports_absent(self):
        assert _run(_CannedAdapter(200, _collection())) is DiagnosticCheck.ABSENT

    def test_a_storage_only_sink_reports_absent(self):
        adapter = _CannedAdapter(
            200,
            _collection({"properties": {"storageAccountId": "/subscriptions/x/sa"}}),
        )

        assert _run(adapter) is DiagnosticCheck.ABSENT

    def test_an_empty_workspace_id_reports_absent(self):
        """ARM returns `"workspaceId": ""` for a setting with no LA sink.

        The documented sample response carries exactly that, which is why the
        check is a truthiness test and not a key-presence test.
        """
        adapter = _CannedAdapter(200, _collection({"properties": {"workspaceId": ""}}))

        assert _run(adapter) is DiagnosticCheck.ABSENT

    def test_one_log_analytics_sink_among_several_reports_present(self):
        adapter = _CannedAdapter(
            200,
            _collection(
                {"properties": {"storageAccountId": "/subscriptions/x/sa"}},
                {"properties": {"workspaceId": WORKSPACE_ID}},
            ),
        )

        assert _run(adapter) is DiagnosticCheck.PRESENT


class TestNonSuccess:
    """A failed read is NOT CHECKED, never "the control is absent".

    Board CORE #238. Before it, every one of these returned `False`, and
    `_obs_tally_diagnostics` had already incremented `*_total`, so a 403 on a
    firewall published "this firewall has no diagnostic settings" — a control
    reported missing on a resource nobody could read.

    Each failure mode is asserted separately rather than parametrized over a
    status code, because they do not share a code path: 403 and 429 raise
    `HttpResponseError` from `raise_for_status()`, while a 200 with an
    unparsable body raises `ValueError` out of `.json()` and reaches a
    different handler.
    """

    def _outcome_and_log(
        self,
        adapter: _CannedAdapter,
        caplog,  # noqa: ANN001
    ) -> tuple[DiagnosticCheck, list[str]]:
        with caplog.at_level(logging.DEBUG, logger=azure_discovery.logger.name):
            outcome = _run(adapter)
        return outcome, [r.getMessage() for r in caplog.records]

    def test_a_403_is_not_checked_and_is_logged(self, caplog):  # noqa: ANN001
        adapter = _CannedAdapter(403, json.dumps({"error": {"code": "AuthorizationFailed"}}))

        outcome, messages = self._outcome_and_log(adapter, caplog)

        assert outcome is DiagnosticCheck.NOT_CHECKED, (
            "a denied read was reported as a resource without diagnostics; the "
            "assessment identity's permissions gap became a customer finding"
        )
        assert any("Diagnostic settings query failed" in m for m in messages), messages

    def test_a_429_is_not_checked_and_is_logged(self, caplog):  # noqa: ANN001
        adapter = _CannedAdapter(429, json.dumps({"error": {"code": "TooManyRequests"}}))

        outcome, messages = self._outcome_and_log(adapter, caplog)

        assert outcome is DiagnosticCheck.NOT_CHECKED, (
            "a throttled read was reported as absent; ARM throttling would "
            "silently depress the reported coverage of a large estate"
        )
        assert any("Diagnostic settings query failed" in m for m in messages), messages

    def test_a_500_is_not_checked(self, caplog):  # noqa: ANN001
        adapter = _CannedAdapter(500, json.dumps({"error": {"code": "InternalServerError"}}))

        outcome, _ = self._outcome_and_log(adapter, caplog)

        assert outcome is DiagnosticCheck.NOT_CHECKED

    def test_a_404_is_not_checked_and_is_logged(self, caplog):  # noqa: ANN001
        adapter = _CannedAdapter(404, json.dumps({"error": {"code": "NotFound"}}))

        outcome, messages = self._outcome_and_log(adapter, caplog)

        assert outcome is DiagnosticCheck.NOT_CHECKED
        assert any("Diagnostic settings query failed" in m for m in messages), messages

    def test_a_200_with_an_unparsable_body_is_not_checked_and_is_logged(self, caplog):  # noqa: ANN001
        """A proxy sign-in page, or any 200 that is not JSON.

        This is the `ValueError` arm, not the `AzureError` arm: the status says
        success and the body says nothing, so the read did not happen either.
        """
        adapter = _CannedAdapter(200, "<html>a proxy sign-in page</html>", "text/html")

        outcome, messages = self._outcome_and_log(adapter, caplog)

        assert outcome is DiagnosticCheck.NOT_CHECKED
        assert any("unparsable" in m for m in messages), messages

    def test_a_200_empty_collection_does_not_take_the_failure_path(self, caplog):  # noqa: ANN001
        """The other half of the same assertion: a real clean read is absent, not unchecked.

        Without this, a `raise_for_status()` that fired on every response, or a
        handler that answered NOT_CHECKED unconditionally, would satisfy every
        test above.
        """
        outcome, messages = self._outcome_and_log(_CannedAdapter(200, _collection()), caplog)

        assert outcome is DiagnosticCheck.ABSENT
        assert not any("Diagnostic settings query failed" in m for m in messages), messages


class TestAnUnusableResourceIdIsNotChecked:
    """`resource.id` is Optional[str] on every SDK model and is passed straight in.

    A None must not become the literal string "None" in the request path, 404,
    and be tallied as a resource with no diagnostic settings.
    """

    @pytest.mark.parametrize("bad_id", [None, "", "not-an-arm-id"])
    def test_it_raises_rather_than_reporting_absent(self, bad_id):  # noqa: ANN001
        adapter = _CannedAdapter(200, _collection())

        with pytest.raises(RuntimeError, match="NOT CHECKED"):
            _run(adapter, resource_id=bad_id)

        assert adapter.urls == [], "an unusable id must not reach the network"


class TestNotCheckedIsNotAbsent:
    """The invariant board CORE #214 established, carried onto the new surface.

    `_obs_tally_diagnostics` increments `*_total` before calling this, so a
    `False` means "looked, and the control is absent". If the SDK surface is
    gone, the truth is "not checked", and returning False would publish
    "0 of N resources have diagnostics" for resources nobody looked at —
    analysis_engine.py then raises a remediation finding per resource and
    ch5_resilience.j2 prints it. The failure has to be loud instead.
    """

    def test_a_client_without_send_request_raises_rather_than_reporting_absent(self):
        class _NoSendRequest:
            def __init__(self, credential, subscription_id):  # noqa: ANN001
                pass

        with patch(
            "azure.mgmt.resource.resources.ResourceManagementClient",
            _NoSendRequest,
        ):
            with pytest.raises(RuntimeError, match="NOT CHECKED"):
                with _discovery()._arm_client_for("sub-1"):
                    pass

    def test_a_missing_sdk_is_not_swallowed(self):
        """ImportError must reach _run_observability_scan, not become a verdict."""
        with patch.dict("sys.modules", {"azure.mgmt.resource.resources": None}):
            with pytest.raises(ImportError):
                with _discovery()._arm_client_for("sub-1"):
                    pass


class _Resource:
    """The one attribute `_obs_tally_diagnostics` reads off a discovered resource."""

    def __init__(self, name: str) -> None:
        self.id = f"{RESOURCE_ID}-{name}"


class _CountingClientFactory:
    """Builds canned ARM clients and records construction and close calls."""

    def __init__(self, adapter: _CannedAdapter) -> None:
        self._adapter = adapter
        self.built = 0
        self.closed = 0

    def __call__(self, credential, subscription_id):  # noqa: ANN001, ANN204
        self.built += 1
        client = _canned_client(self._adapter, subscription_id)
        inner_close = client.close
        factory = self

        def _close() -> None:
            factory.closed += 1
            inner_close()

        client.close = _close
        return client


def _context(**groups) -> _ObservabilityContext:  # noqa: ANN003
    return _ObservabilityContext(net=MagicMock(), sub_id="sub-1", nsg_count=0, **groups)


class TestTheTallyKeepsNotCheckedApartFromAbsent:
    """The counters board CORE #238 added, end to end through the collector."""

    def _collect(self, adapter: _CannedAdapter, ctx: _ObservabilityContext) -> ObservabilityData:
        obs = ObservabilityData()
        factory = _CountingClientFactory(adapter)
        with patch(
            "azure.mgmt.resource.resources.ResourceManagementClient",
            side_effect=factory,
        ):
            _discovery()._obs_collect_diagnostics("sub-1", ctx, obs)
        return obs

    def test_a_denied_read_lands_in_not_checked_not_in_the_gap(self):
        adapter = _CannedAdapter(403, json.dumps({"error": {"code": "AuthorizationFailed"}}))

        obs = self._collect(adapter, _context(firewalls=[_Resource("afw-1")]))

        assert obs.firewalls_total == 1
        assert obs.firewalls_with_diagnostics == 0
        assert obs.firewalls_not_checked == 1
        assert obs.firewalls_total - obs.firewalls_not_checked == 0, (
            "the checked denominator must be zero, so no coverage percentage "
            "is computed over a resource nobody read"
        )

    def test_an_observed_sink_is_counted_as_present(self):
        adapter = _CannedAdapter(200, _collection({"properties": {"workspaceId": WORKSPACE_ID}}))

        obs = self._collect(adapter, _context(load_balancers=[_Resource("lb-1")]))

        assert (obs.lb_total, obs.lb_with_diagnostics, obs.lb_not_checked) == (1, 1, 0)

    def test_a_clean_empty_read_is_still_counted_as_absent(self):
        obs = self._collect(_CannedAdapter(200, _collection()), _context(appgws=[_Resource("ag")]))

        assert (obs.appgw_total, obs.appgw_with_diagnostics, obs.appgw_not_checked) == (1, 0, 0)

    def test_a_fully_denied_subscription_does_not_render_as_zero_percent(self):
        """Every read denied: the checked denominator is zero in every group.

        This is the acceptance condition stated on board CORE #238 — such a
        subscription used to publish "0 of N have diagnostics" for every
        resource type in it.
        """
        adapter = _CannedAdapter(403, json.dumps({"error": {"code": "AuthorizationFailed"}}))
        ctx = _context(
            firewalls=[_Resource("afw-1")],
            bastion_hosts=[_Resource("bas-1")],
            gateways=[_Resource("vgw-1")],
            appgws=[_Resource("agw-1")],
            load_balancers=[_Resource("lb-1"), _Resource("lb-2")],
        )

        obs = self._collect(adapter, ctx)

        for total_attr, diag_attr, unchecked_attr in (
            ("firewalls_total", "firewalls_with_diagnostics", "firewalls_not_checked"),
            ("bastion_total", "bastion_with_diagnostics", "bastion_not_checked"),
            ("gateways_total", "gateways_with_diagnostics", "gateways_not_checked"),
            ("appgw_total", "appgw_with_diagnostics", "appgw_not_checked"),
            ("lb_total", "lb_with_diagnostics", "lb_not_checked"),
        ):
            total = getattr(obs, total_attr)
            assert getattr(obs, unchecked_attr) == total, total_attr
            assert getattr(obs, diag_attr) == 0, diag_attr
            assert total - getattr(obs, unchecked_attr) == 0, (
                f"{total_attr} leaves a nonzero checked denominator, so the "
                "report would still compute a 0% coverage figure"
            )


class TestOneClientPerSubscription:
    """Board CORE #239: construction was per resource, and nothing was closed."""

    def _collect(self, ctx: _ObservabilityContext) -> _CountingClientFactory:
        adapter = _CannedAdapter(200, _collection())
        factory = _CountingClientFactory(adapter)
        with patch(
            "azure.mgmt.resource.resources.ResourceManagementClient",
            side_effect=factory,
        ):
            _discovery()._obs_collect_diagnostics("sub-1", ctx, ObservabilityData())
        return factory

    def test_six_resources_across_three_groups_build_exactly_one_client(self):
        factory = self._collect(
            _context(
                firewalls=[_Resource("afw-1"), _Resource("afw-2")],
                gateways=[_Resource("vgw-1")],
                load_balancers=[_Resource("lb-1"), _Resource("lb-2"), _Resource("lb-3")],
            )
        )

        assert factory.built == 1, (
            f"built {factory.built} ResourceManagementClient(s) for one "
            "subscription; each one opens its own connection pool against the "
            "same throttled ARM endpoint"
        )

    def test_the_client_is_closed_when_the_subscription_scan_ends(self):
        factory = self._collect(_context(firewalls=[_Resource("afw-1")]))

        assert factory.closed == 1

    def test_the_client_is_closed_on_the_error_path(self):
        """A resource with no usable ARM id aborts the scan mid-loop."""
        adapter = _CannedAdapter(200, _collection())
        factory = _CountingClientFactory(adapter)
        broken = _Resource("afw-1")
        broken.id = None
        with patch(
            "azure.mgmt.resource.resources.ResourceManagementClient",
            side_effect=factory,
        ):
            with pytest.raises(RuntimeError, match="NOT CHECKED"):
                _discovery()._obs_collect_diagnostics(
                    "sub-1", _context(firewalls=[broken]), ObservabilityData()
                )

        assert (factory.built, factory.closed) == (1, 1)

    def test_a_subscription_with_none_of_these_resources_builds_no_client(self):
        assert self._collect(_context()).built == 0
