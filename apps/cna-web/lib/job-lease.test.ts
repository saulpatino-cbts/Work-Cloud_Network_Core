import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// CORE #164 (T-706): heartbeat leases for deliverables generated under after().

const mocks = vi.hoisted(() => ({
  findMany: vi.fn(),
  updateMany: vi.fn(),
  create: vi.fn(),
  executeRaw: vi.fn(),
  transaction: vi.fn(),
  findFirst: vi.fn(),
  deleteBlob: vi.fn(),
}));

vi.mock("@/lib/blob", () => ({ deleteBlob: mocks.deleteBlob }));

vi.mock("@/lib/prisma", () => {
  const deliverable = {
    findMany: mocks.findMany, updateMany: mocks.updateMany, create: mocks.create, findFirst: mocks.findFirst,
  };
  const tx = { deliverable, $executeRaw: mocks.executeRaw };
  mocks.transaction.mockImplementation(async (fn: (t: typeof tx) => unknown) => fn(tx));
  return { prisma: { deliverable, $transaction: mocks.transaction } };
});

import {
  HEARTBEAT_MS,
  INTERRUPTED_STEP,
  LEASE_MS,
  LEASE_OWNER,
  LEGACY_STALE_MS,
  appendInterruptedStep,
  createDeliverablesExclusive,
  deletableWhere,
  discardBlobUnlessReferenced,
  isLiveGeneration,
  finishDeliverable,
  isLeaseStale,
  leaseClaimFields,
  ownedWhere,
  reapStaleDeliverables,
  staleLeaseWhere,
  withDeliverableHeartbeat,
  writeIfOwned,
} from "./job-lease";

const NOW = new Date("2026-12-21T12:00:00Z");
const ago = (ms: number) => new Date(NOW.getTime() - ms);

beforeEach(() => {
  mocks.findMany.mockReset();
  mocks.updateMany.mockReset();
  mocks.create.mockReset();
  mocks.executeRaw.mockReset();
  mocks.findFirst.mockReset();
  mocks.deleteBlob.mockReset();
  mocks.updateMany.mockResolvedValue({ count: 1 });
});

describe("lease constants", () => {
  it("renews well inside the lease window", () => {
    expect(HEARTBEAT_MS).toBe(30_000);
    expect(LEASE_MS).toBe(180_000);
    expect(LEGACY_STALE_MS).toBe(30 * 60_000);
    expect(LEASE_MS / HEARTBEAT_MS).toBeGreaterThanOrEqual(3);
  });

  it("identifies this process by host, pid and a random suffix", () => {
    expect(LEASE_OWNER).toContain(`:${process.pid}:`);
    expect(leaseClaimFields(NOW)).toEqual({ leaseOwner: LEASE_OWNER, heartbeatAt: NOW });
  });
});

describe("isLeaseStale", () => {
  it("uses the heartbeat when one exists", () => {
    const updatedAt = NOW; // a recent updatedAt must not rescue an expired heartbeat
    expect(isLeaseStale({ status: "RUNNING", heartbeatAt: ago(LEASE_MS + 1), updatedAt }, NOW)).toBe(true);
    expect(isLeaseStale({ status: "RUNNING", heartbeatAt: ago(LEASE_MS - 1), updatedAt }, NOW)).toBe(false);
  });

  it("falls back to updatedAt with the longer legacy window when there is no heartbeat", () => {
    expect(isLeaseStale({ status: "RUNNING", heartbeatAt: null, updatedAt: ago(LEASE_MS + 1) }, NOW)).toBe(false);
    expect(isLeaseStale({ status: "RUNNING", heartbeatAt: null, updatedAt: ago(LEGACY_STALE_MS + 1) }, NOW)).toBe(true);
    expect(isLeaseStale({ status: "QUEUED", heartbeatAt: null, updatedAt: ago(LEGACY_STALE_MS + 1) }, NOW)).toBe(true);
  });

  it("never treats a terminal row as stale", () => {
    for (const status of ["COMPLETED", "FAILED"]) {
      expect(isLeaseStale({ status, heartbeatAt: ago(LEGACY_STALE_MS * 10), updatedAt: ago(LEGACY_STALE_MS * 10) }, NOW)).toBe(false);
    }
  });

  it("matches the Prisma filter used by the reaper", () => {
    expect(staleLeaseWhere(NOW)).toEqual({
      status: { in: ["QUEUED", "RUNNING"] },
      OR: [
        { heartbeatAt: { lt: ago(LEASE_MS) } },
        { heartbeatAt: null, updatedAt: { lt: ago(LEGACY_STALE_MS) } },
      ],
    });
  });
});

