import { beforeEach, describe, expect, it, vi } from "vitest";

// CORE #179 R-1: AI generation actions that create or replace deliverable rows
// check the engine before any write. Without this, a BYO engine missing its
// data-egress acknowledgement deleted the published interactive assessment and
// the orchestrator published an all-placeholder replacement.

const mocks = vi.hoisted(() => ({
  requireSession: vi.fn(),
  authorizeEngagement: vi.fn(),
  checkRateLimit: vi.fn(),
  assertAiEngineReady: vi.fn(),
  after: vi.fn(),
  deliverableDeleteMany: vi.fn(),
  deliverableCreate: vi.fn(),
  deliverableFindMany: vi.fn(),
  engagementFindUnique: vi.fn(),
  engagementUpdate: vi.fn(),
  findingFindMany: vi.fn(),
  findingCreateMany: vi.fn(),
  transaction: vi.fn(),
  generateComprehensiveReport: vi.fn(),
  generateDeliverableContent: vi.fn(),
  uploadDeliverable: vi.fn(),
  analyzeEngagement: vi.fn(),
}));

vi.mock("@/lib/engagement-authz", () => ({
  requireSession: mocks.requireSession,
  authorizeEngagement: mocks.authorizeEngagement,
  denialMessage: () => "denied",
  recordRefusedGate: vi.fn(),
}));
vi.mock("@/lib/rate-limit", () => ({ checkRateLimit: mocks.checkRateLimit }));
vi.mock("@/lib/ai-engine", () => ({ assertAiEngineReady: mocks.assertAiEngineReady }));
vi.mock("@/lib/prisma", () => ({
  prisma: {
    deliverable: {
      deleteMany: mocks.deliverableDeleteMany,
      create: mocks.deliverableCreate,
      findMany: mocks.deliverableFindMany,
      update: vi.fn(),
    },
    engagement: { findUnique: mocks.engagementFindUnique, update: mocks.engagementUpdate },
    finding: { findMany: mocks.findingFindMany, createMany: mocks.findingCreateMany },
    ingestedDocument: { findMany: vi.fn().mockResolvedValue([]) },
    cloudCredential: { findMany: vi.fn().mockResolvedValue([]) },
    discoveryJob: { findFirst: vi.fn().mockResolvedValue(null), findMany: vi.fn().mockResolvedValue([]) },
    auditEvent: { create: vi.fn() },
    $transaction: mocks.transaction,
  },
}));
vi.mock("@/lib/storage", () => ({
  isBlobStorageAvailable: () => true,
  isPortalPublishingAvailable: () => true,
  STORAGE_UNAVAILABLE_MESSAGE: "storage unavailable",
  PORTAL_UNAVAILABLE_MESSAGE: "portal unavailable",
}));
vi.mock("@/lib/blob", () => ({
  deleteBlob: vi.fn(),
  uploadDeliverable: mocks.uploadDeliverable,
  uploadEngagementFile: vi.fn(),
}));
vi.mock("@/lib/openai", () => ({
  generateDeliverableContent: mocks.generateDeliverableContent,
  analyzeEngagement: mocks.analyzeEngagement,
}));
vi.mock("@/lib/report-orchestrator", () => ({ generateComprehensiveReport: mocks.generateComprehensiveReport }));
vi.mock("@/lib/api-client", () => ({ apiHeaders: (h: Record<string, string>) => h }));
vi.mock("next/cache", () => ({ revalidatePath: vi.fn() }));
vi.mock("next/server", () => ({ after: mocks.after }));
// CORE #164 leased generation: the claim runs its create on the prisma mock and
// the heartbeat just runs the work; releaseClaim stays real (a guarded deleteMany).
vi.mock("@/lib/job-lease", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/job-lease")>();
  const { prisma } = await import("@/lib/prisma");
  return {
    ...actual,
    createDeliverablesExclusive: async (_e: string, _t: unknown, create: (tx: unknown) => Promise<unknown>) => ({
      ok: true,
      value: await create(prisma),
    }),
    withDeliverableHeartbeat: async (_id: string, work: () => Promise<unknown>) => work(),
    completeDeliverableWithEngagement: vi.fn().mockResolvedValue(true),
    finishDeliverable: vi.fn().mockResolvedValue(true),
    discardBlobUnlessReferenced: vi.fn(),
  };
});

