import { describe, expect, it } from "vitest";

import {
  BLOCKED_BANNER_ADVICE,
  BLOCKED_FINDING_UNKNOWN_REASON,
  blockedBannerAdvice,
  blockedFindingPromptDescription,
  promptSafeFindingDescription,
} from "./discovery-block";
import { COMPREHENSIVE_SECTIONS, type ReportFinding } from "./report-sections";

// CORE #312: blocked-subscription findings and the inventory banner.
const LEAKED = "AuthorizationFailed: client 'SENTINEL-312' on /subscriptions/0000-sentinel";
const BLOCKED_TITLE = "Discovery blocked for subscription 'Prod'";
const LEGACY_DESCRIPTION = `The service principal lacks permissions to discover subscription sub-1. Reason: ${LEAKED}. Network topology is unknown for this subscription.`;

describe("promptSafeFindingDescription", () => {
  it("replaces free text stored by a run before CORE #312", () => {
    const safe = promptSafeFindingDescription(BLOCKED_TITLE, LEGACY_DESCRIPTION);
    expect(safe).not.toContain("SENTINEL-312");
    expect(safe).toBe(blockedFindingPromptDescription(BLOCKED_FINDING_UNKNOWN_REASON));
  });

  it("keeps only the category of an earlier categorised reason", () => {
    const safe = promptSafeFindingDescription(BLOCKED_TITLE, `… Reason: other: ${LEAKED}. Network topology is unknown.`);
    expect(safe).toBe(blockedFindingPromptDescription("other"));
  });

  it("keeps only the category of a current description", () => {
    const description =
      "Discovery could not read subscription sub-1. Reason category: throttled. Azure Resource Manager throttled discovery. Network topology is unknown for this subscription.";
    expect(promptSafeFindingDescription(BLOCKED_TITLE, description)).toBe(blockedFindingPromptDescription("throttled"));
  });

  it("leaves other findings unchanged", () => {
    expect(promptSafeFindingDescription("NSG allows RDP from Internet", "Port 3389 open")).toBe("Port 3389 open");
  });
});

describe("comprehensive report sections", () => {
  it("never slice the stored description of a blocked finding into a prompt", () => {
    const finding: ReportFinding = {
      id: "f1",
      title: BLOCKED_TITLE,
      severity: "HIGH",
      category: "Access Control",
      description: LEGACY_DESCRIPTION,
      recommendation: null,
    };
    const slices = COMPREHENSIVE_SECTIONS.map((s) =>
      s.slice({ clientOrg: "Org", engagementName: "Eng", findings: [finding] }),
    ).join("\n");
    expect(slices).toContain(blockedFindingPromptDescription(BLOCKED_FINDING_UNKNOWN_REASON));
    expect(slices).not.toContain("SENTINEL-312");
  });

  it("extracts compliance frameworks from the prompt-safe description only", () => {
    const compliance = COMPREHENSIVE_SECTIONS.find((s) => s.id === "compliance");
    const legacy: ReportFinding = {
      id: "f1",
      title: BLOCKED_TITLE,
      severity: "HIGH",
      category: "Access Control",
      description: `… Reason: ${LEAKED} under CIS Azure 31.2. Network topology is unknown.`,
      recommendation: null,
    };
    const ordinary: ReportFinding = {
      id: "f2",
      title: "NSG allows RDP from Internet",
      severity: "HIGH",
      category: "Network Security",
      description: "Violates NIST SP 800-53 AC-17.",
      recommendation: null,
    };
    const slice = compliance?.slice({ clientOrg: "Org", engagementName: "Eng", findings: [legacy, ordinary] }) ?? "";
    expect(slice).not.toContain("CIS Azure 31.2");
    expect(slice).toContain("frameworks: NIST SP 800-53 AC-17");
  });
});

describe("blockedBannerAdvice", () => {
  it("keeps the Reader-role banner for access_denied and for legacy free text", () => {
    expect(blockedBannerAdvice(["access_denied: Grant the Reader role."])).toBeNull();
    expect(blockedBannerAdvice([LEAKED, null])).toBeNull();
  });

  it("advises a later re-run when ARM throttled discovery", () => {
    expect(blockedBannerAdvice(["throttled: Re-run discovery later."])).toBe(BLOCKED_BANNER_ADVICE.throttled);
  });

  it("advises fixing the credential, including DefaultAzureCredential and managed identity", () => {
    const advice = blockedBannerAdvice(["throttled: x", "auth_failed: y", "access_denied: z"]);
    expect(advice).toBe(BLOCKED_BANNER_ADVICE.auth_failed);
    expect(advice).toMatch(/DefaultAzureCredential/);
    expect(advice).toMatch(/managed identity/);
  });

  it("points at the logs for an unexpected error", () => {
    expect(blockedBannerAdvice(["other: x"])).toMatch(/discovery logs/);
  });

  it("reads only the leading category, not one named later in the reason", () => {
    expect(blockedBannerAdvice(["throttled: Affected collectors: vnets: access_denied."])).toBe(
      BLOCKED_BANNER_ADVICE.throttled,
    );
  });
});
