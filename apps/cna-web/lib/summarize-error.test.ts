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

  // CORE #312: block_reason now holds "<category>: <static remediation>" instead
  // of provider text; reasons stored by earlier runs are still free text.
  it("maps the access_denied category to the canonical Azure advice", () => {
    const reason =
      "access_denied: Grant the service principal the Reader role on this subscription, then re-run discovery. Affected collectors: vnets: access_denied.";
    expect(summarizeErrorText(reason, "azure")).toBe(
      `Access denied by Azure — grant the service principal ${AZURE_DISCOVERY_REQUIRED_ROLE} on this subscription, then re-run discovery.`,
    );
  });

  it("maps the access_denied category to the canonical AWS advice", () => {
    const summary = summarizeErrorText("access_denied: Grant the discovery role read access.", "aws");
    expect(summary).toContain("Access denied by AWS");
  });

  it("shows other categories as their stored first line", () => {
    const reason = "throttled: Azure throttled the requests; re-run discovery later. Affected collectors: vnets: throttled.";
    expect(summarizeErrorText(reason, "azure")).toBe(reason);
  });

  it("still renders free-text reasons stored by earlier runs", () => {
    expect(summarizeErrorText("Network client creation failed: timeout\ntrace", "azure")).toBe(
      "Network client creation failed: timeout",
    );
    expect(summarizeErrorText("AuthorizationFailed: legacy text", "azure")).toContain("Access denied by Azure");
  });
});
