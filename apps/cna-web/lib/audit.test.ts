import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ create: vi.fn() }));
vi.mock("@/lib/prisma", () => ({ prisma: { auditEvent: { create: mocks.create } } }));

import {
  AUDIT_ACTIONS,
  DROPPED_PLACEHOLDER,
  MAX_METADATA_VALUE_LENGTH,
  TRUNCATION_MARKER,
  recordAuditEvent,
  sanitizeAuditMetadata,
} from "./audit";

// DATA-009 / CORE T-708. `audit.guard.test.ts` proves nothing bypasses this
// module; this file proves the module itself holds its contract.

beforeEach(() => {
  mocks.create.mockReset().mockResolvedValue({});
  vi.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => vi.restoreAllMocks());

/** The `data` object of the single row the call under test wrote. */
function writtenRow(): Record<string, unknown> {
  expect(mocks.create).toHaveBeenCalledTimes(1);
  return (mocks.create.mock.calls[0][0] as { data: Record<string, unknown> }).data;
}

describe("recordAuditEvent", () => {
  it("writes one row and reports success", async () => {
    await expect(
      recordAuditEvent({
        action: "engagement.delete",
        actorId: "u1",
        actorEmail: "analyst@example.invalid",
        actorRole: "ADMIN",
        engagementId: "e1",
        targetType: "Engagement",
        targetId: "e1",
        targetLabel: "Contoso Q1",
      }),
    ).resolves.toBe(true);

    expect(writtenRow()).toMatchObject({
      action: "engagement.delete",
      outcome: "success",
      actorId: "u1",
      actorEmail: "analyst@example.invalid",
      engagementId: "e1",
      targetLabel: "Contoso Q1",
    });
  });

  it("defaults the outcome to success and every optional field to null", async () => {
    await recordAuditEvent({ action: "ai.engine.change" });
    expect(writtenRow()).toEqual({
      action: "ai.engine.change",
      outcome: "success",
      actorId: null,
      actorEmail: null,
      actorRole: null,
      engagementId: null,
      targetType: null,
      targetId: null,
      targetLabel: null,
      metadata: undefined,
    });
  });

  it("records a refusal as a failure outcome", async () => {
    await recordAuditEvent({ action: "engagement.delete", outcome: "failure" });
    expect(writtenRow().outcome).toBe("failure");
  });

  // The reason this function returns a boolean instead of throwing: an audit
  // write must never turn a completed delete into a 500 for the operator.
  it("never rejects when the write fails, and says it did not record", async () => {
    mocks.create.mockRejectedValue(new Error("database is gone"));
    await expect(recordAuditEvent({ action: "credential.delete" })).resolves.toBe(false);
  });

  it("logs a failure without echoing the caller's metadata", async () => {
    const logged = vi.spyOn(console, "error").mockImplementation(() => {});
    mocks.create.mockRejectedValue(new Error("boom"));
    await recordAuditEvent({
      action: "credential.save",
      metadata: { tenantId: "11111111-2222-3333-4444-555555555555" },
    });
    const line = logged.mock.calls[0].join(" ");
    expect(line).toContain("credential.save");
    expect(line).not.toContain("11111111-2222-3333-4444-555555555555");
  });

  it("keeps the action list free of duplicates", () => {
    expect(new Set(AUDIT_ACTIONS).size).toBe(AUDIT_ACTIONS.length);
  });
});

describe("sanitizeAuditMetadata", () => {
  it("passes non-secret scalars through untouched", () => {
    expect(
      sanitizeAuditMetadata({ platform: "AWS", regionCount: 3, bulk: true, clientOrg: null }),
    ).toEqual({ platform: "AWS", regionCount: 3, bulk: true, clientOrg: null });
  });

  it.each([
    "spClientSecret",
    "awsSecretAccessKey",
    "apiKey",
    "api_key",
    "accessToken",
    "refresh_token",
    "password",
    "passphrase",
    "privateKey",
    "CREDENTIAL",
    "SessionKey",
  ])("drops the secret-named key %s", (key) => {
    const out = sanitizeAuditMetadata({ [key]: "sk-not-a-real-value" })!;
    expect(out[key]).toBe(DROPPED_PLACEHOLDER);
    expect(JSON.stringify(out)).not.toContain("sk-not-a-real-value");
  });

  it("bounds a long value and marks the truncation", () => {
    const out = sanitizeAuditMetadata({ note: "a".repeat(MAX_METADATA_VALUE_LENGTH + 50) })!;
    expect(out.note).toBe("a".repeat(MAX_METADATA_VALUE_LENGTH) + TRUNCATION_MARKER);
  });

  it("strips control characters so a value cannot forge a line", () => {
    expect(sanitizeAuditMetadata({ label: "ok\nFORGED\u0000" })!.label).toBe("ok FORGED ");
  });

  it("returns undefined for absent metadata rather than an empty object", () => {
    expect(sanitizeAuditMetadata(undefined)).toBeUndefined();
  });
});
