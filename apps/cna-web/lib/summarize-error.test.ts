import { existsSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { describe, expect, it } from "vitest";
import { AZURE_DISCOVERY_REQUIRED_ROLE } from "./azure-discovery-permissions";
import {
  CATEGORIZED_REASON_MAX_LEN,
  isCategorizedBlockReason,
  MAX_LEN,
  sanitizeBackendDetail,
  summarizeErrorText,
} from "./summarize-error";

describe("cloud-aware error summaries", () => {
  it("preserves Azure authorization advice and the default for existing callers", () => {
    const reason = JSON.stringify({ error: { message: "AuthorizationFailed: denied\nraw details" } });
    const expected = `Access denied by Azure — grant the service principal ${AZURE_DISCOVERY_REQUIRED_ROLE} on this subscription, then re-run discovery.`;
    expect(summarizeErrorText(reason, "azure")).toBe(expected);
    expect(summarizeErrorText(reason)).toBe(expected);
  });

  it.each(["AccessDenied", "AccessDeniedException", "UnauthorizedOperation", "not authorized to perform"])(
    "shows AWS IAM guidance for %s without displaying the raw response",
    (code) => {
      const reason = JSON.stringify({ detail: `${code}: a denied operation\nraw details` });
      const summary = sanitizeBackendDetail(reason, "Fallback", "aws");
      expect(summary).toContain("Access denied by AWS");
      expect(summary).toContain("trust policy");
      expect(summary).not.toMatch(/Azure|service principal|raw details/);
    },
  );

  it("does not treat an Azure authorization code as an AWS IAM failure", () => {
    expect(summarizeErrorText("AuthorizationFailed\nraw details", "aws")).toBe("AuthorizationFailed");
  });

  it("gives general AWS next steps for the sanitized backend message without diagnosing IAM", () => {
    // Literal persisted by AWS discovery and returned as detail by the API; see cna/api_errors.py.
    const detail = "A downstream AWS service request failed. See the API logs for details.";
    const summary = `${detail} Check AWS service health and region settings before retrying.`;
    expect(summarizeErrorText(detail, "aws")).toBe(summary);
    expect(sanitizeBackendDetail(JSON.stringify({ detail }), "Fallback", "aws")).toBe(summary);
    expect(summary).not.toMatch(/access denied|IAM|trust policy/i);
  });

  it.each(["aws", "azure"] as const)("preserves first-line bounds and empty fallback for %s", (cloud) => {
    const longLine = "x".repeat(221);
    expect(summarizeErrorText(`${longLine}\nraw details`, cloud)).toBe(`${longLine.slice(0, 220)}…`);
    expect(sanitizeBackendDetail(" \n ", "Fallback", cloud)).toBe("Fallback");
  });

  // CORE #312: block_reason now holds "<category>: <static remediation>" instead
  // of provider text; reasons stored by earlier runs are still free text.
  it("maps the access_denied category to the canonical Azure advice", () => {
    const reason =
      "access_denied: Grant the service principal the Reader role on this subscription, then re-run discovery. Affected collectors: vnets: access_denied.";
    expect(summarizeErrorText(reason, "azure")).toBe(
      `Access denied by Azure — grant the service principal ${AZURE_DISCOVERY_REQUIRED_ROLE} on this subscription, then re-run discovery.`,
    );
  });

  it("shows an AWS region's stored remediation, not the assume-role trust-policy advice", () => {
    // The role was already assumed when a region is blocked (CORE #312 review L2).
    const reason =
      "access_denied: The discovery role may not read this region's network resources. Otherwise an SCP or region restriction denies it.";
    const summary = summarizeErrorText(reason, "aws");
    expect(summary).toBe(reason);
    expect(summary).not.toMatch(/trust policy/);
  });

  it.each(["opt_in_required", "throttled", "auth_failed", "other"])(
    "shows the stored line for the AWS %s category",
    (category) => {
      const reason = `${category}: static remediation.`;
      expect(summarizeErrorText(reason, "aws")).toBe(reason);
    },
  );

  it("still gives AWS IAM guidance for a legacy free-text denial", () => {
    expect(summarizeErrorText("Permission denied: AccessDenied — legacy text", "aws")).toContain("trust policy");
  });

  it("recognises only the category format as a categorised reason", () => {
    expect(isCategorizedBlockReason("auth_failed: Check the credential.")).toBe(true);
    expect(isCategorizedBlockReason("Permission denied: AccessDenied — arn:aws:iam::1:role/x")).toBe(false);
    expect(isCategorizedBlockReason("access_denied without separator")).toBe(false);
  });

  it("shows other categories as their stored first line", () => {
    const reason = "throttled: Azure throttled the requests; re-run discovery later. Affected collectors: vnets: throttled.";
    expect(summarizeErrorText(reason, "azure")).toBe(reason);
  });

  // CORE #312 review: only the leading category decides the advice.
  it("shows the auth_failed advice for mixed 401/403 failures", () => {
    const reason =
      "auth_failed: Azure rejected the discovery credential. Then re-run discovery. Affected collectors: vnets: auth_failed, nsgs: access_denied.";
    const summary = summarizeErrorText(reason, "azure");
    expect(summary).toBe(reason);
    expect(summary).not.toMatch(/^Access denied by Azure/);
  });

  it("does not treat a later access_denied in a throttled reason as a denial", () => {
    const reason = "throttled: Re-run discovery later. Affected collectors: vnets: throttled, nsgs: access_denied.";
    expect(summarizeErrorText(reason, "azure")).toBe(reason);
  });

  it("still renders free-text reasons stored by earlier runs", () => {
    expect(summarizeErrorText("Network client creation failed: timeout\ntrace", "azure")).toBe(
      "Network client creation failed: timeout",
    );
    expect(summarizeErrorText("AuthorizationFailed: legacy text", "azure")).toContain("Access denied by Azure");
  });
});

// ─── Shared vectors (tests/fixtures/discovery_block_reasons.json) ───────────
// The block_reason strings the backend really stores, pinned by
// tests/unit/test_discovery_provider_error_text.py against the Python constants.
type BlockReasonVectors = {
  aws: Record<string, string>;
  azure: Record<string, string>;
  azure_all_collectors_failed: string;
};
const BLOCK_REASON_FIXTURE = join("tests", "fixtures", "discovery_block_reasons.json");

function findBlockReasonFixture(): string {
  let dir = process.cwd();
  for (;;) {
    const candidate = join(dir, BLOCK_REASON_FIXTURE);
    if (existsSync(candidate)) return candidate;
    const parent = dirname(dir);
    if (parent === dir) throw new Error(`Shared vectors not found: ${BLOCK_REASON_FIXTURE}`);
    dir = parent;
  }
}

const BLOCK_REASONS = JSON.parse(readFileSync(findBlockReasonFixture(), "utf-8")) as BlockReasonVectors;

describe("backend block_reason vectors (CORE #312 review)", () => {
  it("include remediations longer than the free-text cap", () => {
    expect(BLOCK_REASONS.azure.auth_failed.length).toBeGreaterThan(MAX_LEN);
    expect(BLOCK_REASONS.aws.access_denied.length).toBeGreaterThan(MAX_LEN);
  });

  it.each(Object.entries(BLOCK_REASONS.aws))("shows the AWS %s reason whole", (_category, reason) => {
    expect(summarizeErrorText(reason, "aws")).toBe(reason);
  });

  it.each(Object.entries(BLOCK_REASONS.azure).filter(([category]) => category !== "access_denied"))(
    "shows the Azure %s reason whole",
    (_category, reason) => {
      expect(summarizeErrorText(reason, "azure")).toBe(reason);
    },
  );

  it("maps the Azure access_denied reason to the canonical advice", () => {
    expect(summarizeErrorText(BLOCK_REASONS.azure.access_denied, "azure")).toMatch(/^Access denied by Azure/);
  });

  it("shows the longest reason the backend writes whole", () => {
    const reason = BLOCK_REASONS.azure_all_collectors_failed;
    expect(reason.length).toBeLessThanOrEqual(CATEGORIZED_REASON_MAX_LEN);
    expect(summarizeErrorText(reason, "azure")).toBe(reason);
  });

  it("still caps an oversized categorised reason", () => {
    const summary = summarizeErrorText(`other: ${"x".repeat(CATEGORIZED_REASON_MAX_LEN * 2)}`, "azure");
    expect(summary).toHaveLength(CATEGORIZED_REASON_MAX_LEN + 1);
    expect(summary.endsWith("…")).toBe(true);
  });

  it("keeps the free-text cap for legacy reasons", () => {
    const summary = summarizeErrorText("y".repeat(MAX_LEN * 2), "azure");
    expect(summary).toHaveLength(MAX_LEN + 1);
  });
});
