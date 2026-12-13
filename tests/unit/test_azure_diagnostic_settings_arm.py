"""The generic-ARM diagnosticSettings read (board CORE #229).

``_has_la_diagnostic`` stopped using ``MonitorManagementClient`` and now issues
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

from cna.modules.network.discovery import azure_discovery
from cna.modules.network.discovery.azure_discovery import (
    AzureDiscovery,
    AzureDiscoveryOptions,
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


def _run(adapter: _CannedAdapter, resource_id: str = RESOURCE_ID) -> bool:
    session = requests.Session()
    session.adapters.clear()
    session.mount("https://", adapter)
    transport = RequestsTransport(session=session, session_owner=False)

    from azure.mgmt.resource.resources import ResourceManagementClient

    def _client(credential, subscription_id):  # noqa: ANN001, ANN202
        return ResourceManagementClient(
            credential, subscription_id, transport=transport, retry_total=0
        )

    with patch(
        "azure.mgmt.resource.resources.ResourceManagementClient",
        side_effect=_client,
    ):
        return _discovery()._has_la_diagnostic("sub-1", resource_id)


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
    def test_a_log_analytics_sink_reports_true(self):
        adapter = _CannedAdapter(200, _collection({"properties": {"workspaceId": WORKSPACE_ID}}))

        assert _run(adapter) is True

    def test_no_settings_at_all_reports_false(self):
        assert _run(_CannedAdapter(200, _collection())) is False

    def test_a_storage_only_sink_reports_false(self):
        adapter = _CannedAdapter(
            200,
            _collection({"properties": {"storageAccountId": "/subscriptions/x/sa"}}),
        )

        assert _run(adapter) is False

    def test_an_empty_workspace_id_reports_false(self):
        """ARM returns `"workspaceId": ""` for a setting with no LA sink.

        The documented sample response carries exactly that, which is why the
        check is a truthiness test and not a key-presence test.
        """
        adapter = _CannedAdapter(200, _collection({"properties": {"workspaceId": ""}}))

        assert _run(adapter) is False

    def test_one_log_analytics_sink_among_several_reports_true(self):
        adapter = _CannedAdapter(
            200,
            _collection(
                {"properties": {"storageAccountId": "/subscriptions/x/sa"}},
                {"properties": {"workspaceId": WORKSPACE_ID}},
            ),
        )

        assert _run(adapter) is True


class TestNonSuccess:
    """A failed read must take the failure path, not the success path.

    Asserting only `is False` here would be a tautology: a 403 body carries no
    `value` key, so deleting `raise_for_status()` returns False too and the test
    would stay green over the removed guard. What the guard actually changes is
    observable — the read is routed through the `except AzureError` handler and
    logged as a failure instead of passing silently as a clean empty collection —
    so that is what these assert.

    The verdict itself is still False, which conflates "denied" with "absent".
    That conflation predates board CORE #229 (the MonitorManagementClient path
    did the same) and carrying a third outcome out through the analysis engine
    and the report template is its own change; these tests pin the behaviour that
    exists rather than describing one that does not.
    """

    def _failure_log(self, adapter: _CannedAdapter, caplog) -> list[str]:  # noqa: ANN001
        with caplog.at_level(logging.DEBUG, logger=azure_discovery.logger.name):
            verdict = _run(adapter)
        assert verdict is False
        return [r.getMessage() for r in caplog.records]

    def test_a_403_takes_the_failure_path_and_is_logged(self, caplog):  # noqa: ANN001
        adapter = _CannedAdapter(403, json.dumps({"error": {"code": "AuthorizationFailed"}}))

        messages = self._failure_log(adapter, caplog)

        assert any("Diagnostic settings query failed" in m for m in messages), (
            "a denied read passed through the success path; `raise_for_status()` "
            f"is not doing its job. Logged: {messages}"
        )

    def test_a_404_takes_the_failure_path_and_is_logged(self, caplog):  # noqa: ANN001
        adapter = _CannedAdapter(404, json.dumps({"error": {"code": "NotFound"}}))

        messages = self._failure_log(adapter, caplog)

        assert any("Diagnostic settings query failed" in m for m in messages), messages

    def test_a_200_empty_collection_does_not_take_the_failure_path(self, caplog):  # noqa: ANN001
        """The other half of the same assertion: a real clean read is not logged.

        Without this, a `raise_for_status()` that fired on every response would
        satisfy the two tests above.
        """
        messages = self._failure_log(_CannedAdapter(200, _collection()), caplog)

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

    def test_a_200_that_is_not_json_reports_false(self):
        adapter = _CannedAdapter(200, "<html>a proxy sign-in page</html>", "text/html")

        assert _run(adapter) is False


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
                _discovery()._has_la_diagnostic("sub-1", RESOURCE_ID)

    def test_a_missing_sdk_is_not_swallowed_into_false(self):
        """ImportError must reach _run_observability_scan, not become `False`."""
        with patch.dict("sys.modules", {"azure.mgmt.resource.resources": None}):
            with pytest.raises(ImportError):
                _discovery()._has_la_diagnostic("sub-1", RESOURCE_ID)
