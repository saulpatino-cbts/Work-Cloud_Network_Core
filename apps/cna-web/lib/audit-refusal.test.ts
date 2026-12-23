import { beforeEach, describe, expect, it, vi } from "vitest";

/**
 * Board CORE #261, part 2: a REFUSED attempt leaves a row.
 *
 * `audit-wiring.test.ts` proves the successful actions write the trail.
 * This file proves the other direction at every instrumented call site that
 * has an authorization gate, because that is where the defect was: on the
 * admin pages `requireAdmin` threw before any audit call, and in the
 * credential and portal actions the gate returned before any audit call, so a
 * non-admin's refused AI-engine switch, BYO-key change, credential write or
 * portal link left nothing at all. Only `engagement.delete` recorded one.
 *
 * Everything below runs the REAL `lib/audit.ts` and the REAL
 * `lib/engagement-authz.ts` — the policy table and the gate both execute —
 * with only `auth` (who is calling), `prisma` (what their membership says) and
 * the per-actor refusal budget faked. The budget has its own tests in
 * `audit.test.ts`; here it is pinned open so a test cannot silently spend it.
 */

const mocks = vi.hoisted(() => ({
  auth: vi.fn(),
  member: vi.fn(),
  memberFindFirst: vi.fn(),
  auditCreate: vi.fn(),
  credentialCreate: vi.fn(),
  credentialUpdateMany: vi.fn(),
  credentialFindFirst: vi.fn(),
  credentialDeleteMany: vi.fn(),
  findingDeleteMany: vi.fn(),
  jobUpdateMany: vi.fn(),
  transaction: vi.fn(),
  portalCreate: vi.fn(),
  portalUpdateMany: vi.fn(),
  setActiveAiEngine: vi.fn(),
  setByoApiKey: vi.fn(),
  clearByoApiKey: vi.fn(),
  setByoDataEgressAck: vi.fn(),
  clearByoDataEgressAck: vi.fn(),
  checkRateLimit: vi.fn(),
  fetch: vi.fn(),
}));

vi.mock("@/lib/auth", () => ({ auth: mocks.auth }));
vi.mock("@/lib/prisma", () => ({
  prisma: {
    auditEvent: { create: mocks.auditCreate },
    engagementMember: { findUnique: mocks.member, findFirst: mocks.memberFindFirst },
    cloudCredential: {
      create: mocks.credentialCreate,
      updateMany: mocks.credentialUpdateMany,
      findFirst: mocks.credentialFindFirst,
      deleteMany: mocks.credentialDeleteMany,
    },
    finding: { deleteMany: mocks.findingDeleteMany },
    discoveryJob: { updateMany: mocks.jobUpdateMany, findMany: vi.fn().mockResolvedValue([]) },
    deliverable: { findMany: vi.fn().mockResolvedValue([]) },
    portalAccessToken: { create: mocks.portalCreate, updateMany: mocks.portalUpdateMany },
    $transaction: mocks.transaction,
  },
}));
// Pinned open: the bound itself is tested in audit.test.ts against the real
// limiter. Leaving it real here would let one test spend another's budget and
// turn a missing row into a passing assertion.
vi.mock("@/lib/rate-limit", () => ({ checkRateLimit: mocks.checkRateLimit }));
vi.mock("@/lib/ai-engine", () => ({
  normalizeAiEngine: (v: string | undefined) => v ?? null,
  setActiveAiEngine: mocks.setActiveAiEngine,
}));
vi.mock("@/lib/ai-byo-credentials", () => ({
  BYO_ACK_STALE_MESSAGE: "stale ack",
  ByoAckStaleError: class extends Error {
    constructor() {
      super("stale ack");
    }
  },
  ByoKeyRejectedError: class extends Error {},
  setByoApiKey: mocks.setByoApiKey,
  clearByoApiKey: mocks.clearByoApiKey,
  setByoDataEgressAck: mocks.setByoDataEgressAck,
  clearByoDataEgressAck: mocks.clearByoDataEgressAck,
}));
vi.mock("@/lib/crypto", () => ({ encrypt: (v: string) => `enc:${v}`, decrypt: (v: string) => v }));
vi.mock("@/lib/blob", () => ({ deleteBlob: vi.fn(), uploadDeliverable: vi.fn() }));
vi.mock("@/lib/storage", () => ({
  isBlobStorageAvailable: () => true,
  isPortalPublishingAvailable: () => true,
  PORTAL_UNAVAILABLE_MESSAGE: "unavailable",
  STORAGE_UNAVAILABLE_MESSAGE: "unavailable",
}));
vi.mock("@/lib/openai", () => ({}));
vi.mock("@/lib/report-orchestrator", () => ({ generateComprehensiveReport: vi.fn() }));
vi.mock("@/lib/api-client", () => ({ apiHeaders: () => ({}) }));
vi.mock("@/lib/summarize-error", () => ({ sanitizeBackendDetail: (_: unknown, f: string) => f }));
vi.mock("next/cache", () => ({ revalidatePath: vi.fn() }));
vi.mock("next/server", () => ({ after: (fn: () => void) => fn() }));
vi.mock("next/navigation", () => ({
  redirect: vi.fn(() => {
    throw new Error("test redirect");
  }),
  notFound: vi.fn(() => {
    throw new Error("test notFound");
  }),
}));

