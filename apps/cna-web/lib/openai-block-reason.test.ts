import { beforeEach, describe, expect, it, vi } from "vitest";

const { generateAiCompletion } = vi.hoisted(() => ({ generateAiCompletion: vi.fn() }));
vi.mock("@/lib/ai-engine", () => ({ generateAiCompletion }));

import { blockedFindingPromptDescription, BLOCKED_FINDING_UNKNOWN_REASON } from "./discovery-block";
import { generateDeliverableContent, LEGACY_BLOCK_REASON_PLACEHOLDER, promptSafeBlockReason, summarizeTopology } from "./openai";
import { buildSectionMessages } from "./report-prompts";
import { buildEnvironmentSnapshot, COMPREHENSIVE_SECTIONS, type SectionInput } from "./report-sections";

// CORE #312: no stored block_reason text — free text from earlier runs, or the
// suffix after a category — may reach the model prompt.
const LEAKED = "AuthorizationFailed: client 'SENTINEL-312' on /subscriptions/0000-sentinel";

function blockedTopology(blockReason: string | null): string {
  return JSON.stringify({
    subscriptions: [
      { subscription_id: "sub-1", subscription_name: "Prod", discovery_blocked: true, block_reason: blockReason },
    ],
  });
}

describe("block_reason in the model prompt", () => {
  it("replaces a legacy free-text reason with a generic marker", () => {
    const prompt = summarizeTopology(blockedTopology(LEAKED));
    expect(prompt).not.toContain("SENTINEL-312");
    expect(prompt).toContain(`[BLOCKED: ${LEGACY_BLOCK_REASON_PLACEHOLDER}]`);
  });

  it("sends only the category of a categorised reason", () => {
    const reason = "access_denied: Grant the service principal the Reader role on this subscription, then re-run discovery.";
    expect(summarizeTopology(blockedTopology(reason))).toContain("[BLOCKED: access_denied]");
  });

  it("never forwards the text after a matching category", () => {
    const prompt = summarizeTopology(blockedTopology(`other: ${LEAKED}`));
    expect(prompt).not.toContain("SENTINEL-312");
    expect(prompt).toContain("[BLOCKED: other]");
  });

  it("keeps the default for a missing reason", () => {
    expect(summarizeTopology(blockedTopology(null))).toContain("[BLOCKED: insufficient permissions]");
  });

  it.each(["access_denied", "opt_in_required", "throttled", "auth_failed", "other"])(
    "reduces the %s category to its name",
    (category) => {
      expect(promptSafeBlockReason(`${category}: ${LEAKED}`)).toBe(category);
    },
  );
});

describe("blocked-subscription findings in the deliverable prompt", () => {
  beforeEach(() => {
    generateAiCompletion.mockReset().mockResolvedValue("# Report");
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("offline")));
  });

  it("redacts the stored description of a blocked finding from an earlier run", async () => {
    await generateDeliverableContent({
      type: "EXECUTIVE_SUMMARY",
      title: "Exec",
      clientOrg: "Org",
      engagementName: "Eng",
      findings: [
        {
          id: "f1",
          title: "Discovery blocked for subscription 'Prod'",
          severity: "HIGH",
          category: "Access Control",
          description: `The service principal lacks permissions to discover subscription sub-1. Reason: ${LEAKED}. Network topology is unknown for this subscription.`,
          recommendation: null,
          aiGenerated: false,
        },
      ],
    });
    const prompt = JSON.stringify(generateAiCompletion.mock.calls[0][0]);
    expect(prompt).not.toContain("SENTINEL-312");
    expect(prompt).toContain(blockedFindingPromptDescription(BLOCKED_FINDING_UNKNOWN_REASON));
  });
});

// The whole composed prompt of every comprehensive-report section, as
// report-orchestrator builds it: environment snapshot, topology summary and the
// section slice, including what the section regexes extract from descriptions.
describe("blocked-subscription findings in the composed comprehensive-report prompts", () => {
  // Provider-only text a run before CORE #312 stored: an RBAC message naming a
  // resource group, and a control id the framework matcher would extract.
  const PROVIDER_TEXT =
    "(AuthorizationFailed) client 'SENTINEL-312' cannot read /subscriptions/0000/resourceGroups/RG-SECRET-312 under CIS Azure 31.2";
  const SENTINELS = ["SENTINEL-312", "RG-SECRET-312", "CIS Azure 31.2"];

  it("contain no provider-only text from a legacy blocked finding or block_reason", () => {
    const topologyJson = blockedTopology(PROVIDER_TEXT);
    const input: SectionInput = {
      clientOrg: "Org",
      engagementName: "Eng",
      topologyJson,
      topologySummary: summarizeTopology(topologyJson),
      findings: [
        {
          id: "f1",
          title: "Discovery blocked for subscription 'Prod'",
          severity: "HIGH",
          category: "Access Control",
          description: `The service principal lacks permissions to discover subscription sub-1. Reason: ${PROVIDER_TEXT}. Network topology is unknown for this subscription.`,
          recommendation: null,
        },
      ],
    };
    const meta = { clientOrg: "Org", engagementName: "Eng", title: "Assessment", date: "2026-12-21" };
    const snapshot = buildEnvironmentSnapshot(input);
    const prompts = COMPREHENSIVE_SECTIONS.flatMap((spec) => {
      const slice = spec.slice(input);
      if (!slice) return [];
      const { system, user } = buildSectionMessages(spec, slice, meta, snapshot);
      return [system, user];
    });
    expect(prompts.length).toBeGreaterThan(0);
    const composed = prompts.join("\n");
    for (const sentinel of SENTINELS) expect(composed).not.toContain(sentinel);
  });
});
