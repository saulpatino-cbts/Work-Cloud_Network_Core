import { describe, expect, it } from "vitest";
import { AZURE_DISCOVERY_REQUIRED_ROLE } from "./azure-discovery-permissions";
import { sanitizeBackendDetail, summarizeErrorText } from "./summarize-error";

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
});