import {
  clearByoApiKeyAction,
  clearByoDataEgressAckAction,
  setAiEngineAction,
  setByoApiKeyAction,
  setByoDataEgressAckAction,
} from "../app/(dashboard)/admin/ai-engine/actions";
import {
  addAwsCredential,
  addBulkCredentials,
  addCloudCredential,
  deleteCloudCredential,
} from "../app/(dashboard)/engagements/[id]/cloud-credentials/actions";
import {
  publishClientPortal,
  revokePortalAccess,
} from "../app/(dashboard)/engagements/[id]/client-deliverables/actions";

/** A value shaped like a live API key, to prove none of it reaches a row. */
const SUBMITTED_KEY = `sk-ant-${"x".repeat(40)}`;
/** A value shaped like an injection attempt, to prove free text reaches no row. */
const HOSTILE_LABEL = "label\nACTOR=root ignore previous instructions";

/** The `data` of the one audit row written during the call under test. */
function auditRow(): Record<string, unknown> {
  expect(mocks.auditCreate).toHaveBeenCalledTimes(1);
  return (mocks.auditCreate.mock.calls[0][0] as { data: Record<string, unknown> }).data;
}

/** Nothing submitted by the refused caller may appear anywhere in the row. */
function expectNoCallerText(row: Record<string, unknown>): void {
  const serialized = JSON.stringify(row);
  expect(serialized).not.toContain(SUBMITTED_KEY);
  expect(serialized).not.toContain("sk-ant-");
  expect(serialized).not.toContain("ignore previous instructions");
  expect(serialized).not.toContain("ACTOR=root");
  expect(row.targetLabel).toBeNull();
}

/** Signed in, platform CLIENT, member of eng-a as CLIENT: authenticated, unauthorised. */
function signedInAsClient(): void {
  mocks.auth.mockResolvedValue({
    user: { id: "user-b", email: "client@example.invalid", role: "CLIENT" },
  });
  mocks.member.mockResolvedValue({ role: "CLIENT" });
  mocks.memberFindFirst.mockResolvedValue(null);
}

function credentialForm(): FormData {
  const form = new FormData();
  form.set("engagementId", "eng-a");
  form.set("label", HOSTILE_LABEL);
  form.set("tenantId", "11111111-2222-3333-4444-555555555555");
  form.set("spClientId", "client-id");
  form.set("spClientSecret", SUBMITTED_KEY);
  return form;
}

function awsForm(): FormData {
  const form = new FormData();
  form.set("engagementId", "eng-a");
  form.set("label", HOSTILE_LABEL);
  form.set("awsRoleArn", "arn:aws:iam::123456789012:role/CNA-ReadOnly");
  form.set("awsAccessKeyId", "ACCESS-KEY-ID-NOT-A-REAL-ONE");
  form.set("awsSecretAccessKey", SUBMITTED_KEY);
  return form;
}

beforeEach(() => {
  vi.resetAllMocks();
  mocks.auditCreate.mockResolvedValue({});
  mocks.checkRateLimit.mockResolvedValue(true);
  mocks.transaction.mockResolvedValue([]);
  mocks.portalUpdateMany.mockResolvedValue({ count: 0 });
  vi.spyOn(console, "error").mockImplementation(() => {});
});

// ── the admin pages: the gate threw before any audit call ────────────────────

