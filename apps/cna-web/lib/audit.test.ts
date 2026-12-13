import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ create: vi.fn() }));
vi.mock("@/lib/prisma", () => ({ prisma: { auditEvent: { create: mocks.create } } }));

import {
  AUDIT_ACTIONS,
  DROPPED_PLACEHOLDER,
  MAX_FIELD_VALUE_LENGTH,
  MAX_METADATA_VALUE_LENGTH,
  NON_SCALAR_PLACEHOLDER,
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

  // `engagementId` comes straight off a form and `targetLabel` is a
  // user-chosen credential label. Unbounded, any signed-in caller could grow
  // this table without limit, and a newline in a label would forge a line in
  // whatever an operator reads the trail with.
  it.each(["engagementId", "targetId", "targetLabel", "actorEmail", "actorRole", "actorId"])(
    "bounds the caller-controlled column %s",
    async (column) => {
      await recordAuditEvent({
        action: "engagement.delete",
        [column]: "x".repeat(MAX_FIELD_VALUE_LENGTH + 500),
      });
      expect(writtenRow()[column]).toBe(
        "x".repeat(MAX_FIELD_VALUE_LENGTH) + TRUNCATION_MARKER,
      );
    },
  );

  it("strips control characters from a column, not only from metadata", async () => {
    await recordAuditEvent({ action: "credential.delete", targetLabel: "label\nFORGED" });
    expect(writtenRow().targetLabel).toBe("label FORGED");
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

  // `AuditMetadataValue` is erased at runtime; an object reaching here would
  // otherwise be stored whole, with nested keys never tested for a secret.
  it("drops a non-scalar value instead of serialising it", () => {
    const out = sanitizeAuditMetadata({
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      result: { SessionToken: "AQoDY-not-a-real-value" } as any,
    })!;
    expect(out.result).toBe(NON_SCALAR_PLACEHOLDER);
    expect(JSON.stringify(out)).not.toContain("AQoDY-not-a-real-value");
  });

  // Slicing by UTF-16 unit can leave a lone surrogate, which Postgres rejects
  // in jsonb — the row would be refused and the event lost over an emoji.
  it("truncates on code points, leaving no lone surrogate", () => {
    const value = "a".repeat(MAX_METADATA_VALUE_LENGTH - 1) + "😀😀";
    const out = sanitizeAuditMetadata({ note: value })!;
    const truncated = (out.note as string).replace(TRUNCATION_MARKER, "");
    expect(Array.from(truncated)).toHaveLength(MAX_METADATA_VALUE_LENGTH);
    expect(/[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/.test(truncated)).toBe(false);
  });

  it("returns undefined for absent metadata rather than an empty object", () => {
    expect(sanitizeAuditMetadata(undefined)).toBeUndefined();
  });
});
