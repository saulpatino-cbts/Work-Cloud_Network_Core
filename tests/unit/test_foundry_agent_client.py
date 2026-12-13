"""Unit tests for the Foundry recommendation agent client and the
RecommendationEngine fallback chain (agent -> MCP -> offline).

No live Foundry calls — the agent transport is injected/mocked. Covers JSON parsing
tolerance, configuration gating, and that enrichment degrades gracefully.
"""

import pytest

from cna.ai_engine.foundry_agent_client import (
    FoundryAgentClient,
    FoundryAgentError,
    agent_configured,
)
from cna.ai_engine.recommendation_engine import RecommendationEngine
from cna.core.findings_schema import Finding, FindingRecommendation, FindingsReport

# ── _parse tolerance ─────────────────────────────────────────────────────────


def test_parse_plain_json_array():
    recs = FoundryAgentClient._parse(
        '[{"source": "Azure WAF", "text": "Attach an NSG.", "reference_url": "https://x"}]'
    )
    assert len(recs) == 1
    assert recs[0].source == "Azure WAF"
    assert recs[0].text == "Attach an NSG."
    assert recs[0].reference_url == "https://x"


def test_parse_strips_code_fence():
    recs = FoundryAgentClient._parse(
        '```json\n[{"source": "CIS", "text": "Remove 0.0.0.0/0 SSH."}]\n```'
    )
    assert len(recs) == 1
    assert recs[0].reference_url == ""  # missing key -> empty default


def test_parse_skips_items_without_text():
    recs = FoundryAgentClient._parse(
        '[{"source": "x", "text": ""}, {"source": "y", "text": "Keep me."}]'
    )
    assert [r.text for r in recs] == ["Keep me."]


def test_parse_invalid_json_raises():
    with pytest.raises(FoundryAgentError):
        FoundryAgentClient._parse("not json at all")


def test_parse_non_list_raises():
    with pytest.raises(FoundryAgentError):
        FoundryAgentClient._parse('{"source": "x", "text": "y"}')


def test_parse_empty_list_raises():
    with pytest.raises(FoundryAgentError):
        FoundryAgentClient._parse("[]")


# ── configuration gating ─────────────────────────────────────────────────────


def test_agent_configured_requires_both(monkeypatch):
    monkeypatch.delenv("FOUNDRY_PROJECT_ENDPOINT", raising=False)
    monkeypatch.delenv("FOUNDRY_RECOMMENDATION_AGENT_NAME", raising=False)
    monkeypatch.delenv("FOUNDRY_RECOMMENDATION_AGENT_ID", raising=False)
    assert agent_configured() is False
    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", "https://proj.example")
    assert agent_configured() is False  # agent name still missing
    monkeypatch.setenv("FOUNDRY_RECOMMENDATION_AGENT_NAME", "cna-recommendations")
    assert agent_configured() is True
    # "none" sentinel is treated as unset
    monkeypatch.setenv("FOUNDRY_RECOMMENDATION_AGENT_NAME", "none")
    assert agent_configured() is False


def test_legacy_agent_id_var_is_still_read(monkeypatch):
    """The pre-CORE-#228 spelling keeps an un-updated appliance working.

    Both appliances inject `FOUNDRY_RECOMMENDATION_AGENT_ID` today. Dropping it
    outright would turn a core release into a silent enrichment outage on every
    appliance that had not yet been redeployed, because every failure path here
    degrades quietly to MCP.
    """
    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", "https://proj.example")
    monkeypatch.delenv("FOUNDRY_RECOMMENDATION_AGENT_NAME", raising=False)
    monkeypatch.setenv("FOUNDRY_RECOMMENDATION_AGENT_ID", "cna-recommendations")
    assert agent_configured() is True
    assert FoundryAgentClient()._agent_name == "cna-recommendations"

    # The current spelling wins when both are set.
    monkeypatch.setenv("FOUNDRY_RECOMMENDATION_AGENT_NAME", "preferred")
    assert FoundryAgentClient()._agent_name == "preferred"


