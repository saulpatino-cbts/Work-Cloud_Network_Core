import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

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
  deleteBlob: vi.fn(),
  deliverableFindFirst: vi.fn(),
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
        findFirst: rec("deliverable.findFirst", (...a: unknown[]) => mocks.deliverableFindFirst(...a)),
      },
      engagement: {
        findUnique: async () => ({ id: "eng-1", name: "E", clientOrg: "Org" }),
        update: rec("engagement.update", (...a: unknown[]) => mocks.engagementUpdate(...a)),
        updateMany: rec("engagement.updateMany", (...a: unknown[]) => mocks.engagementUpdate(...a)),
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
// CORE #179: the AI engine preflight runs before any claim; the engine is ready here.
vi.mock("@/lib/ai-engine", () => ({ assertAiEngineReady: vi.fn().mockResolvedValue("anthropic") }));
vi.mock("@/lib/storage", () => ({ isBlobStorageAvailable: () => true, STORAGE_UNAVAILABLE_MESSAGE: "storage unavailable" }));
vi.mock("@/lib/blob", () => ({ uploadDeliverable: mocks.upload, deleteBlob: mocks.deleteBlob }));
vi.mock("@/lib/openai", () => ({ generateDeliverableContent: mocks.generateContent }));
vi.mock("@/lib/report-orchestrator", () => ({ generateComprehensiveReport: mocks.generateComprehensive }));
vi.mock("@/lib/api-client", () => ({ apiHeaders: () => ({}) }));
vi.mock("next/cache", () => ({ revalidatePath: vi.fn() }));
vi.mock("next/server", () => ({ after: mocks.after }));

import {
  deleteDeliverable, generateAllAssessments, generateDeliverable,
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
  mocks.deleteBlob.mockResolvedValue(undefined);
  mocks.deliverableFindFirst.mockResolvedValue(null);
  mocks.engagementUpdate.mockResolvedValue({});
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
    expect(tx?.ops).toEqual(["deliverable.updateMany", "engagement.updateMany"]);
    expect(tx?.committed).toBe(true);
    expect(mocks.rootOps).not.toContain("engagement.update");
    expect(mocks.engagementUpdate.mock.calls[0][0]).toEqual({ where: { id: "eng-1", status: { not: "DELIVERED" } }, data: { status: "REVIEW" } });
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
    expect(completionTx()?.ops).toEqual(["deliverable.updateMany", "engagement.updateMany"]);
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
const failedWrites = () =>
  mocks.deliverableUpdateMany.mock.calls.filter(([a]) => (a as { data: { status?: string } }).data.status === "FAILED");

describe("blob cleanup when the completion write throws (PRRT_kwDOUbVS1c7HHnMs)", () => {
  it("comprehensive runner deletes the uploaded blob when completion throws (row never references it)", async () => {
    liveRunOf(null);
    vi.spyOn(console, "error").mockImplementation(() => {});
    await generateDeliverable(null, form("COMPREHENSIVE_ASSESSMENT"));
    mocks.engagementUpdate.mockRejectedValueOnce(new Error("db down"));
    await (mocks.after.mock.calls[0][0] as () => Promise<void>)();
    expect(failedWrites()).toHaveLength(1);
    expect(mocks.deleteBlob).toHaveBeenCalledWith("blob/path.md", "eng-1");
  });

  it("keeps the blob when the row turns out to reference it (ambiguous commit)", async () => {
    liveRunOf(null);
    vi.spyOn(console, "error").mockImplementation(() => {});
    await generateDeliverable(null, form("COMPREHENSIVE_ASSESSMENT"));
    mocks.engagementUpdate.mockRejectedValueOnce(new Error("db down"));
    mocks.deliverableFindFirst.mockResolvedValue({ id: "d-COMPREHENSIVE_ASSESSMENT" });
    await (mocks.after.mock.calls[0][0] as () => Promise<void>)();
    expect(mocks.deleteBlob).not.toHaveBeenCalled();
  });

  it("generate-all single-shot runner deletes the blob when completion throws", async () => {
    liveRunOf(null);
    vi.spyOn(console, "error").mockImplementation(() => {});
    mocks.generateComprehensive.mockRejectedValue(new Error("skip comprehensive"));
    mocks.upload.mockImplementation(async (_e: string, fileName: string) => `blob/${fileName}`);
    mocks.engagementUpdate.mockRejectedValue(new Error("db down"));
    await generateAllAssessments(null, form());
    await (mocks.after.mock.calls[0][0] as () => Promise<void>)();
    expect(mocks.deleteBlob).toHaveBeenCalledTimes(4); // one per single-shot type
    mocks.engagementUpdate.mockReset();
  });
});

describe("single-shot completion throws (PRRT_kwDOUbVS1c7HH4Df)", () => {
  it("marks the still-owned row FAILED, removes the blob and returns an error", async () => {
    liveRunOf(null);
    vi.spyOn(console, "error").mockImplementation(() => {});
    mocks.engagementUpdate.mockRejectedValueOnce(new Error("db down"));
    const result = await generateDeliverable(null, form("EXECUTIVE_SUMMARY"));
    expect(result.error).toMatch(/could not be saved/);
    const [[failed]] = failedWrites();
    expect(failed.where).toMatchObject({ id: "d-EXECUTIVE_SUMMARY", status: "RUNNING" });
    expect(typeof (failed.where as { leaseOwner?: unknown }).leaseOwner).toBe("string");
    expect(mocks.deleteBlob).toHaveBeenCalledWith("blob/path.md", "eng-1");
  });
});

describe("generate-all moves the engagement to REVIEW on completion only (PRRT_kwDOUbVS1c7HH4D2)", () => {
  it("does not touch the engagement at dispatch; each runner commits REVIEW with its completion", async () => {
    liveRunOf(null);
    await generateAllAssessments(null, form());
    expect(mocks.engagementUpdate).not.toHaveBeenCalled();

    await (mocks.after.mock.calls[0][0] as () => Promise<void>)();
    const completions = mocks.txLog.filter((t) => t.ops.includes("engagement.updateMany"));
    expect(completions).toHaveLength(5); // comprehensive + 4 single-shot
    for (const tx of completions) {
      expect(tx.ops).toEqual(["deliverable.updateMany", "engagement.updateMany"]);
      expect(tx.committed).toBe(true);
    }
    expect(mocks.rootOps).not.toContain("engagement.update");
  });

  it("leaves the engagement alone when every runner fails", async () => {
    liveRunOf(null);
    vi.spyOn(console, "error").mockImplementation(() => {});
    mocks.generateComprehensive.mockRejectedValue(new Error("x"));
    mocks.generateContent.mockRejectedValue(new Error("x"));
    await generateAllAssessments(null, form());
    await (mocks.after.mock.calls[0][0] as () => Promise<void>)();
    expect(mocks.engagementUpdate).not.toHaveBeenCalled();
  });
});

describe("encyclopedia editions use the leased claim (PRRT_kwDOUbVS1c7HIWq9)", () => {
  const fetchMock = vi.fn();
  beforeEach(() => {
    vi.stubEnv("CNA_API_INTERNAL_URL", "http://api.internal");
    vi.stubGlobal("fetch", fetchMock);
    fetchMock.mockReset();
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ content: "<html/>" }), { status: 200 }));
  });
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
  });

  it("refuses while a live run of the edition exists, before calling the report API", async () => {
    liveRunOf("ENCYCLOPEDIA_CONDENSED");
    const result = await generateDeliverable(null, form("ENCYCLOPEDIA_CONDENSED"));
    expect(result.error).toMatch(/already being generated/);
    expect(fetchMock).not.toHaveBeenCalled();
    expect(mocks.deliverableCreate).not.toHaveBeenCalled();
  });

  it("claims a leased RUNNING row first, then completes guarded with REVIEW in one transaction", async () => {
    liveRunOf(null);
    fetchMock.mockImplementation(async () => {
      expect(mocks.deliverableCreate).toHaveBeenCalledTimes(1); // claimed before the render
      return new Response(JSON.stringify({ content: "<html/>" }), { status: 200 });
    });
    await expect(generateDeliverable(null, form("ENCYCLOPEDIA_CONDENSED"))).resolves.toEqual({ success: true });
    expect(mocks.deliverableCreate.mock.calls[0][0].data).toMatchObject({ status: "RUNNING", type: "ENCYCLOPEDIA_CONDENSED" });
    expect(completionTx()?.ops).toEqual(["deliverable.updateMany", "engagement.updateMany"]);
    expect(mocks.rootOps).not.toContain("deliverable.create");
  });

  it("removes its own claim when the report API fails", async () => {
    liveRunOf(null);
    vi.spyOn(console, "error").mockImplementation(() => {});
    fetchMock.mockResolvedValue(new Response("nope", { status: 502 }));
    const result = await generateDeliverable(null, form("ENCYCLOPEDIA_EXPANDED"));
    expect(result.error).toMatch(/API error 502/);
    expect(mocks.deliverableDeleteMany.mock.calls[0][0].where).toMatchObject({ id: "d-ENCYCLOPEDIA_EXPANDED", status: "RUNNING" });
  });
});

