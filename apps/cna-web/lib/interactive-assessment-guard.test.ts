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
  findFirst: vi.fn(),
  upload: vi.fn(),
  deleteBlob: vi.fn(),
  generate: vi.fn(),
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
      findFirst: (...a: unknown[]) => { log.push("findFirst"); return mocks.findFirst(...a); },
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
vi.mock("@/lib/blob", () => ({ uploadDeliverable: mocks.upload, deleteBlob: mocks.deleteBlob }));
// CORE #179: the throttle and AI engine preflight run before the claim; both pass here.
vi.mock("@/lib/rate-limit", () => ({ checkRateLimit: vi.fn().mockResolvedValue(true) }));
vi.mock("@/lib/ai-engine", () => ({ assertAiEngineReady: vi.fn().mockResolvedValue("anthropic") }));
vi.mock("@/lib/report-orchestrator", () => ({ generateComprehensiveReport: mocks.generate }));
vi.mock("@/lib/summarize-error", () => ({ sanitizeBackendDetail: (_: unknown, f: string) => f }));
vi.mock("@/lib/api-client", () => ({ apiHeaders: () => ({}) }));
vi.mock("@/lib/audit", () => ({ recordAuditEvent: vi.fn() }));
vi.mock("@/lib/portal-token", () => ({}));
vi.mock("next/cache", () => ({ revalidatePath: vi.fn() }));
vi.mock("next/server", () => ({ after: mocks.after }));

import { createInteractiveAssessment, deleteDeliverableFromPortal } from "../app/(dashboard)/engagements/[id]/client-deliverables/actions";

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
  mocks.findFirst.mockResolvedValue(null);
  mocks.upload.mockResolvedValue("deliverables/eng-1/ia.md");
  mocks.deleteBlob.mockResolvedValue(undefined);
  mocks.generate.mockResolvedValue("# report");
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
    // never deletes a RUNNING row, even defensively — and (CORE #310) never the
    // published, completed assessment, which stays until its replacement completes
    expect(mocks.deleteMany.mock.calls[0][0].where).toEqual({
      engagementId: "eng-1", type: "INTERACTIVE_ASSESSMENT", status: { not: "RUNNING" },
      NOT: { status: "COMPLETED", publishedAt: { not: null } },
    });
    const { data } = mocks.create.mock.calls[0][0];
    expect(data).toMatchObject({ status: "RUNNING", type: "INTERACTIVE_ASSESSMENT" });
    // The replacement starts unpublished.
    expect(data.publishedAt).toBeUndefined();
    expect(typeof data.leaseOwner).toBe("string");
  });
});

// CORE #310. A stateful in-memory Deliverable table: every findMany, updateMany,
// deleteMany and create below evaluates its real `where` (including NOT, AND,
// OR, not / in / notIn / lt), so these tests assert which rows SURVIVE, not the
// shape of a query. Against the pre-#310 code they fail: its create-time delete
// removed the published row before generation started.
type Row = Record<string, unknown> & { id: string };

type Cond = { not?: unknown; in?: unknown[]; notIn?: unknown[]; lt?: Date; gt?: Date };

const OPERATORS: Record<keyof Cond, (value: unknown, operand: never) => boolean> = {
  not: (value, operand) => value !== operand,
  in: (value, operand: unknown[]) => operand.includes(value),
  notIn: (value, operand: unknown[]) => !operand.includes(value),
  lt: (value, operand: Date) => value instanceof Date && value < operand,
  gt: (value, operand: Date) => value instanceof Date && value > operand,
};

function matchesCondition(value: unknown, cond: unknown): boolean {
  if (cond === null || typeof cond !== "object" || cond instanceof Date) return value === cond;
  return Object.entries(cond as Cond).every(([op, operand]) =>
    OPERATORS[op as keyof Cond](value, operand as never),
  );
}

function matches(row: Row, where: Record<string, unknown> | undefined): boolean {
  return Object.entries(where ?? {}).every(([key, cond]) => {
    const clauses = (Array.isArray(cond) ? cond : [cond]) as Record<string, unknown>[];
    if (key === "AND") return clauses.every((w) => matches(row, w));
    if (key === "OR") return clauses.some((w) => matches(row, w));
    if (key === "NOT") return clauses.every((w) => !matches(row, w));
    return matchesCondition(row[key] ?? null, cond);
  });
}

