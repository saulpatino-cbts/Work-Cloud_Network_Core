import { beforeEach, describe, expect, it, vi } from "vitest";

// CORE #164 (PR #302 review): a second interactive-assessment request must not
// delete the first, still-live RUNNING row (its browser would poll a missing
// id), and the delete/replace of terminal rows must happen inside the same
// per-engagement locked transaction as the duplicate check and the create.

const mocks = vi.hoisted(() => ({
  findMany: vi.fn(),
  create: vi.fn(),
  updateMany: vi.fn(),
  deleteMany: vi.fn(),
  executeRaw: vi.fn(),
  after: vi.fn(),
  /** Per transaction: ops in order. Root-client ops go to rootOps. */
  txOps: [] as string[][],
  rootOps: [] as string[],
}));

vi.mock("@/lib/engagement-authz", () => ({
  authorizeEngagement: vi.fn().mockResolvedValue({ ok: true, userId: "u1" }),
  denialMessage: () => "Access denied.",
  recordRefusedGate: vi.fn(),
}));
vi.mock("@/lib/prisma", () => {
  const client = (log: string[]) => ({
    deliverable: {
      findMany: (...a: unknown[]) => { log.push("findMany"); return mocks.findMany(...a); },
      create: (...a: unknown[]) => { log.push("create"); return mocks.create(...a); },
      updateMany: (...a: unknown[]) => { log.push("updateMany"); return mocks.updateMany(...a); },
      deleteMany: (...a: unknown[]) => { log.push("deleteMany"); return mocks.deleteMany(...a); },
    },
    $executeRaw: (...a: unknown[]) => { log.push("lock"); return mocks.executeRaw(...a); },
  });
  const root = client(mocks.rootOps);
  return {
    prisma: {
      ...root,
      engagement: { findUnique: async () => ({ id: "eng-1", name: "E", clientOrg: "Org" }) },
      finding: { findMany: async () => [{ id: "f1", title: "t", severity: "HIGH" }] },
      ingestedDocument: { findMany: async () => [] },
      cloudCredential: { findMany: async () => [] },
      discoveryJob: { findMany: async () => [] },
      $transaction: async (fn: (t: ReturnType<typeof client>) => unknown) => {
        const ops: string[] = [];
        mocks.txOps.push(ops);
        return fn(client(ops));
      },
    },
  };
});
vi.mock("@/lib/storage", () => ({
  isBlobStorageAvailable: () => true, isPortalPublishingAvailable: () => true,
  PORTAL_UNAVAILABLE_MESSAGE: "portal unavailable", STORAGE_UNAVAILABLE_MESSAGE: "storage unavailable",
}));
vi.mock("@/lib/blob", () => ({ uploadDeliverable: vi.fn(), deleteBlob: vi.fn() }));
vi.mock("@/lib/report-orchestrator", () => ({ generateComprehensiveReport: vi.fn() }));
vi.mock("@/lib/summarize-error", () => ({ sanitizeBackendDetail: (_: unknown, f: string) => f }));
vi.mock("@/lib/api-client", () => ({ apiHeaders: () => ({}) }));
vi.mock("@/lib/audit", () => ({ recordAuditEvent: vi.fn() }));
vi.mock("@/lib/portal-token", () => ({}));
vi.mock("next/cache", () => ({ revalidatePath: vi.fn() }));
vi.mock("next/server", () => ({ after: mocks.after }));

import { createInteractiveAssessment } from "../app/(dashboard)/engagements/[id]/client-deliverables/actions";

type FindManyArgs = { where?: { status?: unknown; AND?: unknown; type?: unknown } };

/** A live RUNNING interactive row exists (or not); nothing is stale. */
function liveInteractive(live: boolean) {
  mocks.findMany.mockImplementation(async (args: FindManyArgs) => {
    if (args?.where?.AND) return []; // reaper: nothing stale
    if (args?.where?.status === "RUNNING") return live ? [{ type: "INTERACTIVE_ASSESSMENT" }] : [];
    return []; // existing deliverables list
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  mocks.txOps.length = 0;
  mocks.rootOps.length = 0;
  mocks.create.mockResolvedValue({ id: "ia-new" });
  mocks.deleteMany.mockResolvedValue({ count: 1 });
  mocks.updateMany.mockResolvedValue({ count: 0 });
});

describe("createInteractiveAssessment — one live generation per engagement", () => {
  it("refuses while a live run exists and deletes nothing", async () => {
    liveInteractive(true);
    const result = await createInteractiveAssessment("eng-1");
    expect(result.error).toMatch(/already being generated/);
    expect(mocks.deleteMany).not.toHaveBeenCalled();
    expect(mocks.create).not.toHaveBeenCalled();
    expect(mocks.after).not.toHaveBeenCalled();
  });

  it("replaces terminal rows and creates the leased row inside one locked transaction", async () => {
    liveInteractive(false);
    await expect(createInteractiveAssessment("eng-1")).resolves.toEqual({ success: true, deliverableId: "ia-new" });

    expect(mocks.rootOps).not.toContain("deleteMany");
    expect(mocks.rootOps).not.toContain("create");
    const tx = mocks.txOps.find((ops) => ops.includes("create"));
    expect(tx?.[0]).toBe("lock");
    // lock → reap → live check → delete terminal → create, all in one transaction
    expect(tx?.indexOf("deleteMany")).toBeGreaterThan(tx!.lastIndexOf("findMany"));
    expect(tx?.indexOf("create")).toBeGreaterThan(tx!.indexOf("deleteMany"));
    // never deletes a RUNNING row, even defensively
    expect(mocks.deleteMany.mock.calls[0][0].where).toEqual({
      engagementId: "eng-1", type: "INTERACTIVE_ASSESSMENT", status: { not: "RUNNING" },
    });
    const { data } = mocks.create.mock.calls[0][0];
    expect(data).toMatchObject({ status: "RUNNING", type: "INTERACTIVE_ASSESSMENT" });
    expect(typeof data.leaseOwner).toBe("string");
  });
});
