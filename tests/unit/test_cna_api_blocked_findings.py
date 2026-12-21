"""Blocked-subscription findings carry no stored reason text (CORE #312, PR #316).

``apps/cna-api`` turns a blocked subscription into a persisted finding, and the
chat agent and the web report prompts send finding descriptions to a model.
The description and recommendation are built from fixed text keyed by the
stored reason's category; free text a run before CORE #312 stored, and the text
after a category, never reach them.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

from cna.ai_engine.chat_agent import build_grounding_context
from cna.modules.network.discovery.azure_discovery import AZURE_BLOCK_REMEDIATION
from cna.modules.network.discovery.azure_permissions import discovery_blocked_recommendation
from cna.modules.network.discovery.provider_errors import (
    ACCESS_DENIED,
    AUTH_FAILED,
    OTHER,
    THROTTLED,
    format_block_reason,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_API_MAIN = _REPO_ROOT / "apps" / "cna-api" / "main.py"
SENTINEL = "SENTINEL-312 /subscriptions/0000-sentinel correlation 0f0e-sentinel"
SENTINEL_MARKER = "SENTINEL-312"

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("fastapi") is None or importlib.util.find_spec("psycopg2") is None,
    reason="fastapi/psycopg2 not installed",
)


@pytest.fixture
def api_main(monkeypatch) -> types.ModuleType:
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.delenv("CNA_API_TOKEN", raising=False)
    monkeypatch.delenv("CNA_APPLIANCE_CLOUD", raising=False)
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    name = "cna_api_main_under_test_blocked_findings"
    spec = importlib.util.spec_from_file_location(name, _API_MAIN)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _blocked(reason: str | None) -> dict:
    sub = {"subscription_id": "sub-1", "subscription_name": "Prod", "discovery_blocked": True}
    if reason is not None:
        sub["block_reason"] = reason
    return sub


def _finding(api_main, reason: str | None) -> dict:
    (finding,) = api_main._topology_to_findings(_blocked(reason))
    return finding


class TestBlockedFinding:
    @pytest.mark.parametrize(
        ("category", "recommendation"),
        [
            (AUTH_FAILED, AZURE_BLOCK_REMEDIATION[AUTH_FAILED]),
            (ACCESS_DENIED, discovery_blocked_recommendation()),
            (THROTTLED, AZURE_BLOCK_REMEDIATION[THROTTLED]),
            (OTHER, AZURE_BLOCK_REMEDIATION[OTHER]),
        ],
    )
    def test_text_follows_the_category_not_the_stored_suffix(
        self, api_main, category, recommendation
    ):
        finding = _finding(api_main, format_block_reason(category, SENTINEL))

        assert SENTINEL_MARKER not in finding["description"]
        assert f"Reason category: {category}." in finding["description"]
        assert finding["recommendation"] == recommendation

    def test_throttled_says_re_run_later_not_grant_reader(self, api_main):
        finding = _finding(api_main, format_block_reason(THROTTLED, "x"))
        assert "Re-run discovery later" in finding["recommendation"]
        assert "lacks permissions" not in finding["description"]

    def test_legacy_free_text_keeps_the_current_wording_without_the_text(self, api_main):
        finding = _finding(api_main, SENTINEL)

        assert SENTINEL_MARKER not in finding["description"]
        assert finding["description"].startswith(
            "The service principal lacks permissions to discover subscription sub-1."
        )
        assert finding["recommendation"] == discovery_blocked_recommendation()

    def test_missing_reason_keeps_the_default(self, api_main):
        finding = _finding(api_main, None)
        assert "Reason: insufficient permissions." in finding["description"]


class TestChatGrounding:
    def test_blocked_finding_description_is_redacted(self):
        context = build_grounding_context(
            engagement_id="e-1",
            findings=[
                {
                    "id": "f1",
                    "title": "Discovery blocked for subscription 'Prod'",
                    "severity": "HIGH",
                    "category": "Access Control",
                    "description": (
                        "The service principal lacks permissions to discover subscription "
                        f"sub-1. Reason: {SENTINEL}. Network topology is unknown."
                    ),
                }
            ],
        )
        (grounded,) = context.findings
        assert SENTINEL_MARKER not in grounded.description
        assert "see the discovery logs" in grounded.description
