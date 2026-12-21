import { beforeEach, describe, expect, it, vi } from "vitest";

/**
 * DATA-009 / CORE T-708: the actions actually write the trail.
 *
 * `audit.guard.test.ts` proves every declared action id appears at a call
 * site; that is a text match. This file runs the three representative
 * actions — an engagement teardown, a credential removal and a BYO AI key
 * removal — against the real `lib/audit.ts` with only Prisma faked, and
 * asserts the row that reaches the database names the right actor, the right
 * target, and nothing else.
 */

const mocks = vi.hoisted(() => ({
  auth: vi.fn(),
  member: vi.fn(),
  engagementFindUnique: vi.fn(),
  engagementDelete: vi.fn(),
  credentialFindFirst: vi.fn(),
  credentialDeleteMany: vi.fn(),
  findingDeleteMany: vi.fn(),
  jobUpdateMany: vi.fn(),
  documentFindMany: vi.fn(),
  deliverableFindMany: vi.fn(),
  auditCreate: vi.fn(),
  clearByoApiKey: vi.fn(),
}));

vi.mock("@/lib/auth", () => ({ auth: mocks.auth }));
vi.mock("@/lib/prisma", () => ({
  prisma: {
    auditEvent: { create: mocks.auditCreate },
    engagementMember: { findUnique: mocks.member },
    engagement: { findUnique: mocks.engagementFindUnique, delete: mocks.engagementDelete },
    cloudCredential: {
      findFirst: mocks.credentialFindFirst,
      deleteMany: mocks.credentialDeleteMany,
    },
    finding: { deleteMany: mocks.findingDeleteMany },
    discoveryJob: { updateMany: mocks.jobUpdateMany },
    ingestedDocument: { findMany: mocks.documentFindMany },
    deliverable: { findMany: mocks.deliverableFindMany },
  },
}));
vi.mock("@/lib/blob", () => ({ deleteBlob: vi.fn(), deleteContainer: vi.fn() }));
vi.mock("@/lib/storage", () => ({ isBlobStorageAvailable: () => false }));
vi.mock("@/lib/ai-byo-credentials", () => ({
  ByoKeyRejectedError: class extends Error {},
  clearByoApiKey: mocks.clearByoApiKey,
  setByoApiKey: vi.fn(),
}));
vi.mock("@/lib/ai-engine", () => ({ normalizeAiEngine: vi.fn(), setActiveAiEngine: vi.fn() }));
vi.mock("@/lib/crypto", () => ({ encrypt: (v: string) => `enc:${v}`, decrypt: (v: string) => v }));
vi.mock("@/lib/rate-limit", () => ({ checkRateLimit: vi.fn().mockResolvedValue(true) }));
vi.mock("@/lib/api-client", () => ({ apiHeaders: () => ({}) }));
vi.mock("@/lib/summarize-error", () => ({ sanitizeBackendDetail: (_: unknown, f: string) => f }));
vi.mock("next/cache", () => ({ revalidatePath: vi.fn() }));
vi.mock("next/navigation", () => ({
  redirect: vi.fn(() => {
    throw new Error("test redirect");
  }),
}));

import { clearByoApiKeyAction } from "../app/(dashboard)/admin/ai-engine/actions";
import { deleteEngagement } from "../app/(dashboard)/dashboard/actions";
import { deleteCloudCredential } from "../app/(dashboard)/engagements/[id]/cloud-credentials/actions";

/** The `data` of the one audit row written during the call under test. */
function auditRow(): Record<string, unknown> {
  expect(mocks.auditCreate).toHaveBeenCalledTimes(1);
  return (mocks.auditCreate.mock.calls[0][0] as { data: Record<string, unknown> }).data;
}

beforeEach(() => {
  vi.resetAllMocks();
  mocks.auth.mockResolvedValue({
    user: { id: "user-a", email: "admin@example.invalid", role: "ADMIN" },
  });
  mocks.member.mockResolvedValue({ role: "ADMIN" });
  mocks.documentFindMany.mockResolvedValue([]);
  mocks.deliverableFindMany.mockResolvedValue([]);
  mocks.auditCreate.mockResolvedValue({});
});