describe("regeneration keeps the published assessment until its replacement completes (CORE #310)", () => {
  const PUBLISHED_BLOB = "deliverables/eng-1/published.md";
  let table: Row[];

  function seedTable() {
    const now = new Date();
    table = [
      { id: "ia-published", engagementId: "eng-1", type: "INTERACTIVE_ASSESSMENT", status: "COMPLETED",
        publishedAt: now, blobPath: PUBLISHED_BLOB, heartbeatAt: now, updatedAt: now },
      // An earlier failed attempt, from an image that published at creation.
      { id: "ia-failed", engagementId: "eng-1", type: "INTERACTIVE_ASSESSMENT", status: "FAILED",
        publishedAt: now, blobPath: null, heartbeatAt: now, updatedAt: now },
    ];
    type Args = { where?: Record<string, unknown>; data?: Record<string, unknown> };
    mocks.findMany.mockImplementation(async ({ where }: Args) => table.filter((r) => matches(r, where)));
    mocks.findFirst.mockImplementation(async ({ where }: Args) => table.find((r) => matches(r, where)) ?? null);
    mocks.create.mockImplementation(async ({ data }: Args) => {
      const row = { id: "ia-new", publishedAt: null, blobPath: null, updatedAt: new Date(), ...data } as Row;
      table.push(row);
      return row;
    });
    mocks.updateMany.mockImplementation(async ({ where, data }: Args) => {
      const hit = table.filter((r) => matches(r, where));
      for (const r of hit) Object.assign(r, data);
      return { count: hit.length };
    });
    mocks.deleteMany.mockImplementation(async ({ where }: Args) => {
      const before = table.length;
      table = table.filter((r) => !matches(r, where));
      return { count: before - table.length };
    });
  }

  async function regenerate() {
    seedTable();
    await expect(createInteractiveAssessment("eng-1")).resolves.toEqual({ success: true, deliverableId: "ia-new" });
    // Creation alone: the published row is untouched and the replacement is unpublished.
    expect(table.find((r) => r.id === "ia-published")).toMatchObject({ status: "COMPLETED", publishedAt: expect.any(Date) });
    expect(table.find((r) => r.id === "ia-new")).toMatchObject({ status: "RUNNING", publishedAt: null });
    expect(table.find((r) => r.id === "ia-failed")).toBeUndefined();
    await (mocks.after.mock.calls[0][0] as () => Promise<void>)();
  }

  it("a failed regeneration leaves the published assessment and its blob intact", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    mocks.generate.mockRejectedValue(new Error("provider down"));
    await regenerate();
    expect(table.find((r) => r.id === "ia-published")).toMatchObject({
      status: "COMPLETED", publishedAt: expect.any(Date), blobPath: PUBLISHED_BLOB,
    });
    expect(table.find((r) => r.id === "ia-new")).toMatchObject({ status: "FAILED", publishedAt: null });
    expect(mocks.deleteBlob).not.toHaveBeenCalledWith(PUBLISHED_BLOB, "eng-1");
  });

  it("a provider outage the orchestrator turns into placeholders does not displace it", async () => {
    // generateComprehensiveReport resolves with placeholder sections when every
    // AI call fails; its progress callback is the only signal (CORE #310 review).
    mocks.generate.mockImplementation(async (_ctx: unknown, onProgress: (u: object) => Promise<void>) => {
      await onProgress({ stepId: "s1", label: "Identity", status: "failed" });
      await onProgress({ stepId: "executive", label: "Executive Summary", status: "failed" });
      return "# placeholders";
    });
    await regenerate();
    expect(table.find((r) => r.id === "ia-published")).toMatchObject({
      status: "COMPLETED", publishedAt: expect.any(Date), blobPath: PUBLISHED_BLOB,
    });
    expect(table.find((r) => r.id === "ia-new")).toMatchObject({ status: "FAILED", publishedAt: null });
    expect(String(table.find((r) => r.id === "ia-new")!.progressLog)).toContain("2 section(s) failed");
    expect(mocks.upload).not.toHaveBeenCalled();
    expect(mocks.deleteBlob).not.toHaveBeenCalled();
  });

  it("a completed regeneration replaces it in one transaction, then removes the old blob", async () => {
    await regenerate();
    expect(table.map((r) => r.id)).toEqual(["ia-new"]);
    expect(table[0]).toMatchObject({
      status: "COMPLETED", publishedAt: expect.any(Date), publishedBy: "u1", blobPath: "deliverables/eng-1/ia.md",
    });
    const swap = mocks.txOps.find((ops) => ops.join() === "updateMany,findMany,deleteMany");
    expect(swap, "publish + delete run in one transaction").toBeDefined();
    expect(mocks.deleteBlob).toHaveBeenCalledWith(PUBLISHED_BLOB, "eng-1");
    expect(mocks.deleteBlob).not.toHaveBeenCalledWith("deliverables/eng-1/ia.md", "eng-1");
  });

  it("a lease lost before completion leaves the published assessment and discards only the new blob", async () => {
    vi.spyOn(console, "warn").mockImplementation(() => {});
    mocks.generate.mockImplementation(async () => {
      // Another process took the row over (or the reaper failed it) mid-run.
      table.find((r) => r.id === "ia-new")!.leaseOwner = "someone-else";
      return "# report";
    });
    await regenerate();
    expect(table.find((r) => r.id === "ia-published")).toMatchObject({ status: "COMPLETED", publishedAt: expect.any(Date) });
    expect(mocks.deleteBlob).toHaveBeenCalledTimes(1);
    expect(mocks.deleteBlob).toHaveBeenCalledWith("deliverables/eng-1/ia.md", "eng-1");
  });
});

