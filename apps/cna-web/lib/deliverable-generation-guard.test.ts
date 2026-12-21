import { beforeEach, describe, expect, it, vi } from "vitest";

// CORE #164 (T-706): generateDeliverable(COMPREHENSIVE_ASSESSMENT) and
// generateAllAssessments must not start a second live generation of the same
// type for the same engagement.

const mocks = vi.hoisted(() => ({
  deliverableFindMany: vi.fn(),
  deliverableCreate: vi.fn(),
  deliverableUpdateMany: vi.fn(),
  executeRaw: vi.fn(),
  after: vi.fn(),
}));

vi.mock("@/lib/engagement-authz", () => ({
  authorizeEngagement: vi.fn().mockResolvedValue({ ok: true, userId: "u1" }),
  denialMessage: () => "Access denied.",
}));
vi.mock("@/lib/prisma", () => {
  const deliverable = {
    findMany: mocks.deliverableFindMany, create: mocks.deliverableCreate,
    updateMany: mocks.deliverableUpdateMany,
  };
  const tx = { deliverable, $executeRaw: mocks.executeRaw };
  return {
    prisma: {
      engagement: { findUnique: vi.fn().mockResolvedValue({ id: "eng-1", name: "E", clientOrg: "Org" }), update: vi.fn() },
      finding: { findMany: vi.fn().mockResolvedValue([{ id: "f1", title: "t", severity: "HIGH" }]) },
      ingestedDocument: { findMany: vi.fn().mockResolvedValue([]) },
      cloudCredential: { findMany: vi.fn().mockResolvedValue([]) },
      discoveryJob: { findMany: vi.fn().mockResolvedValue([]) },
      deliverable,
      $transaction: async (fn: (t: typeof tx) => unknown) => fn(tx),
    },
  };
});
vi.mock("@/lib/rate-limit", () => ({ checkRateLimit: vi.fn().mockResolvedValue(true) }));
vi.mock("@/lib/storage", () => ({ isBlobStorageAvailable: () => true, STORAGE_UNAVAILABLE_MESSAGE: "storage unavailable" }));
vi.mock("@/lib/blob", () => ({ uploadDeliverable: vi.fn(), deleteBlob: vi.fn() }));
vi.mock("@/lib/openai", () => ({ generateDeliverableContent: vi.fn() }));
vi.mock("@/lib/report-orchestrator", () => ({ generateComprehensiveReport: vi.fn() }));
vi.mock("@/lib/api-client", () => ({ apiHeaders: () => ({}) }));
vi.mock("next/cache", () => ({ revalidatePath: vi.fn() }));
vi.mock("next/server", () => ({ after: mocks.after }));

import {
  generateAllAssessments, generateDeliverable,
} from "../app/(dashboard)/engagements/[id]/deliverables/actions";

function form(type?: string): FormData {
  const f = new FormData();
  f.set("engagementId", "eng-1");
  if (type) f.set("type", type);
  return f;
}

type FindManyArgs = { where?: { status?: unknown; AND?: unknown } };

function liveRunOf(type: string | null) {
  mocks.deliverableFindMany.mockImplementation(async (args: FindManyArgs) => {
    if (args?.where?.AND) return []; // reaper: nothing stale
    if (args?.where?.status === "RUNNING") return type ? [{ type }] : [];
    return []; // existing deliverables list
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  mocks.deliverableCreate.mockImplementation(async ({ data }: { data: { type: string } }) => ({ id: `d-${data.type}` }));
});

describe("duplicate generation guard", () => {
  it("refuses a second comprehensive generation while one is live", async () => {
    liveRunOf("COMPREHENSIVE_ASSESSMENT");
    const result = await generateDeliverable(null, form("COMPREHENSIVE_ASSESSMENT"));
    expect(result.error).toMatch(/already being generated/);
    expect(mocks.deliverableCreate).not.toHaveBeenCalled();
    expect(mocks.after).not.toHaveBeenCalled();
    expect(mocks.executeRaw).toHaveBeenCalledTimes(1); // engagement advisory lock taken
  });

  it("starts a comprehensive generation, claiming the lease in the create", async () => {
    liveRunOf(null);
    await expect(generateDeliverable(null, form("COMPREHENSIVE_ASSESSMENT"))).resolves.toEqual({ success: true });
    const { data } = mocks.deliverableCreate.mock.calls[0][0];
    expect(data).toMatchObject({ status: "RUNNING", type: "COMPREHENSIVE_ASSESSMENT" });
    expect(typeof data.leaseOwner).toBe("string");
    expect(data.heartbeatAt).toBeInstanceOf(Date);
    expect(mocks.after).toHaveBeenCalledTimes(1);
  });

  it("refuses generate-all while any of its types is live", async () => {
    liveRunOf("EXECUTIVE_SUMMARY");
    const result = await generateAllAssessments(null, form());
    expect(result.error).toMatch(/already being generated/);
    expect(mocks.deliverableCreate).not.toHaveBeenCalled();
    expect(mocks.after).not.toHaveBeenCalled();
  });

  it("generate-all creates every row RUNNING with the lease when nothing is live", async () => {
    liveRunOf(null);
    const result = await generateAllAssessments(null, form());
    expect(result.error).toBeUndefined();
    expect(mocks.deliverableCreate.mock.calls.length).toBeGreaterThan(1);
    for (const [{ data }] of mocks.deliverableCreate.mock.calls) {
      expect(data.status).toBe("RUNNING");
      expect(typeof data.leaseOwner).toBe("string");
    }
  });
});