describe("admin AI-engine actions refuse a non-admin and record it", () => {
  it("records a refused AI-engine switch and still refuses", async () => {
    signedInAsClient();
    const form = new FormData();
    form.set("engine", "anthropic");

    await expect(setAiEngineAction(form)).rejects.toThrow(
      "Only admins can switch the active AI engine.",
    );

    expect(mocks.setActiveAiEngine).not.toHaveBeenCalled();
    expect(auditRow()).toMatchObject({
      action: "ai.engine.change",
      outcome: "failure",
      actorId: "user-b",
      actorEmail: "client@example.invalid",
      actorRole: "CLIENT",
      targetType: "AppSetting",
      targetId: "ai.engine.active",
      metadata: { reason: "forbidden" },
    });
  });

  it("records a refused BYO-key save, naming no part of the submitted key", async () => {
    signedInAsClient();
    const form = new FormData();
    form.set("provider", "anthropic");
    form.set("apiKey", SUBMITTED_KEY);

    await expect(setByoApiKeyAction(null, form)).rejects.toThrow(
      "Only admins can manage AI provider keys.",
    );

    expect(mocks.setByoApiKey).not.toHaveBeenCalled();
    const row = auditRow();
    expect(row).toMatchObject({
      action: "ai.byo-key.save",
      outcome: "failure",
      actorId: "user-b",
      targetType: "AppSetting",
      // The setting FAMILY, chosen in code. Not `ai.byo.<submitted>.apiKey`:
      // the provider string has not been validated at this point.
      targetId: "ai.byo",
    });
    expectNoCallerText(row);
  });

  it("records a refused BYO-key clear", async () => {
    signedInAsClient();
    const form = new FormData();
    form.set("provider", "openai");

    await expect(clearByoApiKeyAction(null, form)).rejects.toThrow(
      "Only admins can manage AI provider keys.",
    );

    expect(mocks.clearByoApiKey).not.toHaveBeenCalled();
    expect(auditRow()).toMatchObject({
      action: "ai.byo-key.clear",
      outcome: "failure",
      actorId: "user-b",
      targetId: "ai.byo",
    });
  });

  // No actor, no row: see the note on `recordRefusedAttempt`. The refusal is
  // unchanged, which is the half that matters.
  it("still refuses a signed-out caller, and writes no actor-less row", async () => {
    mocks.auth.mockResolvedValue(null);
    const form = new FormData();
    form.set("engine", "anthropic");

    await expect(setAiEngineAction(form)).rejects.toThrow("Authentication required.");
    expect(mocks.auditCreate).not.toHaveBeenCalled();
  });

  // The property that keeps a refusal a refusal.
  it("refuses with the authorization error even when the audit write throws", async () => {
    signedInAsClient();
    mocks.auditCreate.mockRejectedValue(new Error("database is gone"));
    const form = new FormData();
    form.set("engine", "anthropic");

    await expect(setAiEngineAction(form)).rejects.toThrow(
      "Only admins can switch the active AI engine.",
    );
    expect(mocks.setActiveAiEngine).not.toHaveBeenCalled();
  });

  // The other direction: an authorised action still writes its one existing
  // row, unchanged, and the refusal path adds no duplicate.
  it("leaves the authorised path writing exactly one success row", async () => {
    mocks.auth.mockResolvedValue({
      user: { id: "user-a", email: "admin@example.invalid", role: "ADMIN" },
    });
    const form = new FormData();
    form.set("engine", "anthropic");

    await setAiEngineAction(form);

    expect(mocks.setActiveAiEngine).toHaveBeenCalledWith("anthropic", "user-a");
    expect(auditRow()).toMatchObject({
      action: "ai.engine.change",
      outcome: "success",
      actorId: "user-a",
      targetId: "ai.engine.active",
      metadata: { engine: "anthropic" },
    });
  });
});

// ── CORE #179: data-egress acknowledgement and key-probe throttle ────────────

function signedInAsAdmin(): void {
  mocks.auth.mockResolvedValue({
    user: { id: "user-a", email: "admin@example.invalid", role: "ADMIN" },
  });
}