def test_get_recommendations_unconfigured_raises():
    client = FoundryAgentClient(endpoint="", agent_name="")
    with pytest.raises(FoundryAgentError):
        client.get_recommendations(
            cloud="azure",
            rule_id="AZ-NET-002",
            resource_type="Microsoft.Network/x",
            finding_title="t",
        )


@pytest.mark.parametrize("stale", ["asst_AVKrdr2KJthDnZiJ51nca1jy", "agent_abc123"])
def test_classic_agent_id_is_rejected_with_a_legible_message(stale):
    """2.x addresses an agent by name; an `asst_...` id can never resolve.

    Sending it anyway would fail server-side with something far less readable,
    and the failure would be swallowed into the generic fallback warning.
    """
    client = FoundryAgentClient(endpoint="https://proj.example", agent_name=stale)
    with pytest.raises(FoundryAgentError, match="by name"):
        client.get_recommendations(
            cloud="azure",
            rule_id="AZ-NET-002",
            resource_type="Microsoft.Network/x",
            finding_title="t",
        )


# ── Responses-protocol text extraction ──────────────────────────────────────


class _Block:
    def __init__(self, text):
        self.text = text


class _Item:
    def __init__(self, type_, content):
        self.type = type_
        self.content = content


class _Response:
    def __init__(self, *, output_text=None, output=None, status="completed"):
        if output_text is not None:
            self.output_text = output_text
        self.output = output or []
        self.status = status


def test_response_text_prefers_the_sdk_aggregation():
    response = _Response(output_text="[]", output=[_Item("message", [_Block("ignored")])])
    assert FoundryAgentClient._response_text(response) == "[]"


def test_response_text_walks_output_items_when_aggregation_is_absent():
    """An SDK that drops `output_text` must not take the transport down."""
    response = _Response(
        output=[
            _Item("reasoning", [_Block("skip me")]),
            _Item("message", [_Block("first"), _Block("second")]),
        ]
    )
    assert FoundryAgentClient._response_text(response) == "first\nsecond"


def test_response_text_is_empty_when_there_is_no_message():
    assert FoundryAgentClient._response_text(_Response(output=[])) == ""


# ── transport shape (no live Foundry call) ───────────────────────────────────


class _RecordingOpenAIClient:
    def __init__(self, response):
        self.responses = self
        self.calls: list[dict] = []
        self._response = response

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self._response


class _RecordingProjectClient:
    last: "_RecordingProjectClient | None" = None

    def __init__(self, *, endpoint, credential, response=None):
        self.endpoint = endpoint
        self.credential = credential
        self.openai_client = _RecordingOpenAIClient(response)
        self.openai_kwargs: list[dict] = []
        type(self).last = self

    def get_openai_client(self, **kwargs):
        self.openai_kwargs.append(kwargs)
        return self.openai_client


def _install_fake_sdk(monkeypatch, response):
    """Point the lazily-imported SDK names at recorders.

    `_run` imports `azure.ai.projects` and `azure.identity` inside the function,
    so patching the module attributes is enough and no live client is built.
    """
    import azure.ai.projects as projects_module
    import azure.identity as identity_module

    def factory(*, endpoint, credential):
        return _RecordingProjectClient(endpoint=endpoint, credential=credential, response=response)

    monkeypatch.setattr(projects_module, "AIProjectClient", factory)
    monkeypatch.setattr(identity_module, "DefaultAzureCredential", lambda *a, **k: object())


