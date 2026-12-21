import { beforeEach, describe, expect, it, vi } from "vitest";

// CORE #164 (T-706): generateDeliverable(COMPREHENSIVE_ASSESSMENT) and
// generateAllAssessments must not start a second live generation of the same
// type for the same engagement.

const mocks = vi.hoisted(() => ({
  deliverableFindMany: vi.fn(),
  deliverableCreate: vi.fn(),
  deliverableUpdateMany: vi.fn(),
  deliverableDeleteMany: vi.fn(),
  engagementUpdate: vi.fn(),
  executeRaw: vi.fn(),
  after: vi.fn(),
  generateContent: vi.fn(),
  generateComprehensive: vi.fn(),
  upload: vi.fn(),
  /** One entry per $transaction: every op it ran, and whether it committed. */
  txLog: [] as { ops: string[]; committed: boolean }[],
  /** Ops run on the root client, outside any transaction. */
  rootOps: [] as string[],
}));

vi.mock("@/lib/engagement-authz", () => ({
  authorizeEngagement: vi.fn().mockResolvedValue({ ok: true, userId: "u1" }),
  denialMessage: () => "Access denied.",
}));
vi.mock("@/lib/prisma", () => {
  // Each client records the ops it ran into `log`, so tests can tell a write
  // made inside a transaction from one made on the root client.
  const client = (log: string[]) => {
    const rec = <A extends unknown[], R>(name: string, fn: (...a: A) => R) =>
      (...a: A) => { log.push(name); return fn(...a); };
    return {
      deliverable: {
        findMany: rec("deliverable.findMany", (...a: unknown[]) => mocks.deliverableFindMany(...a)),
        create: rec("deliverable.create", (...a: unknown[]) => mocks.deliverableCreate(...a)),
        updateMany: rec("deliverable.updateMany", (...a: unknown[]) => mocks.deliverableUpdateMany(...a)),
        deleteMany: rec("deliverable.deleteMany", (...a: unknown[]) => mocks.deliverableDeleteMany(...a)),
      },
      engagement: {
        findUnique: async () => ({ id: "eng-1", name: "E", clientOrg: "Org" }),
        update: rec("engagement.update", (...a: unknown[]) => mocks.engagementUpdate(...a)),
      },
      $executeRaw: rec("lock", (...a: unknown[]) => mocks.executeRaw(...a)),
    };
  };
  const root = client(mocks.rootOps);
  return {
    prisma: {
      ...root,
      finding: { findMany: vi.fn().mockResolvedValue([{ id: "f1", title: "t", severity: "HIGH" }]) },
      ingestedDocument: { findMany: vi.fn().mockResolvedValue([]) },
      cloudCredential: { findMany: vi.fn().mockResolvedValue([]) },
      discoveryJob: { findMany: vi.fn().mockResolvedValue([]) },
      $transaction: async (fn: (t: ReturnType<typeof client>) => unknown) => {
        const entry = { ops: [] as string[], committed: false };
        mocks.txLog.push(entry);
        const result = await fn(client(entry.ops)); // a throw propagates = rollback
        entry.committed = true;
        return result;
      },
    },
  };
});
vi.mock("@/lib/rate-limit", () => ({ checkRateLimit: vi.fn().mockResolvedValue(true) }));
vi.mock("@/lib/storage", () => ({ isBlobStorageAvailable: () => true, STORAGE_UNAVAILABLE_MESSAGE: "storage unavailable" }));
vi.mock("@/lib/blob", () => ({ uploadDeliverable: mocks.upload, deleteBlob: vi.fn().mockResolvedValue(undefined) }));
vi.mock("@/lib/openai", () => ({ generateDeliverableContent: mocks.generateContent }));
vi.mock("@/lib/report-orchestrator", () => ({ generateComprehensiveReport: mocks.generateComprehensive }));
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
  mocks.txLog.length = 0;
  mocks.rootOps.length = 0;
  mocks.deliverableCreate.mockImplementation(async ({ data }: { data: { type: string } }) => ({ id: `d-${data.type}` }));
  mocks.deliverableUpdateMany.mockResolvedValue({ count: 1 });
  mocks.deliverableDeleteMany.mockResolvedValue({ count: 1 });
  mocks.generateContent.mockResolvedValue("# body");
  mocks.generateComprehensive.mockResolvedValue("# report");
  mocks.upload.mockResolvedValue("blob/path.md");
});