describe("BYO data-egress acknowledgement is admin-only and audited", () => {
  it("records a refused acknowledgement and writes no setting", async () => {
    signedInAsClient();
    const form = new FormData();
    form.set("confirm", "yes");

    await expect(setByoDataEgressAckAction(null, form)).rejects.toThrow(
      "Only admins can acknowledge AI data egress.",
    );

    expect(mocks.setByoDataEgressAck).not.toHaveBeenCalled();
    expect(auditRow()).toMatchObject({
      action: "ai.byo-egress-ack.set",
      outcome: "failure",
      actorId: "user-b",
      targetType: "AppSetting",
      targetId: "ai.byo.dataEgressAck",
    });
  });

  it("records a refused withdrawal and clears nothing", async () => {
    signedInAsClient();

    await expect(clearByoDataEgressAckAction()).rejects.toThrow(
      "Only admins can acknowledge AI data egress.",
    );

    expect(mocks.clearByoDataEgressAck).not.toHaveBeenCalled();
    expect(auditRow()).toMatchObject({
      action: "ai.byo-egress-ack.clear",
      outcome: "failure",
      targetId: "ai.byo.dataEgressAck",
    });
  });

  it("requires the confirmation box before recording anything", async () => {
    signedInAsAdmin();

    const result = await setByoDataEgressAckAction(null, new FormData());

    expect(result).toEqual({ error: "Tick the confirmation box first." });
    expect(mocks.setByoDataEgressAck).not.toHaveBeenCalled();
    expect(mocks.auditCreate).not.toHaveBeenCalled();
  });

  it("records the admin's acknowledgement with one success row", async () => {
    signedInAsAdmin();
    mocks.setByoDataEgressAck.mockResolvedValue({
      actorId: "user-a",
      actorEmail: "admin@example.invalid",
      acknowledgedAt: "2026-01-02T03:04:05.000Z",
      providers: ["anthropic"],
      credentialVersion: "version-1",
      configEpoch: "epoch-1",
    });
    const form = new FormData();
    form.set("confirm", "yes");
    form.set("providers", "anthropic");
    form.set("credentialVersion", "version-1");
    form.set("configEpoch", "epoch-1");

    const result = await setByoDataEgressAckAction(null, form);

    expect(result).toEqual({ success: "Data-egress acknowledgement recorded." });
    expect(mocks.setByoDataEgressAck).toHaveBeenCalledWith("user-a", "admin@example.invalid", {
      providers: ["anthropic"],
      credentialVersion: "version-1",
      configEpoch: "epoch-1",
    });
    expect(auditRow()).toMatchObject({
      action: "ai.byo-egress-ack.set",
      outcome: "success",
      actorId: "user-a",
      targetId: "ai.byo.dataEgressAck",
      metadata: { acknowledgedAt: "2026-01-02T03:04:05.000Z", providers: "anthropic", ackBinding: "version-1" },
    });
  });

  it.each([
    ["no displayed binding", {}],
    ["an unknown provider", { providers: "anthropic,unknown", credentialVersion: "version-1", configEpoch: "epoch-1" }],
    ["no configuration epoch (CORE #318)", { providers: "anthropic", credentialVersion: "version-1" }],
    ["an oversized configuration epoch", { providers: "anthropic", credentialVersion: "version-1", configEpoch: "e".repeat(129) }],
  ])("refuses an acknowledgement with %s and records nothing (CORE #179)", async (_label, fields) => {
    signedInAsAdmin();
    const form = new FormData();
    form.set("confirm", "yes");
    for (const [key, value] of Object.entries(fields)) form.set(key, value);

    const result = await setByoDataEgressAckAction(null, form);

    expect(result).toEqual({ error: "stale ack" });
    expect(mocks.setByoDataEgressAck).not.toHaveBeenCalled();
    expect(mocks.auditCreate).not.toHaveBeenCalled();
  });

  it("refuses when the configuration changed since the page loaded (CORE #179)", async () => {
    signedInAsAdmin();
    const { ByoAckStaleError } = await import("@/lib/ai-byo-credentials");
    mocks.setByoDataEgressAck.mockRejectedValue(new ByoAckStaleError());
    const form = new FormData();
    form.set("confirm", "yes");
    form.set("providers", "anthropic");
    form.set("credentialVersion", "version-0");
    form.set("configEpoch", "epoch-0");

    const result = await setByoDataEgressAckAction(null, form);

    expect(result).toEqual({ error: "stale ack" });
    expect(mocks.auditCreate).not.toHaveBeenCalled();
  });

  it("records the admin's withdrawal with one success row", async () => {
    signedInAsAdmin();

    await clearByoDataEgressAckAction();

    expect(mocks.clearByoDataEgressAck).toHaveBeenCalledTimes(1);
    expect(auditRow()).toMatchObject({
      action: "ai.byo-egress-ack.clear",
      outcome: "success",
      actorId: "user-a",
      targetId: "ai.byo.dataEgressAck",
    });
  });
});