import { createInteractiveAssessment } from "../app/(dashboard)/engagements/[id]/client-deliverables/actions";
import {
  generateAllAssessments,
  generateDeliverable,
} from "../app/(dashboard)/engagements/[id]/deliverables/actions";
import { AiEngineConfigurationError, AiEngineUnavailableError } from "@/lib/ai-engine-rules";
import { prisma } from "@/lib/prisma";
import {
  runAllComplianceChecks,
  runComplianceCheck,
} from "../app/(dashboard)/engagements/[id]/documents/actions";

const ACK_DETAIL = "Bring-your-own AI is blocked until an admin records the data-egress acknowledgement.";

function form(type?: string) {
  const fd = new FormData();
  fd.set("engagementId", "e1");
  if (type) fd.set("type", type);
  return fd;
}

function expectNothingWritten() {
  expect(mocks.deliverableDeleteMany).not.toHaveBeenCalled();
  expect(mocks.deliverableCreate).not.toHaveBeenCalled();
  expect(mocks.transaction).not.toHaveBeenCalled();
  expect(mocks.engagementUpdate).not.toHaveBeenCalled();
  expect(mocks.after).not.toHaveBeenCalled();
  expect(mocks.generateComprehensiveReport).not.toHaveBeenCalled();
  expect(mocks.generateDeliverableContent).not.toHaveBeenCalled();
  expect(mocks.uploadDeliverable).not.toHaveBeenCalled();
}

beforeEach(() => {
  vi.clearAllMocks();
  mocks.requireSession.mockResolvedValue({ id: "u1", email: "u1@example.test", platformRole: "USER" });
  mocks.authorizeEngagement.mockResolvedValue({ ok: true, userId: "u1" });
  mocks.checkRateLimit.mockResolvedValue(true);
  mocks.assertAiEngineReady.mockRejectedValue(new AiEngineUnavailableError(ACK_DETAIL));
  mocks.engagementFindUnique.mockResolvedValue({ id: "e1", clientOrg: "Contoso", name: "Eng" });
  mocks.findingFindMany.mockResolvedValue([{ id: "f1", severity: "HIGH" }]);
  mocks.deliverableFindMany.mockResolvedValue([]);
  mocks.deliverableCreate.mockResolvedValue({ id: "d1" });
  mocks.transaction.mockResolvedValue([{ id: "d1" }]);
  mocks.deliverableDeleteMany.mockResolvedValue({ count: 1 });
});

describe("AI generation preflight (CORE #179, R-1)", () => {
  it("createInteractiveAssessment keeps the published assessment when the ack is missing", async () => {
    const result = await createInteractiveAssessment("e1");

    expect(result).toEqual({ error: "AI generation is not available right now. Contact an administrator." });
    expectNothingWritten();
  });

  it("shows admins the engine configuration detail", async () => {
    mocks.requireSession.mockResolvedValue({ id: "a1", email: "a1@example.test", platformRole: "ADMIN" });

    const result = await createInteractiveAssessment("e1");

    expect(result.error).toBe(`AI generation is unavailable: ${ACK_DETAIL}`);
    expectNothingWritten();
  });

  it("checks the throttle before the engine preflight", async () => {
    mocks.checkRateLimit.mockResolvedValue(false);

    await createInteractiveAssessment("e1");

    expect(mocks.assertAiEngineReady).not.toHaveBeenCalled();
    expectNothingWritten();
  });

  it.each(["COMPREHENSIVE_ASSESSMENT", "EXECUTIVE_SUMMARY"])(
    "generateDeliverable(%s) creates no row when the engine is not ready",
    async (type) => {
      const result = await generateDeliverable(null, form(type));

      expect(result.error).toMatch(/AI generation is not available/);
      expectNothingWritten();
    },
  );

  it("generateDeliverable leaves encyclopedia editions (no AI call) unaffected", async () => {
    delete process.env.CNA_API_INTERNAL_URL;

    const result = await generateDeliverable(null, form("ENCYCLOPEDIA_CONDENSED"));

    expect(mocks.assertAiEngineReady).not.toHaveBeenCalled();
    expect(result.error).toMatch(/Report API is not configured/);
  });

  it("generateAllAssessments creates no rows when the engine is not ready", async () => {
    const result = await generateAllAssessments(null, form());

    expect(result.error).toMatch(/AI generation is not available/);
    expectNothingWritten();
  });

  it("proceeds to replace the assessment once the engine is ready", async () => {
    mocks.assertAiEngineReady.mockResolvedValue("anthropic");

    const result = await createInteractiveAssessment("e1");

    expect(result).toMatchObject({ success: true, deliverableId: "d1" });
    expect(mocks.deliverableDeleteMany).toHaveBeenCalledTimes(1);
    expect(mocks.deliverableCreate).toHaveBeenCalledTimes(1);
    expect(mocks.after).toHaveBeenCalledTimes(1);
  });
});

