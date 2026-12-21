"""Render-time redaction of provider text in rows stored before CORE #312 (CORE #319).

A discovery run before CORE #312 could store raw AWS / Azure error text (account
and subscription ids, ARNs, request ids, resource paths) in a blocked
subscription finding's description. The stored rows are not migrated, so every
report and export renders such a finding as fixed text instead: the encyclopedia
(``normalize_finding`` → ``_domain_section.j2``), the technical report
(``technical_report.j2``) and the Obsidian vault. Normal findings and blocked
findings written since CORE #316 render unchanged.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from datetime import UTC, datetime
from pathlib import Path

import pytest

from cna.core.findings_schema import Finding, FindingsReport
from cna.modules.network.discovery.provider_errors import (
    ACCESS_DENIED,
    AUTH_FAILED,
    BLOCKED_FINDING_CAUSES,
    BLOCKED_FINDING_DESCRIPTION,
    BLOCKED_FINDING_LEGACY_DESCRIPTION,
    BLOCKED_FINDING_MISSING_REASON,
    BLOCKED_FINDING_PROMPT_DESCRIPTION,
    BLOCKED_FINDING_TITLE_PREFIX,
    BLOCKED_FINDING_UNKNOWN_REASON,
    OTHER,
    THROTTLED,
    display_safe_finding_description,
    format_block_reason,
)
from cna.report_engine.encyclopedia_report import (
    EDITION_EXPANDED,
    EncyclopediaReportRenderer,
    normalize_finding,
)
from cna.report_engine.executive_report import ExecutiveReportRenderer
from cna.report_engine.finding_display import register_finding_display
from cna.report_engine.html_preview import HtmlPreviewRenderer
from cna.report_engine.obsidian_vault import ObsidianVaultRenderer
from cna.report_engine.presentation_deck import PresentationDeckBuilder
from cna.report_engine.technical_report import TechnicalReportRenderer

_REPO_ROOT = Path(__file__).resolve().parents[2]
_API_MAIN = _REPO_ROOT / "apps" / "cna-api" / "main.py"
_TEMPLATES_DIR = _REPO_ROOT / "cna" / "report_engine" / "templates"
# Shared with apps/cna-web/lib/render-redaction.test.ts (CORE #319 review L2).
_DESCRIPTION_VECTORS = _REPO_ROOT / "tests" / "fixtures" / "blocked_finding_descriptions.json"

SENTINELS = (
    "arn:aws:iam::999988887777:role/Leak319",
    "RequestId: 5e1f-SENTINEL-319",
    "/subscriptions/0000-sentinel-319/resourceGroups/RG-SECRET-319",
)
RAW_PROVIDER_TEXT = "The client 'spn-319' does not have permission on " + " ".join(SENTINELS)
SENTINEL_MARKERS = (*SENTINELS, "SENTINEL-319", "RG-SECRET-319", "999988887777", "spn-319")
BLOCKED_TITLE = f"{BLOCKED_FINDING_TITLE_PREFIX} 'Prod'"
# The template apps/cna-api wrote before CORE #312, with the raw reason inlined.
LEGACY_DESCRIPTION = (
    "The service principal lacks permissions to discover subscription sub-1. "
    f"Reason: {RAW_PROVIDER_TEXT}. Network topology is unknown for this subscription."
)
GENERIC_DESCRIPTION = BLOCKED_FINDING_PROMPT_DESCRIPTION.format(
    reason=BLOCKED_FINDING_UNKNOWN_REASON
)
NORMAL_TITLE = "[AZ-NET-002] Subnet without NSG"
NORMAL_DESCRIPTION = "Subnet /subscriptions/abc/resourceGroups/rg-app/subnets/web has no NSG."


def _assert_no_sentinel(text: str) -> None:
    for marker in SENTINEL_MARKERS:
        assert marker not in text


# ── display_safe_finding_description ──────────────────────────────────────


class TestDisplaySafeFindingDescription:
    def test_legacy_blocked_description_becomes_fixed_text(self):
        shown = display_safe_finding_description(BLOCKED_TITLE, LEGACY_DESCRIPTION)
        _assert_no_sentinel(shown)
        assert shown == GENERIC_DESCRIPTION

    def test_earlier_categorised_description_keeps_only_its_category(self):
        shown = display_safe_finding_description(
            BLOCKED_TITLE, f"Reason: {THROTTLED}: {RAW_PROVIDER_TEXT}."
        )
        _assert_no_sentinel(shown)
        assert shown == BLOCKED_FINDING_PROMPT_DESCRIPTION.format(reason=THROTTLED)

    def test_current_looking_prefix_with_provider_text_on_another_line_is_rebuilt(self):
        tampered = (
            "Discovery could not read subscription sub-1. Reason category: other. x\n"
            f"{RAW_PROVIDER_TEXT} Network topology is unknown for this subscription."
        )
        shown = display_safe_finding_description(BLOCKED_TITLE, tampered)
        _assert_no_sentinel(shown)
        assert shown == BLOCKED_FINDING_PROMPT_DESCRIPTION.format(reason=OTHER)

    def test_normal_finding_is_unchanged(self):
        assert display_safe_finding_description(NORMAL_TITLE, NORMAL_DESCRIPTION) == (
            NORMAL_DESCRIPTION
        )
        assert display_safe_finding_description(NORMAL_TITLE, None) == ""


@pytest.mark.skipif(
    importlib.util.find_spec("fastapi") is None or importlib.util.find_spec("psycopg2") is None,
    reason="fastapi/psycopg2 not installed",
)
class TestCurrentBlockedFindingRendersUnchanged:
    """What ``apps/cna-api`` writes today must display exactly as written."""

    @pytest.fixture
    def api_main(self, monkeypatch) -> types.ModuleType:
        monkeypatch.setenv("DATABASE_URL", "")
        monkeypatch.delenv("CNA_API_TOKEN", raising=False)
        monkeypatch.delenv("CNA_APPLIANCE_CLOUD", raising=False)
        if str(_REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(_REPO_ROOT))
        name = "cna_api_main_under_test_render_redaction"
        spec = importlib.util.spec_from_file_location(name, _API_MAIN)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module

    @pytest.mark.parametrize("category", [AUTH_FAILED, ACCESS_DENIED, THROTTLED, OTHER])
    def test_current_description_is_shown_unchanged(self, api_main, category):
        sub = {
            "subscription_id": "11111111-2222-3333-4444-555555555555",
            "subscription_name": "Prod",
            "discovery_blocked": True,
            "block_reason": format_block_reason(category, "fixed remediation"),
        }
        (finding,) = api_main._topology_to_findings(sub)
        assert (
            display_safe_finding_description(finding["title"], finding["description"])
            == finding["description"]
        )

    @pytest.mark.parametrize("block_reason", [None, "", RAW_PROVIDER_TEXT])
    def test_fixed_legacy_template_is_shown_unchanged(self, api_main, block_reason):
        sub = {
            "subscription_id": "11111111-2222-3333-4444-555555555555",
            "subscription_name": "Prod",
            "discovery_blocked": True,
            "block_reason": block_reason,
        }
        (finding,) = api_main._topology_to_findings(sub)
        _assert_no_sentinel(finding["description"])
        assert (
            display_safe_finding_description(finding["title"], finding["description"])
            == finding["description"]
        )


# ── Exact current-format check, shared with the web tier (review L2) ──────


class TestBlockedDescriptionVectors:
    """A description shows as is only when it is exactly one the API writes."""

    vectors = json.loads(_DESCRIPTION_VECTORS.read_text(encoding="utf-8"))

    def test_vectors_match_the_backend_constants(self):
        assert self.vectors["template"] == BLOCKED_FINDING_DESCRIPTION
        assert self.vectors["causes"] == BLOCKED_FINDING_CAUSES
        assert self.vectors["legacy_template"] == BLOCKED_FINDING_LEGACY_DESCRIPTION
        assert self.vectors["legacy_reasons"] == [
            BLOCKED_FINDING_MISSING_REASON,
            BLOCKED_FINDING_UNKNOWN_REASON,
        ]

    @pytest.mark.parametrize("description", vectors["accepted"])
    def test_accepted_description_is_shown_unchanged(self, description):
        assert display_safe_finding_description(BLOCKED_TITLE, description) == description

    @pytest.mark.parametrize("description", vectors["rejected"])
    def test_rejected_description_is_rebuilt(self, description):
        shown = display_safe_finding_description(BLOCKED_TITLE, description)
        assert shown != description
        _assert_no_sentinel(shown)


# ── Encyclopedia (normalize_finding → _domain_section.j2) ─────────────────


def _legacy_row() -> dict:
    """A Prisma-shaped blocked finding stored by a run before CORE #312."""
    return {
        "title": BLOCKED_TITLE,
        "severity": "high",
        "category": "Access Control",
        "description": LEGACY_DESCRIPTION,
        "recommendation": "Grant the Reader role.",
    }