describe("deleteEngagement", () => {
  it("records who tore it down and what it was called", async () => {
    mocks.engagementFindUnique.mockResolvedValue({ name: "Contoso Q1", clientOrg: "Contoso" });
    const form = new FormData();
    form.set("engagementId", "eng-a");

    await expect(deleteEngagement(form)).rejects.toThrow("test redirect");

    expect(mocks.engagementDelete).toHaveBeenCalledOnce();
    expect(auditRow()).toMatchObject({
      action: "engagement.delete",
      outcome: "success",
      actorId: "user-a",
      actorEmail: "admin@example.invalid",
      engagementId: "eng-a",
      targetType: "Engagement",
      targetId: "eng-a",
      targetLabel: "Contoso Q1",
    });
  });

  // The label has to be read before the cascade, or the row names nothing.
  it("reads the label before the row is deleted", async () => {
    const order: string[] = [];
    mocks.engagementFindUnique.mockImplementation(async () => {
      order.push("read");
      return { name: "Contoso Q1", clientOrg: "Contoso" };
    });
    mocks.engagementDelete.mockImplementation(async () => void order.push("delete"));
    const form = new FormData();
    form.set("engagementId", "eng-a");

    await expect(deleteEngagement(form)).rejects.toThrow("test redirect");
    expect(order).toEqual(["read", "delete"]);
  });

  it("records a refused teardown as a failure", async () => {
    mocks.auth.mockResolvedValue({
      user: { id: "user-b", email: "client@example.invalid", role: "CLIENT" },
    });
    mocks.member.mockResolvedValue({ role: "CLIENT" });
    const form = new FormData();
    form.set("engagementId", "eng-a");

    await deleteEngagement(form);

    expect(mocks.engagementDelete).not.toHaveBeenCalled();
    expect(auditRow()).toMatchObject({
      action: "engagement.delete",
      outcome: "failure",
      actorId: "user-b",
    });
  });
});

describe("deleteCloudCredential", () => {
  it("names the credential it removed and no part of its secret", async () => {
    mocks.credentialFindFirst.mockResolvedValue({
      id: "cred-a",
      label: "Contoso Production",
      platform: "AZURE",
    });
    const form = new FormData();
    form.set("credentialId", "cred-a");
    form.set("engagementId", "eng-a");

    await expect(deleteCloudCredential(null, form)).resolves.toEqual({ deleted: true });

    const row = auditRow();
    expect(row).toMatchObject({
      action: "credential.delete",
      actorId: "user-a",
      engagementId: "eng-a",
      targetId: "cred-a",
      targetLabel: "Contoso Production",
    });
    expect(JSON.stringify(row)).not.toMatch(/secret|spSecretEnc|awsSecretEnc/i);
  });
});

describe("clearByoApiKeyAction", () => {
  it("records the provider whose key was removed, never the key", async () => {
    const form = new FormData();
    form.set("provider", "anthropic");
    mocks.clearByoApiKey.mockResolvedValue({ ackWithdrawn: false });

    await expect(clearByoApiKeyAction(null, form)).resolves.toEqual({
      success: expect.stringMatching(/^Key removed and the data-egress acknowledgement withdrawn\./),
    });

    expect(mocks.clearByoApiKey).toHaveBeenCalledWith("anthropic");
    expect(auditRow()).toMatchObject({
      action: "ai.byo-key.clear",
      actorId: "user-a",
      actorEmail: "admin@example.invalid",
      metadata: { provider: "anthropic" },
    });
  });

  it("also records the acknowledgement withdrawal when the clear removed one (CORE #179, R-2)", async () => {
    const form = new FormData();
    form.set("provider", "anthropic");
    mocks.clearByoApiKey.mockResolvedValue({ ackWithdrawn: true });

    await clearByoApiKeyAction(null, form);

    const rows = mocks.auditCreate.mock.calls.map((c) => (c[0] as { data: Record<string, unknown> }).data);
    expect(rows.map((r) => r.action)).toEqual(["ai.byo-key.clear", "ai.byo-egress-ack.clear"]);
    expect(rows[1]).toMatchObject({
      actorId: "user-a",
      targetType: "AppSetting",
      targetId: "ai.byo.dataEgressAck",
      metadata: { reason: "key-change", provider: "anthropic" },
    });
  });
});
