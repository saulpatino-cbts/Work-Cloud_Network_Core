import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ create: vi.fn(), checkRateLimit: vi.fn() }));
vi.mock("@/lib/prisma", () => ({ prisma: { auditEvent: { create: mocks.create } } }));
vi.mock("@/lib/rate-limit", () => ({ checkRateLimit: mocks.checkRateLimit }));

import {
  AUDIT_ACTIONS,
  DROPPED_PLACEHOLDER,
  MAX_FIELD_VALUE_LENGTH,
  MAX_METADATA_VALUE_LENGTH,
  NON_SCALAR_PLACEHOLDER,
  TRUNCATION_MARKER,
  REFUSAL_AUDIT_ROWS_PER_WINDOW,
  REFUSAL_AUDIT_WINDOW_MS,
  recordAuditEvent,
  recordRefusedAttempt,
  sanitizeAuditMetadata,
} from "./audit";

// DATA-009 / CORE T-708. `audit.guard.test.ts` proves nothing bypasses this
// module; this file proves the module itself holds its contract.

beforeEach(() => {
  mocks.create.mockReset().mockResolvedValue({});
  mocks.checkRateLimit.mockReset().mockResolvedValue(true);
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

// ── refused attempts (board CORE #261, part 2) ───────────────────────────────
//
// The limiter is isolated from this audit-row unit suite. Its shared rolling
// window and database concurrency are covered in `rate-limit.test.ts`; here a
// controlled allow/deny sequence keeps these assertions database-independent.

describe("recordRefusedAttempt", () => {
  it("writes a failure row naming the actor, the action and the target", async () => {
    await expect(
      recordRefusedAttempt({
        action: "ai.byo-key.save",
        actorId: "refuse-basic",
        actorEmail: "client@example.invalid",
        actorRole: "CLIENT",
        targetType: "AppSetting",
        targetId: "ai.byo",
        reason: "forbidden",
      }),
    ).resolves.toBe(true);

    expect(writtenRow()).toMatchObject({
      action: "ai.byo-key.save",
      outcome: "failure",
      actorId: "refuse-basic",
      actorEmail: "client@example.invalid",
      actorRole: "CLIENT",
      targetType: "AppSetting",
      targetId: "ai.byo",
      metadata: { reason: "forbidden" },
    });
  });

  // The actor failed the authorization check, so nothing they typed is
  // trusted into the row. The type has no `targetLabel` and no `metadata`;
  // this asserts the row the module actually writes matches that.
  it("writes no label and no caller-chosen metadata", async () => {
    await recordRefusedAttempt({
      action: "credential.save",
      actorId: "refuse-shape",
      engagementId: "eng-1",
      targetType: "CloudCredential",
      reason: "forbidden",
    });
    const row = writtenRow();
    expect(row.targetLabel).toBeNull();
    expect(row.metadata).toEqual({ reason: "forbidden" });
  });

  it("writes nothing for an unauthenticated caller, who has no actor", async () => {
    await expect(
      recordRefusedAttempt({ action: "ai.engine.change", actorId: null, reason: "forbidden" }),
    ).resolves.toBe(false);
    expect(mocks.create).not.toHaveBeenCalled();
  });

  // An unauthorised caller can hit these endpoints in a loop. One row per
  // refused request would be a write primitive; the bound is explicit.
  it("bounds how many rows one actor may write for one action", async () => {
    for (let i = 0; i < REFUSAL_AUDIT_ROWS_PER_WINDOW; i += 1) {
      mocks.checkRateLimit.mockResolvedValueOnce(true);
    }
    mocks.checkRateLimit.mockResolvedValue(false);

    const attempt = () =>
      recordRefusedAttempt({
        action: "portal.access.revoke",
        actorId: "refuse-flood",
        reason: "forbidden",
      });

    for (let i = 0; i < REFUSAL_AUDIT_ROWS_PER_WINDOW; i += 1) {
      await expect(attempt()).resolves.toBe(true);
    }
    await expect(attempt()).resolves.toBe(false);
    await expect(attempt()).resolves.toBe(false);
    expect(mocks.create).toHaveBeenCalledTimes(REFUSAL_AUDIT_ROWS_PER_WINDOW);
  });

  // The budget is per action, so flooding one refusal cannot blind another.
  it("budgets each action separately", async () => {
    const counts = new Map<string, number>();
    mocks.checkRateLimit.mockImplementation(async (actorId, namespace, limit) => {
      const key = JSON.stringify([actorId, namespace]);
      const count = counts.get(key) ?? 0;
      if (count >= limit) return false;
      counts.set(key, count + 1);
      return true;
    });

    const attempt = () =>
      recordRefusedAttempt({
        action: "credential.delete",
        actorId: "refuse-partitioned",
        reason: "forbidden",
      });

    for (let i = 0; i < REFUSAL_AUDIT_ROWS_PER_WINDOW; i += 1) {
      await expect(attempt()).resolves.toBe(true);
    }
    await expect(attempt()).resolves.toBe(false);
    await expect(attempt()).resolves.toBe(false);
    await expect(
      recordRefusedAttempt({
        action: "ai.engine.change",
        actorId: "refuse-partitioned",
        reason: "forbidden",
      }),
    ).resolves.toBe(true);
    expect(mocks.create).toHaveBeenCalledTimes(REFUSAL_AUDIT_ROWS_PER_WINDOW + 1);
    expect(mocks.checkRateLimit).toHaveBeenCalledTimes(REFUSAL_AUDIT_ROWS_PER_WINDOW + 3);
    expect(mocks.checkRateLimit).toHaveBeenNthCalledWith(
      1, "refuse-partitioned", "audit.refusal:credential.delete",
      REFUSAL_AUDIT_ROWS_PER_WINDOW, REFUSAL_AUDIT_WINDOW_MS,
    );
    expect(mocks.checkRateLimit).toHaveBeenLastCalledWith(
      "refuse-partitioned", "audit.refusal:ai.engine.change",
      REFUSAL_AUDIT_ROWS_PER_WINDOW, REFUSAL_AUDIT_WINDOW_MS,
    );
    expect(mocks.create.mock.calls[REFUSAL_AUDIT_ROWS_PER_WINDOW][0].data).toMatchObject({
      action: "ai.engine.change",
      outcome: "failure",
      actorId: "refuse-partitioned",
    });
  });

  // The contract that keeps a refusal a refusal: the caller's `throw` or
  // `return` must run whatever the trail does.
  it("never rejects when the write fails", async () => {
    mocks.create.mockRejectedValue(new Error("database is gone"));
    await expect(
      recordRefusedAttempt({
        action: "ai.engine.change",
        actorId: "refuse-dbdown",
        reason: "forbidden",
      }),
    ).resolves.toBe(false);
  });
});
