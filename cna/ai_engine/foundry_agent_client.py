"""Foundry Agent client — recommendation enrichment via Microsoft Foundry Agent Service.

Routes a finding to a **portal-configured** Foundry agent that has MCP tools (Azure MCP,
AWS MCP, Microsoft Learn, optionally web search) and answer-style *instructions* attached.
The agent reasons over the finding, calls the MCP tools server-side, and returns a strict
JSON array of vendor recommendations, which this client parses into
``FindingRecommendation`` objects.

This is an alternative transport to ``cna.ai_engine.mcp_client.MCPRouter`` — the agent +
its tools + its instructions all live in the Foundry portal; CNA only references the agent
by name.

**Surface: azure-ai-projects 2.x (board CORE #228).** The 1.x transport — a thread, a
user message, a polled run, then a scan of the thread's messages — is "Agents (classic)"
and is retired. 2.x replaced it with the OpenAI Responses protocol: one
``responses.create`` call on the OpenAI client that ``AIProjectClient.get_openai_client()``
returns, with the agent named in ``extra_body["agent_reference"]``. There is no thread to
create, nothing to poll and nothing to clean up, so the whole transport is one call.
Sources read 2026-12-12:
https://learn.microsoft.com/azure/foundry/agents/how-to/migrate ("Migrate runs to
responses", "Migrate to the new agents developer experience") and
https://learn.microsoft.com/azure/foundry/agents/how-to/migrate-hosted-agent-preview
(hosted agents are GA from azure-ai-projects 2.3.0; no preview header, no preview opt-in).

Config (env):
  FOUNDRY_PROJECT_ENDPOINT          — the Foundry project endpoint
  FOUNDRY_RECOMMENDATION_AGENT_NAME — the portal-created agent **name**

``FOUNDRY_RECOMMENDATION_AGENT_ID`` is still read, as a deprecated alias, so an appliance
that has not yet been updated keeps working if it already holds a name. 2.x has no lookup
that accepts an ``asst_...`` id, so a value still shaped like one is rejected with a
message that says what to put there instead — rejecting is the only honest option, because
sending an id where the service expects a name would fail server-side with something far
less legible.

Auth: ``DefaultAzureCredential`` (managed identity in Azure — the same identity the rest
of the AI path uses). ``get_openai_client()`` wraps that credential in a bearer-token
provider for the ``https://ai.azure.com/.default`` scope. The identity needs the
**Cognitive Services User** role on the Foundry account (Microsoft documents "Azure AI
User", renamed "Foundry User", for the agents API, but that role does not exist in this
tenant; Cognitive Services User's Microsoft.CognitiveServices/* data actions are a
superset that covers it — see the workload main.tf RBAC block).

Resilience: every failure path (unconfigured, SDK missing, response not completed,
unparseable output) raises ``FoundryAgentError`` so ``RecommendationEngine`` falls back to
``MCPRouter`` and then the curated offline library. The agent is never allowed to block
enrichment.
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any

from cna.core.findings_schema import FindingRecommendation

logger = logging.getLogger("cna.foundry_agent")

# Scope of a single enrichment run. Foundry MCP tool-calling can take a while; keep it
# bounded so a slow agent does not stall the whole report. Passed straight to the OpenAI
# client's per-request `timeout`.
_RUN_TIMEOUT_SECONDS = 90

# The agent name env var, and the pre-#228 spelling kept as a deprecated alias.
_AGENT_NAME_VAR = "FOUNDRY_RECOMMENDATION_AGENT_NAME"
_AGENT_NAME_LEGACY_VAR = "FOUNDRY_RECOMMENDATION_AGENT_ID"

# Shape of a classic Agents id. Matching it means the value is an id, not a name.
_CLASSIC_AGENT_ID = re.compile(r"^(asst|agent)_[A-Za-z0-9]+$")


class FoundryAgentError(Exception):
    """Raised on any agent transport/parse failure so the caller can fall back."""


def _clean(value: str | None) -> str:
    """Mirror chat_agent._clean(): trim, treat 'none' as unset."""
    trimmed = (value or "").strip()
    return "" if trimmed.lower() == "none" else trimmed


def _agent_name_from_env() -> str:
    """The configured agent name, preferring the current var over the legacy one."""
    return _clean(os.environ.get(_AGENT_NAME_VAR)) or _clean(os.environ.get(_AGENT_NAME_LEGACY_VAR))


def agent_configured() -> bool:
    """Whether both the project endpoint and the agent name are set."""
    return bool(_clean(os.environ.get("FOUNDRY_PROJECT_ENDPOINT")) and _agent_name_from_env())


class FoundryAgentClient:
    """Calls a portal-configured Foundry recommendation agent for one finding at a time.

    Mirrors the ``get_recommendations`` contract of the MCP clients so it is a drop-in
    transport for ``RecommendationEngine``.
    """

    def __init__(self, endpoint: str | None = None, agent_name: str | None = None):
        self._endpoint = _clean(
            endpoint if endpoint is not None else os.environ.get("FOUNDRY_PROJECT_ENDPOINT")
        )
        self._agent_name = _clean(agent_name) if agent_name is not None else _agent_name_from_env()

    # ------------------------------------------------------------------ public

    def get_recommendations(
        self,
        cloud: str,
        rule_id: str,
        resource_type: str,
        finding_title: str,
    ) -> list[FindingRecommendation]:
        """Ask the Foundry agent for recommendations for one finding.

        Raises ``FoundryAgentError`` on any failure so the caller can fall back.
        """
        if not (self._endpoint and self._agent_name):
            raise FoundryAgentError(
                "Foundry agent is not configured (endpoint/agent name missing)."
            )
        if _CLASSIC_AGENT_ID.match(self._agent_name):
            raise FoundryAgentError(
                f"{_AGENT_NAME_VAR} holds what looks like a classic Agents id "
                f"({self._agent_name!r}). azure-ai-projects 2.x addresses an agent by "
                "name only; set the agent's name as shown in the Foundry portal."
            )
        prompt = self._build_prompt(cloud, rule_id, resource_type, finding_title)
        text = self._run(prompt)
        return self._parse(text)

    # ----------------------------------------------------------------- prompt

    @staticmethod
    def _build_prompt(cloud: str, rule_id: str, resource_type: str, finding_title: str) -> str:
        """Compact per-finding instruction. The agent's portal *instructions* own the
        persona, tool-use policy, and output contract; this only supplies the finding and
        restates the required shape as a guardrail."""
        return (
            "Provide vendor remediation recommendations for this cloud network finding.\n"
            f"- cloud: {cloud}\n"
            f"- rule_id: {rule_id}\n"
            f"- resource_type: {resource_type}\n"
            f"- finding_title: {finding_title}\n\n"
            "Use your attached tools to ground the guidance in authoritative sources. "
            "Return ONLY a JSON array (no prose, no code fences) of objects with the keys "
            '"source", "text", and "reference_url". Use a real, verifiable reference_url '
            "or an empty string — never invent one."
        )

    # ---------------------------------------------------------------- transport

    def _run(self, prompt: str) -> str:
        """Run the agent once and return the response's assistant text.

        Imports the SDK lazily (the rest of the platform does the same for
        azure.identity) so environments without azure-ai-projects degrade to fallback.

        No model id is passed: a prompt agent's model is part of its portal-side
        definition, so naming one here would override server-side configuration from a
        call site, which this repository forbids.
        """
        try:
            from azure.ai.projects import AIProjectClient
            from azure.identity import DefaultAzureCredential
        except ImportError as e:  # SDK not installed in this image
            raise FoundryAgentError(f"azure-ai-projects not available: {e}") from e

        try:
            project = AIProjectClient(endpoint=self._endpoint, credential=DefaultAzureCredential())
            # One OpenAI-protocol client per run, bound to the project endpoint. The
            # agent is named per request rather than per client: `get_openai_client(
            # agent_name=...)` targets a *hosted* agent's own endpoint, which a
            # portal-configured prompt agent does not have.
            #
            # The suppression below is narrow and deliberate, not a silenced real
            # failure, and it is the same upstream packaging defect the 1.x call site
            # carried — azure-ai-projects 2.x did not fix it. `__init__.py` imports
            # `from ._patch import *` only under `if TYPE_CHECKING:`, then rebinds the
            # name unconditionally with a plain `from ._client import AIProjectClient`,
            # and only re-exports the patched subclass at runtime through a
            # second `from ._patch import *` whose `__all__` is assembled by
            # `__all__.extend([...])`. A checker therefore resolves the *generated*
            # class, which has no `get_openai_client`; `_patch.pyi` declares it, but on
            # the subclass the star re-export hides. Verified 2026-12-12 against the
            # installed 2.10.0 and the locked 2.12.0: `AIProjectClient.__mro__[0]` is
            # `azure.ai.projects._patch.AIProjectClient` and the method is present and
            # callable on an instance. That it really exists is asserted against the
            # installed distribution by tests/unit/test_sdk_surface_contract.py, so
            # this suppression cannot hide a genuine break.
            openai_client = project.get_openai_client()  # ty: ignore[unresolved-attribute]
            response = openai_client.responses.create(
                input=prompt,
                extra_body={
                    "agent_reference": {"name": self._agent_name, "type": "agent_reference"}
                },
                timeout=_RUN_TIMEOUT_SECONDS,
            )
            status = str(getattr(response, "status", "") or "completed").lower()
            if status != "completed":
                raise FoundryAgentError(
                    f"agent response status={status} error={getattr(response, 'error', None)}"
                )
            text = self._response_text(response)
            if not text:
                raise FoundryAgentError("agent response completed but produced no assistant text.")
            return text
        except FoundryAgentError:
            raise
        except Exception as e:  # network, auth, SDK shape, etc.
            raise FoundryAgentError(f"Foundry agent run failed: {e}") from e

    @staticmethod
    def _response_text(response: Any) -> str:
        """Extract the assistant text from a Responses API result, tolerant of shape.

        ``output_text`` is the SDK's own convenience aggregation and is what the
        migration guide prints; the walk over ``output`` below is the documented
        structure it is built from, kept as a fallback so a future SDK that drops the
        convenience property does not take the transport down with it.
        """
        aggregated = getattr(response, "output_text", None)
        if isinstance(aggregated, str) and aggregated.strip():
            return aggregated

        chunks: list[str] = []
        for item in getattr(response, "output", None) or []:
            if getattr(item, "type", None) != "message":
                continue
            for block in getattr(item, "content", None) or []:
                text = getattr(block, "text", None)
                if isinstance(text, str) and text.strip():
                    chunks.append(text)
        return "\n".join(chunks)

    # ------------------------------------------------------------------- parse

    @staticmethod
    def _parse(text: str) -> list[FindingRecommendation]:
        """Parse the agent's JSON array into FindingRecommendation objects.

        Tolerates a ```json code fence and surrounding whitespace. Raises
        ``FoundryAgentError`` on anything that is not a usable, non-empty list so the
        caller falls back rather than publishing junk.
        """
        cleaned = text.strip()
        # Strip a leading/trailing markdown code fence if the model added one.
        fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", cleaned, re.DOTALL)
        if fence:
            cleaned = fence.group(1).strip()
        try:
            data = json.loads(cleaned)
        except (json.JSONDecodeError, ValueError) as e:
            raise FoundryAgentError(f"agent output was not valid JSON: {e}") from e

        if not isinstance(data, list):
            raise FoundryAgentError("agent output JSON was not a list of recommendations.")

        recs: list[FindingRecommendation] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            txt = str(item.get("text") or "").strip()
            if not txt:
                continue
            recs.append(
                FindingRecommendation(
                    source=str(item.get("source") or "Azure AI Foundry agent").strip(),
                    text=txt,
                    reference_url=str(item.get("reference_url") or "").strip(),
                )
            )
        if not recs:
            raise FoundryAgentError("agent returned no usable recommendations.")
        return recs


__all__ = ["FoundryAgentClient", "FoundryAgentError", "agent_configured"]