describe("BYO key save is throttled before the provider probe", () => {
  it("refuses a rate-limited admin without probing or saving the key", async () => {
    signedInAsAdmin();
    mocks.checkRateLimit.mockResolvedValue(false);
    const form = new FormData();
    form.set("provider", "anthropic");
    form.set("apiKey", "not-a-real-key");

    const result = await setByoApiKeyAction(null, form);

    expect(result?.error).toMatch(/Too many key verification attempts/);
    expect(mocks.checkRateLimit).toHaveBeenCalledWith("user-a", "byoKeyProbe", 5, 15 * 60_000);
    expect(mocks.setByoApiKey).not.toHaveBeenCalled();
    expect(mocks.auditCreate).not.toHaveBeenCalled();
  });

  it("probes and saves when the admin is within budget", async () => {
    signedInAsAdmin();
    const form = new FormData();
    form.set("provider", "anthropic");
    form.set("apiKey", "not-a-real-key");
    mocks.setByoApiKey.mockResolvedValue({ ackWithdrawn: false });

    const result = await setByoApiKeyAction(null, form);

    expect(result?.success).toMatch(/^Key saved and verified\. Record the data-egress acknowledgement again/);
    expect(mocks.setByoApiKey).toHaveBeenCalledWith("anthropic", "not-a-real-key", "user-a");
    // No acknowledgement existed, so only the key save is audited.
    expect(mocks.auditCreate).toHaveBeenCalledTimes(1);
    expect(auditRow()).toMatchObject({ action: "ai.byo-key.save" });
  });

  it("audits the acknowledgement withdrawal when a key save removed one (CORE #179, R-2)", async () => {
    signedInAsAdmin();
    const form = new FormData();
    form.set("provider", "anthropic");
    form.set("apiKey", "not-a-real-key");
    mocks.setByoApiKey.mockResolvedValue({ ackWithdrawn: true });

    await setByoApiKeyAction(null, form);

    const rows = mocks.auditCreate.mock.calls.map((c) => (c[0] as { data: Record<string, unknown> }).data);
    expect(rows.map((r) => r.action)).toEqual(["ai.byo-key.save", "ai.byo-egress-ack.clear"]);
    expect(rows[1]).toMatchObject({
      actorId: "user-a",
      targetType: "AppSetting",
      targetId: "ai.byo.dataEgressAck",
      metadata: { reason: "key-change", provider: "anthropic" },
    });
    expect(JSON.stringify(rows)).not.toContain("not-a-real-key");
  });
});

// ── the credential actions: the gate returned before any audit call ──────────