/** The transaction that wrote the guarded COMPLETED, if any. */
const completionTx = () =>
  mocks.txLog.find((t) => t.ops.includes("deliverable.updateMany") && !t.ops.includes("lock"));
const completedWrites = () =>
  mocks.deliverableUpdateMany.mock.calls.filter(([a]) => (a as { data: { status?: string } }).data.status === "COMPLETED");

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

describe("single-shot types share the duplicate guard (review finding 3)", () => {
  it("refuses EXECUTIVE_SUMMARY while a live run of that type exists, before calling AI", async () => {
    liveRunOf("EXECUTIVE_SUMMARY");
    const result = await generateDeliverable(null, form("EXECUTIVE_SUMMARY"));
    expect(result.error).toMatch(/already being generated/);
    expect(mocks.generateContent).not.toHaveBeenCalled();
    expect(mocks.deliverableCreate).not.toHaveBeenCalled();
    expect(mocks.txLog[0].ops.slice(0, 2)).toEqual(["lock", "deliverable.findMany"]); // locked, stale reaped first
  });

  it("claims a leased RUNNING row before calling AI, then finishes it guarded", async () => {
    liveRunOf(null);
    mocks.generateContent.mockImplementation(async () => {
      expect(mocks.deliverableCreate).toHaveBeenCalledTimes(1); // claimed first
      return "# body";
    });
    await expect(generateDeliverable(null, form("EXECUTIVE_SUMMARY"))).resolves.toEqual({ success: true });
    const { data } = mocks.deliverableCreate.mock.calls[0][0];
    expect(data).toMatchObject({ status: "RUNNING", type: "EXECUTIVE_SUMMARY" });
    expect(typeof data.leaseOwner).toBe("string");
    expect(completedWrites()[0][0].where).toMatchObject({ id: "d-EXECUTIVE_SUMMARY", status: "RUNNING" });
  });

  it("removes its own claim when AI generation fails (no stray row)", async () => {
    liveRunOf(null);
    mocks.generateContent.mockRejectedValue(new Error("boom"));
    vi.spyOn(console, "error").mockImplementation(() => {});
    const result = await generateDeliverable(null, form("EXECUTIVE_SUMMARY"));
    expect(result.error).toMatch(/AI generation failed/);
    expect(mocks.deliverableDeleteMany.mock.calls[0][0].where).toMatchObject({ id: "d-EXECUTIVE_SUMMARY", status: "RUNNING" });
    expect(mocks.engagementUpdate).not.toHaveBeenCalled();
  });
});

describe("completion and engagement → REVIEW commit together (review finding 2)", () => {
  it("single-shot: guarded COMPLETED and REVIEW run in one transaction, not on the root client", async () => {
    liveRunOf(null);
    await generateDeliverable(null, form("EXECUTIVE_SUMMARY"));
    const tx = completionTx();
    expect(tx?.ops).toEqual(["deliverable.updateMany", "engagement.update"]);
    expect(tx?.committed).toBe(true);
    expect(mocks.rootOps).not.toContain("engagement.update");
    expect(mocks.engagementUpdate.mock.calls[0][0]).toEqual({ where: { id: "eng-1" }, data: { status: "REVIEW" } });
  });

  it("single-shot: a lost lease (0 rows) rolls back and never touches the engagement", async () => {
    liveRunOf(null);
    mocks.deliverableUpdateMany.mockResolvedValue({ count: 0 });
    const result = await generateDeliverable(null, form("EXECUTIVE_SUMMARY"));
    expect(result.error).toMatch(/interrupted/);
    expect(mocks.engagementUpdate).not.toHaveBeenCalled();
    expect(completionTx()?.committed).toBe(false);
  });

  it("comprehensive runner: COMPLETED and REVIEW in one transaction; lost lease skips REVIEW", async () => {
    liveRunOf(null);
    await generateDeliverable(null, form("COMPREHENSIVE_ASSESSMENT"));
    const run = mocks.after.mock.calls[0][0] as () => Promise<void>;
    await run();
    expect(completionTx()?.ops).toEqual(["deliverable.updateMany", "engagement.update"]);
    expect(mocks.rootOps).not.toContain("engagement.update");

    vi.clearAllMocks();
    mocks.txLog.length = 0;
    mocks.rootOps.length = 0;
    mocks.generateComprehensive.mockResolvedValue("# report");
    mocks.upload.mockResolvedValue("blob/path.md");
    mocks.deliverableUpdateMany.mockResolvedValue({ count: 0 });
    await run();
    expect(mocks.engagementUpdate).not.toHaveBeenCalled();
  });
});