describe("appendInterruptedStep", () => {
  it("appends the failed step to an existing log", () => {
    const log = JSON.stringify([{ stepId: "a", label: "A", status: "done" }]);
    expect(JSON.parse(appendInterruptedStep(log))).toEqual([
      { stepId: "a", label: "A", status: "done" },
      INTERRUPTED_STEP,
    ]);
  });

  it("tolerates a null or malformed log", () => {
    expect(JSON.parse(appendInterruptedStep(null))).toEqual([INTERRUPTED_STEP]);
    expect(JSON.parse(appendInterruptedStep("{not json"))).toEqual([INTERRUPTED_STEP]);
    expect(INTERRUPTED_STEP.status).toBe("failed");
  });
});

describe("guarded writes", () => {
  it("finishes only where this owner still holds the RUNNING row", async () => {
    await expect(finishDeliverable("d1", "COMPLETED", { content: "x" })).resolves.toBe(true);
    expect(mocks.updateMany).toHaveBeenCalledWith({
      where: { id: "d1", status: "RUNNING", leaseOwner: LEASE_OWNER },
      data: { content: "x", status: "COMPLETED" },
    });
    expect(ownedWhere("d1")).toEqual({ id: "d1", status: "RUNNING", leaseOwner: LEASE_OWNER });
  });

  it("reports a lost lease instead of overwriting", async () => {
    mocks.updateMany.mockResolvedValue({ count: 0 });
    await expect(finishDeliverable("d1", "FAILED")).resolves.toBe(false);
    await expect(writeIfOwned("d1", { progressLog: "[]" })).resolves.toBe(false);
  });
});

describe("reapStaleDeliverables", () => {
  it("fails stale rows, re-checking the stale predicate on each write", async () => {
    mocks.findMany.mockResolvedValue([{ id: "d1", progressLog: "[]" }]);
    const reaped = await reapStaleDeliverables({ engagementId: "eng" }, undefined, NOW);
    expect(reaped).toBe(1);
    expect(mocks.findMany).toHaveBeenCalledWith({
      where: { AND: [{ engagementId: "eng" }, staleLeaseWhere(NOW)] },
      select: { id: true, progressLog: true },
    });
    expect(mocks.updateMany).toHaveBeenCalledWith({
      where: { AND: [{ id: "d1" }, staleLeaseWhere(NOW)] },
      data: { status: "FAILED", progressLog: JSON.stringify([INTERRUPTED_STEP]) },
    });
  });

  it("does not count a row that heartbeat in between", async () => {
    mocks.findMany.mockResolvedValue([{ id: "d1", progressLog: null }]);
    mocks.updateMany.mockResolvedValue({ count: 0 });
    await expect(reapStaleDeliverables({ id: "d1" }, undefined, NOW)).resolves.toBe(0);
  });
});

describe("withDeliverableHeartbeat", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("renews heartbeatAt under the owner predicate and clears the interval when done", async () => {
    let finish!: () => void;
    const work = new Promise<void>((resolve) => { finish = resolve; });
    const run = withDeliverableHeartbeat("d1", () => work);

    await vi.advanceTimersByTimeAsync(HEARTBEAT_MS);
    expect(mocks.updateMany).toHaveBeenCalledTimes(1);
    expect(mocks.updateMany.mock.calls[0][0].where).toEqual(ownedWhere("d1"));
    expect(mocks.updateMany.mock.calls[0][0].data.heartbeatAt).toBeInstanceOf(Date);

    finish();
    await run;
    await vi.advanceTimersByTimeAsync(HEARTBEAT_MS * 3);
    expect(mocks.updateMany).toHaveBeenCalledTimes(1);
  });

  it("stops renewing once the row is no longer owned", async () => {
    mocks.updateMany.mockResolvedValue({ count: 0 });
    let finish!: () => void;
    const work = new Promise<void>((resolve) => { finish = resolve; });
    const run = withDeliverableHeartbeat("d1", () => work);
    await vi.advanceTimersByTimeAsync(HEARTBEAT_MS * 4);
    expect(mocks.updateMany).toHaveBeenCalledTimes(1);
    finish();
    await run;
  });

  it("clears the interval when the work throws", async () => {
    await expect(withDeliverableHeartbeat("d1", async () => { throw new Error("boom"); })).rejects.toThrow("boom");
    await vi.advanceTimersByTimeAsync(HEARTBEAT_MS * 2);
    expect(mocks.updateMany).not.toHaveBeenCalled();
  });
});