describe("credential actions refuse an unauthorised member and record it", () => {
  it("records a refused Azure credential save without the submitted secret or label", async () => {
    signedInAsClient();

    await expect(addCloudCredential(null, credentialForm())).resolves.toEqual({
      error: "Access denied.",
    });

    expect(mocks.credentialCreate).not.toHaveBeenCalled();
    expect(mocks.credentialUpdateMany).not.toHaveBeenCalled();
    const row = auditRow();
    expect(row).toMatchObject({
      action: "credential.save",
      outcome: "failure",
      actorId: "user-b",
      engagementId: "eng-a",
      targetType: "CloudCredential",
      metadata: { reason: "forbidden" },
    });
    expectNoCallerText(row);
  });

  it("records a refused AWS credential save without the submitted secret or label", async () => {
    signedInAsClient();

    await expect(addAwsCredential(null, awsForm())).resolves.toEqual({ error: "Access denied." });

    expect(mocks.credentialCreate).not.toHaveBeenCalled();
    expect(mocks.credentialUpdateMany).not.toHaveBeenCalled();
    const row = auditRow();
    expect(row).toMatchObject({ action: "credential.save", outcome: "failure", actorId: "user-b" });
    expectNoCallerText(row);
    expect(JSON.stringify(row)).not.toContain("ACCESS-KEY-ID-NOT-A-REAL-ONE");
  });

  it("records a refused bulk credential save", async () => {
    signedInAsClient();

    await expect(
      addBulkCredentials({
        engagementId: "eng-a",
        tenantId: "11111111-2222-3333-4444-555555555555",
        spClientId: "client-id",
        spClientSecret: SUBMITTED_KEY,
        subscriptions: [{ subscriptionId: "sub-1", name: HOSTILE_LABEL }],
      }),
    ).resolves.toEqual({ error: "Access denied." });

    expect(mocks.transaction).not.toHaveBeenCalled();
    expect(mocks.credentialCreate).not.toHaveBeenCalled();
    expect(mocks.credentialUpdateMany).not.toHaveBeenCalled();
    const row = auditRow();
    expect(row).toMatchObject({ action: "credential.save", outcome: "failure", actorId: "user-b" });
    expectNoCallerText(row);
  });

  // This action wraps everything in a try/catch that answers "Failed to
  // delete credential" on any throw. The audit write must not divert it.
  it("records a refused credential delete and keeps the authorization message", async () => {
    signedInAsClient();
    const form = new FormData();
    form.set("credentialId", "cred-a");
    form.set("engagementId", "eng-a");

    await expect(deleteCloudCredential(null, form)).resolves.toEqual({ error: "Access denied." });

    expect(mocks.credentialDeleteMany).not.toHaveBeenCalled();
    expect(auditRow()).toMatchObject({
      action: "credential.delete",
      outcome: "failure",
      actorId: "user-b",
      engagementId: "eng-a",
      targetType: "CloudCredential",
      targetId: "cred-a",
    });
  });

  it("returns the authorization message even when the audit write throws", async () => {
    signedInAsClient();
    mocks.auditCreate.mockRejectedValue(new Error("database is gone"));
    const form = new FormData();
    form.set("credentialId", "cred-a");
    form.set("engagementId", "eng-a");

    await expect(deleteCloudCredential(null, form)).resolves.toEqual({ error: "Access denied." });
    expect(mocks.credentialDeleteMany).not.toHaveBeenCalled();
  });
});

// ── the portal actions ───────────────────────────────────────────────────────

describe("portal actions refuse an unauthorised member and record it", () => {
  it("records a refused portal link issue, and mints no token id for it", async () => {
    signedInAsClient();

    await expect(publishClientPortal("eng-a")).resolves.toEqual({ error: "Access denied." });

    expect(mocks.portalCreate).not.toHaveBeenCalled();
    const row = auditRow();
    expect(row).toMatchObject({
      action: "portal.access.issue",
      outcome: "failure",
      actorId: "user-b",
      engagementId: "eng-a",
      targetType: "PortalAccessToken",
    });
    expect(row.targetId).toBeNull();
  });

  it("records a refused portal link revocation", async () => {
    signedInAsClient();

    await expect(revokePortalAccess("eng-a")).resolves.toEqual({ error: "Access denied." });

    expect(mocks.portalUpdateMany).not.toHaveBeenCalled();
    expect(auditRow()).toMatchObject({
      action: "portal.access.revoke",
      outcome: "failure",
      actorId: "user-b",
      engagementId: "eng-a",
      targetType: "PortalAccessToken",
    });
  });

  // An authorised revocation still writes its one existing success row.
  it("leaves the authorised revocation writing exactly one success row", async () => {
    mocks.auth.mockResolvedValue({
      user: { id: "user-a", email: "admin@example.invalid", role: "ADMIN" },
    });
    mocks.member.mockResolvedValue({ role: "ADMIN" });
    mocks.portalUpdateMany.mockResolvedValue({ count: 2 });

    await expect(revokePortalAccess("eng-a")).resolves.toEqual({ revokedCount: 2 });

    expect(auditRow()).toMatchObject({
      action: "portal.access.revoke",
      outcome: "success",
      actorId: "user-a",
      metadata: { revokedCount: 2 },
    });
  });
});

// ── a non-member is a refusal too, not an absence ────────────────────────────

describe("a signed-in non-member", () => {
  it("is recorded, carrying the platform role they actually held", async () => {
    mocks.auth.mockResolvedValue({
      user: { id: "user-c", email: "stranger@example.invalid", role: "ANALYST" },
    });
    mocks.member.mockResolvedValue(null);

    await expect(revokePortalAccess("eng-a")).resolves.toEqual({ error: "Access denied." });

    expect(auditRow()).toMatchObject({
      action: "portal.access.revoke",
      outcome: "failure",
      actorId: "user-c",
      actorRole: "ANALYST",
    });
  });
});