describe("compliance checks report the engine refusal, not a connectivity failure (CORE #179)", () => {
  it.each([
    ["runComplianceCheck", runComplianceCheck],
    ["runAllComplianceChecks", runAllComplianceChecks],
  ] as const)("%s gives non-admins the generic refusal before any AI call", async (_name, action) => {
    const result = await action(null, form());

    expect(result.error).toBe("AI generation is not available right now. Contact an administrator.");
    expect(result.error).not.toMatch(/connectivity|reachable/);
    expect(mocks.analyzeEngagement).not.toHaveBeenCalled();
    expect(mocks.findingFindMany).not.toHaveBeenCalled();
  });

  it.each([
    ["runComplianceCheck", runComplianceCheck],
    ["runAllComplianceChecks", runAllComplianceChecks],
  ] as const)("%s gives admins the configuration detail", async (_name, action) => {
    mocks.requireSession.mockResolvedValue({ id: "a1", email: "a1@example.test", platformRole: "ADMIN" });

    const result = await action(null, form());

    expect(result.error).toBe(`AI generation is unavailable: ${ACK_DETAIL}`);
    expect(mocks.analyzeEngagement).not.toHaveBeenCalled();
  });

  it.each([
    ["runComplianceCheck", runComplianceCheck],
    ["runAllComplianceChecks", runAllComplianceChecks],
  ] as const)("%s checks the throttle before the engine preflight", async (_name, action) => {
    mocks.checkRateLimit.mockResolvedValue(false);

    const result = await action(null, form());

    expect(result.error).toMatch(/Too many compliance checks/);
    expect(mocks.assertAiEngineReady).not.toHaveBeenCalled();
  });
});