describe("createDeliverablesExclusive", () => {
  it("takes the engagement advisory lock, reaps, then refuses while a live run exists", async () => {
    mocks.findMany
      .mockResolvedValueOnce([]) // reaper: nothing stale
      .mockResolvedValueOnce([{ type: "COMPREHENSIVE_ASSESSMENT" }]); // live RUNNING row
    const create = vi.fn();
    const result = await createDeliverablesExclusive("eng-1", ["COMPREHENSIVE_ASSESSMENT"], create);

    expect(result).toEqual({ ok: false, busyTypes: ["COMPREHENSIVE_ASSESSMENT"] });
    expect(create).not.toHaveBeenCalled();
    const [strings, ...values] = mocks.executeRaw.mock.calls[0];
    expect((strings as string[]).join("?")).toContain("pg_advisory_xact_lock(hashtext(?))");
    expect(values).toEqual(["eng-1"]); // bound parameter, not interpolated
    expect(mocks.findMany.mock.calls[1][0].where).toEqual({
      engagementId: "eng-1", type: { in: ["COMPREHENSIVE_ASSESSMENT"] }, status: "RUNNING",
    });
  });

  it("creates when no live run of the guarded types exists", async () => {
    mocks.findMany.mockResolvedValue([]);
    const result = await createDeliverablesExclusive("eng-1", ["COMPREHENSIVE_ASSESSMENT"], async () => "row");
    expect(result).toEqual({ ok: true, value: "row" });
  });
});

describe("withDeliverableHeartbeat — serialised renewals (review PRRT_kwDOUbVS1c7HHnL5)", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("never starts a renewal while the previous one is still in flight", async () => {
    let settle: (v: { count: number }) => void = () => {};
    mocks.updateMany.mockImplementationOnce(() => new Promise((resolve) => { settle = resolve; }));
    let finish: () => void = () => {};
    const run = withDeliverableHeartbeat("d1", () => new Promise<void>((resolve) => { finish = resolve; }));

    // The first UPDATE hangs; several intervals pass — no overlapping second write.
    await vi.advanceTimersByTimeAsync(HEARTBEAT_MS * 4);
    expect(mocks.updateMany).toHaveBeenCalledTimes(1);

    // Once it settles, the next renewal is scheduled a full HEARTBEAT_MS later.
    settle({ count: 1 });
    await vi.advanceTimersByTimeAsync(HEARTBEAT_MS - 1);
    expect(mocks.updateMany).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(mocks.updateMany).toHaveBeenCalledTimes(2);

    finish();
    await run;
    await vi.advanceTimersByTimeAsync(HEARTBEAT_MS * 3);
    expect(mocks.updateMany).toHaveBeenCalledTimes(2);
  });

  it("does not schedule another renewal when an in-flight one settles after the work finished", async () => {
    let settle: (v: { count: number }) => void = () => {};
    mocks.updateMany.mockImplementationOnce(() => new Promise((resolve) => { settle = resolve; }));
    let finish: () => void = () => {};
    const run = withDeliverableHeartbeat("d1", () => new Promise<void>((resolve) => { finish = resolve; }));
    await vi.advanceTimersByTimeAsync(HEARTBEAT_MS);
    finish();
    await run;
    settle({ count: 1 });
    await vi.advanceTimersByTimeAsync(HEARTBEAT_MS * 3);
    expect(mocks.updateMany).toHaveBeenCalledTimes(1);
  });
});

describe("delete guard (review PRRT_kwDOUbVS1c7HIqI1)", () => {
  it("treats an unexpired in-flight row as live and an expired or terminal one as deletable", () => {
    expect(isLiveGeneration({ status: "RUNNING", heartbeatAt: ago(1_000), updatedAt: ago(1_000) }, NOW)).toBe(true);
    expect(isLiveGeneration({ status: "RUNNING", heartbeatAt: ago(LEASE_MS + 1), updatedAt: NOW }, NOW)).toBe(false);
    expect(isLiveGeneration({ status: "RUNNING", heartbeatAt: null, updatedAt: ago(LEGACY_STALE_MS + 1) }, NOW)).toBe(false);
    expect(isLiveGeneration({ status: "COMPLETED", heartbeatAt: NOW, updatedAt: NOW }, NOW)).toBe(false);
  });

  it("deletes only terminal rows or rows matching the stale-lease predicate", () => {
    expect(deletableWhere(NOW)).toEqual({ OR: [{ status: { notIn: ["QUEUED", "RUNNING"] } }, staleLeaseWhere(NOW)] });
  });
});

describe("discardBlobUnlessReferenced", () => {
  it("deletes the blob when no row references it (completion rolled back)", async () => {
    mocks.findFirst.mockResolvedValue(null);
    await discardBlobUnlessReferenced("d1", "deliverables/eng-1/x.md", "eng-1");
    expect(mocks.findFirst).toHaveBeenCalledWith({ where: { id: "d1", blobPath: "deliverables/eng-1/x.md" }, select: { id: true } });
    expect(mocks.deleteBlob).toHaveBeenCalledWith("deliverables/eng-1/x.md", "eng-1");
  });

  it("keeps the blob when the row references it (an ambiguous commit landed)", async () => {
    mocks.findFirst.mockResolvedValue({ id: "d1" });
    await discardBlobUnlessReferenced("d1", "deliverables/eng-1/x.md", "eng-1");
    expect(mocks.deleteBlob).not.toHaveBeenCalled();
  });
});