type UpdateArgs = { where: Record<string, unknown>; data: { status?: string } };

describe("interactive runner — blob cleanup when completion throws (PRRT_kwDOUbVS1c7HIqJn)", () => {
  async function runBackground() {
    liveInteractive(false);
    await createInteractiveAssessment("eng-1");
    await (mocks.after.mock.calls[0][0] as () => Promise<void>)();
  }

  it("deletes the uploaded blob and fails the row when the guarded COMPLETED write throws", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    mocks.updateMany.mockImplementation(async ({ data }: UpdateArgs) => {
      if (data.status === "COMPLETED") throw new Error("db down");
      return { count: 1 };
    });
    await runBackground();
    const failed = mocks.updateMany.mock.calls.find(([a]) => (a as UpdateArgs).data.status === "FAILED");
    expect(failed?.[0].where).toMatchObject({ id: "ia-new", status: "RUNNING" });
    expect(mocks.findFirst).toHaveBeenCalledWith({ where: { id: "ia-new", blobPath: "deliverables/eng-1/ia.md" }, select: { id: true } });
    expect(mocks.deleteBlob).toHaveBeenCalledWith("deliverables/eng-1/ia.md", "eng-1");
  });

  it("keeps the blob on a normal completion", async () => {
    mocks.updateMany.mockResolvedValue({ count: 1 });
    await runBackground();
    expect(mocks.deleteBlob).not.toHaveBeenCalled();
  });
});

describe("portal delete refuses a live generation (PRRT_kwDOUbVS1c7HIqI1)", () => {
  function deleteForm() {
    const f = new FormData();
    f.set("engagementId", "eng-1");
    f.set("deliverableId", "ia-1");
    return f;
  }

  it("does not delete a RUNNING interactive row whose lease is current", async () => {
    vi.spyOn(console, "warn").mockImplementation(() => {});
    mocks.findFirst.mockResolvedValue({
      blobPath: null, status: "RUNNING", heartbeatAt: new Date(), updatedAt: new Date(),
    });
    await deleteDeliverableFromPortal(deleteForm());
    expect(mocks.deleteMany).not.toHaveBeenCalled();
  });

  it("deletes a terminal row, re-checking deletability in the delete", async () => {
    mocks.findFirst.mockResolvedValue({
      blobPath: "deliverables/eng-1/ia.md", status: "COMPLETED", heartbeatAt: new Date(), updatedAt: new Date(),
    });
    await deleteDeliverableFromPortal(deleteForm());
    expect(mocks.deleteBlob).toHaveBeenCalledWith("deliverables/eng-1/ia.md", "eng-1");
    const where = mocks.deleteMany.mock.calls[0][0].where as { AND: unknown[] };
    expect(where.AND[0]).toEqual({ id: "ia-1", engagementId: "eng-1" });
    expect(where.AND[1]).toMatchObject({ OR: [{ status: { notIn: ["QUEUED", "RUNNING"] } }, expect.anything()] });
  });
});