def test_run_invokes_the_agent_by_name_through_responses(monkeypatch):
    """The whole 2.x transport: one responses.create naming the agent.

    This is the regression guard for board CORE #228. If anyone reintroduces a
    thread, a message and a polled run, there is no `responses.create` to
    record and this fails.
    """
    payload = '[{"source": "Azure WAF", "text": "Attach an NSG.", "reference_url": ""}]'
    _install_fake_sdk(monkeypatch, _Response(output_text=payload))

    client = FoundryAgentClient(endpoint="https://proj.example", agent_name="cna-recs")
    recs = client.get_recommendations(
        cloud="azure",
        rule_id="AZ-NET-002",
        resource_type="Microsoft.Network/virtualNetworks/subnets",
        finding_title="Subnet has no NSG",
    )

    assert [r.text for r in recs] == ["Attach an NSG."]

    project = _RecordingProjectClient.last
    assert project is not None
    assert project.endpoint == "https://proj.example"
    # The prompt agent is named per request, not per client: `agent_name=` on
    # get_openai_client() targets a *hosted* agent's own endpoint instead.
    assert project.openai_kwargs == [{}]

    (call,) = project.openai_client.calls
    assert call["extra_body"] == {
        "agent_reference": {"name": "cna-recs", "type": "agent_reference"}
    }
    assert "AZ-NET-002" in call["input"]
    assert call["timeout"] > 0
    # A prompt agent's model is part of its portal-side definition; naming one
    # at the call site would override server configuration from here.
    assert "model" not in call


def test_run_raises_when_the_response_did_not_complete(monkeypatch):
    _install_fake_sdk(monkeypatch, _Response(output_text="[]", status="incomplete"))
    client = FoundryAgentClient(endpoint="https://proj.example", agent_name="cna-recs")
    with pytest.raises(FoundryAgentError, match="incomplete"):
        client.get_recommendations(cloud="azure", rule_id="r", resource_type="t", finding_title="f")


def test_run_raises_when_the_response_has_no_text(monkeypatch):
    _install_fake_sdk(monkeypatch, _Response(output=[]))
    client = FoundryAgentClient(endpoint="https://proj.example", agent_name="cna-recs")
    with pytest.raises(FoundryAgentError, match="no assistant text"):
        client.get_recommendations(cloud="azure", rule_id="r", resource_type="t", finding_title="f")


# ── RecommendationEngine fallback chain ──────────────────────────────────────


def _report() -> FindingsReport:
    finding = Finding(
        rule_id="AZ-NET-002",
        severity="high",
        title="Subnet has no NSG",
        resource_type="Microsoft.Network/virtualNetworks/subnets",
        observed_state="snet-app has no NSG attached",
    )
    return FindingsReport(
        engagement_id="eng-1",
        findings=[finding],
        total_count=1,
        critical_count=0,
        high_count=1,
        medium_count=0,
        low_count=0,
        generated_at="2026-06-29T00:00:00Z",
    )


class _Stub:
    def __init__(self, *, recs=None, error=None):
        self._recs = recs or []
        self._error = error

    def get_recommendations(self, **_kwargs):
        if self._error is not None:
            raise self._error
        return self._recs


def test_agent_result_wins():
    agent = _Stub(recs=[FindingRecommendation(source="agent", text="do x")])
    router = _Stub(recs=[FindingRecommendation(source="mcp", text="do y")])
    report = RecommendationEngine(router=router, agent_client=agent).enrich(_report())
    assert [r.source for r in report.findings[0].recommendations] == ["agent"]


def test_agent_error_falls_back_to_mcp():
    agent = _Stub(error=FoundryAgentError("run failed"))
    router = _Stub(recs=[FindingRecommendation(source="mcp", text="do y")])
    report = RecommendationEngine(router=router, agent_client=agent).enrich(_report())
    assert [r.source for r in report.findings[0].recommendations] == ["mcp"]


def test_empty_everything_falls_back_to_offline():
    agent = _Stub(recs=[])  # agent yields nothing
    router = _Stub(recs=[])  # MCP yields nothing
    report = RecommendationEngine(router=router, agent_client=agent).enrich(_report())
    recs = report.findings[0].recommendations
    assert len(recs) >= 1
    # AZ-NET-002 has a curated offline entry
    assert any("NSG" in r.text for r in recs)