describe("delete refuses a live generation (PRRT_kwDOUbVS1c7HIqI1)", () => {
  function deleteForm() {
    const f = new FormData();
    f.set("engagementId", "eng-1");
    f.set("deliverableId", "d-1");
    return f;
  }

  it("does not delete a RUNNING row whose lease is current", async () => {
    vi.spyOn(console, "warn").mockImplementation(() => {});
    mocks.deliverableFindFirst.mockResolvedValue({
      blobPath: null, status: "RUNNING", heartbeatAt: new Date(), updatedAt: new Date(),
    });
    await deleteDeliverable(deleteForm());
    expect(mocks.deliverableDeleteMany).not.toHaveBeenCalled();
    expect(mocks.deleteBlob).not.toHaveBeenCalled();
  });

  it("deletes an expired RUNNING row, re-checking deletability in the delete", async () => {
    mocks.deliverableFindFirst.mockResolvedValue({
      blobPath: null, status: "RUNNING", heartbeatAt: new Date(Date.now() - 3_600_000), updatedAt: new Date(0),
    });
    await deleteDeliverable(deleteForm());
    const where = mocks.deliverableDeleteMany.mock.calls[0][0].where as { AND: unknown[] };
    expect(where.AND[0]).toEqual({ id: "d-1", engagementId: "eng-1" });
    expect(where.AND[1]).toMatchObject({ OR: [{ status: { notIn: ["QUEUED", "RUNNING"] } }, expect.anything()] });
  });
});