def _normal_row() -> dict:
    return {
        "title": NORMAL_TITLE,
        "severity": "high",
        "category": "Network Segmentation",
        "description": NORMAL_DESCRIPTION,
        "resourceType": "Microsoft.Network/virtualNetworks/subnets",
    }


class TestEncyclopedia:
    def test_normalized_legacy_row_carries_no_provider_text(self):
        normalized = normalize_finding(_legacy_row())
        assert normalized["description"] == GENERIC_DESCRIPTION
        assert normalized["fact"] == GENERIC_DESCRIPTION

    def test_rendered_html_carries_no_provider_text(self):
        html = EncyclopediaReportRenderer(edition=EDITION_EXPANDED).render_html(
            [_legacy_row(), _normal_row()]
        )
        _assert_no_sentinel(html)
        assert GENERIC_DESCRIPTION in html
        # The normal finding still renders its own description (and fact).
        assert NORMAL_DESCRIPTION in html


# ── Technical report (technical_report.j2) and Obsidian vault ─────────────


def _finding(title: str, description: str, rule_id: str) -> Finding:
    return Finding(
        id=f"F-{rule_id}",
        rule_id=rule_id,
        severity="high",
        platform="azure",
        region="eastus",
        category="Access Control",
        title=title,
        description=description,
        resource_id="sub-1",
        resource_type="Microsoft.Resources/subscriptions",
        account_id="sub-1",
        observed_state=description,
    )


