import { existsSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { describe, expect, it } from "vitest";
import { AZURE_DISCOVERY_REQUIRED_ROLE } from "./azure-discovery-permissions";
import {
  AWS_BLOCK_REMEDIATION,
  AZURE_ACCESS_DENIED_ADVICE,
  AZURE_BLOCK_REMEDIATION,
  AZURE_PHASE1_COLLECTORS,
  CATEGORIZED_REASON_MAX_LEN,
  isCanonicalBlockReason,
  isCategorizedBlockReason,
  MAX_LEN,
  rebuiltBlockReason,
  sanitizeBackendDetail,
  summarizeBlockReason,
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
    const reason = BLOCK_REASONS.aws.access_denied;
    const summary = summarizeErrorText(reason, "aws");
    expect(summary).toBe(reason);
    expect(summary).not.toMatch(/trust policy/);
  });

  it.each(["opt_in_required", "throttled", "auth_failed", "other"])(
    "shows the fixed reason for the AWS %s category",
    (category) => {
      const reason = rebuiltBlockReason(category as Parameters<typeof rebuiltBlockReason>[0], "aws");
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

  it("shows other categories' canonical reasons whole", () => {
    const reason = `${BLOCK_REASONS.azure.throttled} Affected collectors: vnets: throttled.`;
    expect(summarizeErrorText(reason, "azure")).toBe(reason);
  });

  // CORE #312 review: only the leading category decides the advice.
  it("shows the auth_failed advice for mixed 401/403 failures", () => {
    const reason = `${BLOCK_REASONS.azure.auth_failed} Affected collectors: vnets: auth_failed; nsgs: access_denied.`;
    const summary = summarizeErrorText(reason, "azure");
    expect(summary).toBe(reason);
    expect(summary).not.toMatch(/^Access denied by Azure/);
  });

  it("does not treat a later access_denied in a throttled reason as a denial", () => {
    const reason = `${BLOCK_REASONS.azure.throttled} Affected collectors: vnets: throttled; nsgs: access_denied.`;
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

  it("rebuilds an oversized categorised reason from its category", () => {
    const summary = summarizeErrorText(`other: ${"x".repeat(CATEGORIZED_REASON_MAX_LEN * 2)}`, "azure");
    expect(summary).toBe(BLOCK_REASONS.azure.other);
  });

  it("keeps the free-text cap for legacy reasons", () => {
    const summary = summarizeErrorText("y".repeat(MAX_LEN * 2), "azure");
    expect(summary).toHaveLength(MAX_LEN + 1);
  });
});

// ─── Canonical reasons only (CORE #319 review, PRRT_kwDOUbVS1c7HObFC) ───────
describe("the remediation maps mirror the backend", () => {
  it.each(Object.entries(BLOCK_REASONS.aws))("AWS %s", (category, reason) => {
    expect(`${category}: ${AWS_BLOCK_REMEDIATION[category]}`).toBe(reason);
  });

  it.each(Object.entries(BLOCK_REASONS.azure))("Azure %s", (category, reason) => {
    expect(`${category}: ${AZURE_BLOCK_REMEDIATION[category]}`).toBe(reason);
  });

  it("lists the Phase 1 collectors the backend names", () => {
    const listed = /Affected collectors: (.*)\.$/.exec(BLOCK_REASONS.azure_all_collectors_failed)?.[1] ?? "";
    expect(listed.split("; ").map((pair) => pair.split(": ")[0])).toEqual([...AZURE_PHASE1_COLLECTORS]);
  });

  it("accepts every reason the backend writes", () => {
    for (const reason of [
      ...Object.values(BLOCK_REASONS.aws),
      ...Object.values(BLOCK_REASONS.azure),
      BLOCK_REASONS.azure_all_collectors_failed,
      `${BLOCK_REASONS.azure.throttled} Affected collectors: vnets: throttled; nsgs: other.`,
    ]) {
      expect(isCanonicalBlockReason(reason)).toBe(true);
    }
  });
});

const PROVIDER_SENTINELS = ["RequestId: 5e1f-SENTINEL-319", "/subscriptions/0000-sentinel-319/resourceGroups/RG-SECRET-319"];
// A category followed by provider text, not by the backend's remediation.
const CATEGORY_PREFIXED_PROVIDER_TEXT = [
  `other: ${PROVIDER_SENTINELS.join(" ")}`,
  `throttled: Rate exceeded. ${PROVIDER_SENTINELS[0]}`,
  `auth_failed: AADSTS7000215: Invalid client secret ${PROVIDER_SENTINELS[1]}`,
  `opt_in_required: ${PROVIDER_SENTINELS[0]}`,
  `access_denied: User arn:aws:iam::999988887777:user/leak is not authorized ${PROVIDER_SENTINELS[0]}`,
  // A canonical reason with provider text appended, or an unknown collector.
  `${BLOCK_REASONS.azure.other} ${PROVIDER_SENTINELS[0]}`,
  `${BLOCK_REASONS.azure.throttled} Affected collectors: ${PROVIDER_SENTINELS[1]}: throttled.`,
  `${BLOCK_REASONS.azure.throttled} Affected collectors: vnets: throttled; RG-SECRET-319: other.`,
  `${BLOCK_REASONS.aws.throttled} Affected collectors: vnets: throttled.`,
];

describe("a categorised reason is never echoed unless canonical", () => {
  it.each(CATEGORY_PREFIXED_PROVIDER_TEXT)("%s", (reason) => {
    expect(isCanonicalBlockReason(reason)).toBe(false);
    for (const cloud of ["azure", "aws"] as const) {
      for (const shown of [summarizeBlockReason(reason, cloud), summarizeErrorText(reason, cloud)]) {
        for (const sentinel of [...PROVIDER_SENTINELS, "SENTINEL-319", "RG-SECRET-319", "999988887777", "AADSTS"]) {
          expect(shown).not.toContain(sentinel);
        }
        const category = reason.split(":")[0] as Parameters<typeof rebuiltBlockReason>[0];
        const expected =
          cloud === "azure" && category === "access_denied" ? AZURE_ACCESS_DENIED_ADVICE : rebuiltBlockReason(category, cloud);
        expect(shown).toBe(expected);
      }
    }
  });

  it("rebuilds every category from the constants alone", () => {
    expect(rebuiltBlockReason("other", "aws")).toBe(BLOCK_REASONS.aws.other);
    expect(rebuiltBlockReason("other", "azure")).toBe(BLOCK_REASONS.azure.other);
    expect(rebuiltBlockReason("opt_in_required", "azure")).toBe(BLOCK_REASONS.aws.opt_in_required);
    expect(rebuiltBlockReason("auth_failed", "aws")).toBe(BLOCK_REASONS.azure.auth_failed);
  });

  it("shows canonical reasons on the inventory page unchanged", () => {
    expect(summarizeBlockReason(BLOCK_REASONS.azure_all_collectors_failed)).toBe(BLOCK_REASONS.azure_all_collectors_failed);
    expect(summarizeBlockReason(BLOCK_REASONS.aws.opt_in_required, "aws")).toBe(BLOCK_REASONS.aws.opt_in_required);
  });
});