describe("engine refusals follow the admin-only disclosure rule wherever they are raised (PR #305 review)", () => {
  const UNREADABLE = "Stored Anthropic API key cannot be decrypted. An admin should first check the credential-encryption configuration.";
  const CONFIG = "CNA_AI_ENGINE_DEFAULT must name a provider enabled by CNA_BYO_AI_PROVIDERS.";
  const GENERIC = "AI generation is not available right now. Contact an administrator.";
  const asAdmin = () =>
    mocks.requireSession.mockResolvedValue({ id: "a1", email: "a1@example.test", platformRole: "ADMIN" });

  beforeEach(() => {
    mocks.assertAiEngineReady.mockResolvedValue("anthropic");
    vi.mocked(prisma.ingestedDocument.findMany).mockResolvedValue([
      { fileName: "a.txt", parsedText: "x" },
    ] as never);
    mocks.findingFindMany.mockResolvedValue([{ id: "f1", title: "Open NSG", severity: "HIGH" }]);
    mocks.analyzeEngagement.mockRejectedValue(new AiEngineUnavailableError(UNREADABLE));
    mocks.generateDeliverableContent.mockRejectedValue(new AiEngineUnavailableError(UNREADABLE));
  });

  it.each([
    ["runComplianceCheck", runComplianceCheck],
    ["runAllComplianceChecks", runAllComplianceChecks],
  ] as const)("%s shows admins a completion-time refusal", async (_name, action) => {
    asAdmin();

    const result = await action(null, form());

    expect(result.error).toBe(`AI generation is unavailable: ${UNREADABLE}`);
    expect(mocks.analyzeEngagement).toHaveBeenCalled();
  });

  it.each([
    ["runComplianceCheck", runComplianceCheck],
    ["runAllComplianceChecks", runAllComplianceChecks],
  ] as const)("%s gives non-admins the generic refusal for a completion-time refusal", async (_name, action) => {
    const result = await action(null, form());

    expect(result.error).toBe(GENERIC);
  });

  it("generateDeliverable shows admins a completion-time refusal, non-admins the generic one", async () => {
    asAdmin();
    expect((await generateDeliverable(null, form("EXECUTIVE_SUMMARY"))).error).toBe(
      `AI generation is unavailable: ${UNREADABLE}`,
    );

    mocks.requireSession.mockResolvedValue({ id: "u1", email: "u1@example.test", platformRole: "USER" });
    expect((await generateDeliverable(null, form("EXECUTIVE_SUMMARY"))).error).toBe(GENERIC);
    expect(mocks.uploadDeliverable).not.toHaveBeenCalled();
    // CORE #164: both refused runs released their claimed row (owner-guarded delete).
    expect(mocks.deliverableDeleteMany).toHaveBeenCalledTimes(2);
    expect(mocks.deliverableDeleteMany).toHaveBeenCalledWith({
      where: expect.objectContaining({ id: "d1", status: "RUNNING" }),
    });
  });

  it("generateDeliverable's generic failure no longer points at server-log detail", async () => {
    mocks.generateDeliverableContent.mockRejectedValue(new Error("provider exploded"));

    const result = await generateDeliverable(null, form("EXECUTIVE_SUMMARY"));

    expect(result.error).toMatch(/error class and status have been logged/);
    expect(result.error).not.toMatch(/server logs for details|provider exploded/);
  });

  it("preflight discloses an engine configuration error to admins only", async () => {
    mocks.assertAiEngineReady.mockRejectedValue(new AiEngineConfigurationError(CONFIG));

    expect((await createInteractiveAssessment("e1")).error).toBe(GENERIC);
    asAdmin();
    expect((await createInteractiveAssessment("e1")).error).toBe(`AI generation is unavailable: ${CONFIG}`);
    expectNothingWritten();
  });
});

// PR #305 review: a compliance run where one check succeeded and another raised
// an engine refusal wrote the partial findings and reported success.
describe("runAllComplianceChecks makes no writes when any check is refused (PR #305 review)", () => {
  const FINDING = { title: "New gap", severity: "HIGH", category: "c", description: "d", recommendation: "r" };

  beforeEach(() => {
    mocks.assertAiEngineReady.mockResolvedValue("anthropic");
    vi.mocked(prisma.ingestedDocument.findMany).mockResolvedValue([
      { fileName: "a.txt", parsedText: "x" },
    ] as never);
    mocks.findingFindMany.mockResolvedValue([]);
    mocks.analyzeEngagement.mockRejectedValue(new AiEngineUnavailableError(ACK_DETAIL));
    mocks.analyzeEngagement.mockResolvedValueOnce([FINDING]);
  });

  it("gives non-admins the generic refusal and writes nothing", async () => {
    const result = await runAllComplianceChecks(null, form());

    expect(result).toEqual({ error: "AI generation is not available right now. Contact an administrator." });
    expect(mocks.findingCreateMany).not.toHaveBeenCalled();
  });

  it("gives admins the refusal detail and writes nothing", async () => {
    mocks.requireSession.mockResolvedValue({ id: "a1", email: "a1@example.test", platformRole: "ADMIN" });

    const result = await runAllComplianceChecks(null, form());

    expect(result).toEqual({ error: `AI generation is unavailable: ${ACK_DETAIL}` });
    expect(mocks.findingCreateMany).not.toHaveBeenCalled();
  });

  it("still adds the partial findings when a check fails for another reason", async () => {
    mocks.analyzeEngagement.mockReset();
    mocks.analyzeEngagement.mockRejectedValue(new Error("boom"));
    mocks.analyzeEngagement.mockResolvedValueOnce([FINDING]);

    const result = await runAllComplianceChecks(null, form());

    expect(result).toEqual({ success: true, count: 1 });
    expect(mocks.findingCreateMany).toHaveBeenCalledTimes(1);
  });
});