def _report() -> FindingsReport:
    findings = [
        _finding(BLOCKED_TITLE, LEGACY_DESCRIPTION, "AZ-DISC-001"),
        _finding(NORMAL_TITLE, NORMAL_DESCRIPTION, "AZ-NET-002"),
    ]
    return FindingsReport(
        engagement_id="eng-319",
        findings=findings,
        total_count=len(findings),
        critical_count=0,
        high_count=len(findings),
        medium_count=0,
        low_count=0,
        review_complete=True,
        generated_at=datetime.now(UTC).isoformat(),
    )


class TestTechnicalReport:
    def test_rendered_html_carries_no_provider_text(self, tmp_path):
        out = TechnicalReportRenderer().render(_report(), tmp_path / "technical.html")
        html = out.read_text(encoding="utf-8")
        _assert_no_sentinel(html)
        assert GENERIC_DESCRIPTION in html
        assert NORMAL_DESCRIPTION in html


class TestObsidianVault:
    def test_exported_notes_carry_no_provider_text(self, tmp_path):
        zip_path = tmp_path / "eng_vault.zip"
        ObsidianVaultRenderer().render(report=_report(), output_path=zip_path)
        notes = {
            p.name: p.read_text(encoding="utf-8") for p in zip_path.with_suffix("").rglob("*.md")
        }
        for text in notes.values():
            _assert_no_sentinel(text)
        assert any(GENERIC_DESCRIPTION in text for text in notes.values())
        assert any(NORMAL_DESCRIPTION in text for text in notes.values())


# ── Executive report, HTML preview, finding partial and PPTX deck (review L1) ─


class TestOtherReportSinks:
    """Every renderer of observed_state.fact shows it through finding_display."""

    def test_executive_report_carries_no_provider_text(self, tmp_path):
        out = ExecutiveReportRenderer().render(_report(), tmp_path / "executive.html")
        html = out.read_text(encoding="utf-8")
        _assert_no_sentinel(html)
        assert GENERIC_DESCRIPTION in html
        assert NORMAL_DESCRIPTION in html

    def test_html_preview_carries_no_provider_text(self, tmp_path):
        out = HtmlPreviewRenderer().render(_report(), tmp_path / "preview.html")
        html = out.read_text(encoding="utf-8")
        _assert_no_sentinel(html)
        assert GENERIC_DESCRIPTION in html
        assert NORMAL_DESCRIPTION in html

    def test_finding_detail_partial_carries_no_provider_text(self):
        from jinja2 import Environment, FileSystemLoader, select_autoescape

        env = Environment(
            loader=FileSystemLoader(str(_TEMPLATES_DIR)), autoescape=select_autoescape(["html"])
        )
        register_finding_display(env)
        finding_card = env.get_template("finding_detail.j2").module.finding_card
        legacy, normal = _report().findings
        shown = str(finding_card(legacy))
        _assert_no_sentinel(shown)
        assert GENERIC_DESCRIPTION in shown
        assert NORMAL_DESCRIPTION in str(finding_card(normal))

    def test_presentation_deck_carries_no_provider_text(self, tmp_path):
        pptx = pytest.importorskip("pptx")
        out = PresentationDeckBuilder().build(_report(), tmp_path / "deck.pptx")
        texts = [
            shape.text_frame.text
            for slide in pptx.Presentation(str(out)).slides
            for shape in slide.shapes
            if shape.has_text_frame
        ]
        deck = "\n".join(texts)
        _assert_no_sentinel(deck)
        assert GENERIC_DESCRIPTION in deck
        assert NORMAL_DESCRIPTION in deck
