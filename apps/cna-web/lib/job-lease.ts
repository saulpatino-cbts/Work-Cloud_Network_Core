import { hostname } from "node:os";
import { randomUUID } from "node:crypto";
import type { DeliverableStatus, DeliverableType, Prisma } from "@prisma/client";
import { prisma } from "@/lib/prisma";
import { deleteBlob } from "@/lib/blob";
import { INTERRUPTED_STEP_ID } from "@/lib/deliverable-failure";

// CORE #164 (T-706): heartbeat lease for deliverables generated under
// next/server after() in the web process. The runner that created the row owns
// it (`leaseOwner`), renews `heartbeatAt` every HEARTBEAT_MS, and is the only
// writer allowed to move it out of RUNNING. A row whose lease has expired has no
// live owner (the process restarted or crashed) and is reaped to FAILED, so the
// polling UI always reaches a terminal state.

/** How often a live runner renews its lease. */
export const HEARTBEAT_MS = 30_000;
/** A RUNNING row whose heartbeat is older than this has no live owner. */
export const LEASE_MS = 180_000;
/** Rows written by an image older than the lease (heartbeatAt null) fall back to updatedAt. */
export const LEGACY_STALE_MS = 30 * 60_000;

/** Statuses a generation can be "in flight" in. */
export const IN_FLIGHT_STATUSES: DeliverableStatus[] = ["QUEUED", "RUNNING"];

/** The step appended to a reaped row's progress log; the UI renders `label`. */
export const INTERRUPTED_STEP = {
  stepId: INTERRUPTED_STEP_ID,
  label: "Generation was interrupted — generate again.",
  status: "failed",
} as const;

/** Identity of this process for the lifetime of the module: host, pid and a random suffix. */
export const LEASE_OWNER = `${hostname()}:${process.pid}:${randomUUID().slice(0, 8)}`;

/** The client surface the lease functions use; a transaction client satisfies it. */
type DeliverableDb = Pick<Prisma.TransactionClient, "deliverable">;

// ─── Pure decision logic (no database) ───────────────────────────────────────

export interface LeaseRow {
  status: DeliverableStatus | string;
  heartbeatAt: Date | null;
  updatedAt: Date;
}

/**
 * True when an in-flight row has no live owner: its heartbeat expired, or it
 * predates the lease (no heartbeat) and has not been touched for LEGACY_STALE_MS.
 */
export function isLeaseStale(row: LeaseRow, now: Date = new Date()): boolean {
  if (!IN_FLIGHT_STATUSES.includes(row.status as DeliverableStatus)) return false;
  if (row.heartbeatAt) return row.heartbeatAt.getTime() < now.getTime() - LEASE_MS;
  return row.updatedAt.getTime() < now.getTime() - LEGACY_STALE_MS;
}

/** The same predicate as isLeaseStale, as a Prisma filter, so the write re-checks it. */
export function staleLeaseWhere(now: Date = new Date()): Prisma.DeliverableWhereInput {
  return {
    status: { in: IN_FLIGHT_STATUSES },
    OR: [
      { heartbeatAt: { lt: new Date(now.getTime() - LEASE_MS) } },
      { heartbeatAt: null, updatedAt: { lt: new Date(now.getTime() - LEGACY_STALE_MS) } },
    ],
  };
}

/**
 * Rows a user may delete: anything not in flight, or an in-flight row whose
 * lease has expired (no live owner). A live generation is never deleted under
 * its runner — deleting it would free the duplicate guard for a second run.
 */
export function deletableWhere(now: Date = new Date()): Prisma.DeliverableWhereInput {
  return { OR: [{ status: { notIn: IN_FLIGHT_STATUSES } }, staleLeaseWhere(now)] };
}

/** Pure: true when the row is a live (owned, unexpired) generation that must not be deleted. */
export function isLiveGeneration(row: LeaseRow, now: Date = new Date()): boolean {
  return IN_FLIGHT_STATUSES.includes(row.status as DeliverableStatus) && !isLeaseStale(row, now);
}

/** Shown when a delete targets a generation that is still running. */
export const DELETE_LIVE_GENERATION_MESSAGE =
  "This deliverable is still being generated. Wait for it to finish (or be marked interrupted), then delete it.";

/** progressLog with the interrupted step appended; tolerates a missing or malformed log. */
export function appendInterruptedStep(progressLog: string | null): string {
  let steps: unknown[] = [];
  if (progressLog) {
    try {
      const parsed: unknown = JSON.parse(progressLog);
      if (Array.isArray(parsed)) steps = parsed;
    } catch {
      /* malformed log — start a fresh one */
    }
  }
  return JSON.stringify([...steps, INTERRUPTED_STEP]);
}

/** The predicate every lease-holder write uses: only the live owner may write. */
export function ownedWhere(id: string, owner: string = LEASE_OWNER): Prisma.DeliverableWhereInput {
  return { id, status: "RUNNING", leaseOwner: owner };
}

/** Fields that claim a row for this process; spread into the create. */
export function leaseClaimFields(now: Date = new Date()): { leaseOwner: string; heartbeatAt: Date } {
  return { leaseOwner: LEASE_OWNER, heartbeatAt: now };
}

// ─── Database operations ─────────────────────────────────────────────────────

/**
 * Mark every in-flight deliverable matching `where` whose lease has expired as
 * FAILED with an "interrupted" step. Each write re-applies the stale predicate,
 * so a row whose owner heartbeats in between is left alone. Returns the count.
 */
export async function reapStaleDeliverables(
  where: Prisma.DeliverableWhereInput,
  db: DeliverableDb = prisma,
  now: Date = new Date(),
): Promise<number> {
  const stale = await db.deliverable.findMany({
    where: { AND: [where, staleLeaseWhere(now)] },
    select: { id: true, progressLog: true },
  });
  let reaped = 0;
  for (const row of stale) {
    const res = await db.deliverable.updateMany({
      where: { AND: [{ id: row.id }, staleLeaseWhere(now)] },
      data: { status: "FAILED", progressLog: appendInterruptedStep(row.progressLog) },
    });
    reaped += res.count;
  }
  return reaped;
}

/**
 * Write a terminal (or progress) update only while this process still owns the
 * running row. Returns false when the lease was lost — the row was reaped,
 * deleted or replaced — and nothing was written.
 */
export async function writeIfOwned(
  id: string,
  data: Prisma.DeliverableUpdateManyMutationInput,
  db: DeliverableDb = prisma,
): Promise<boolean> {
  const res = await db.deliverable.updateMany({ where: ownedWhere(id), data });
  return res.count > 0;
}

/** Guarded finish: COMPLETED/FAILED is written only by the live lease owner. */
export function finishDeliverable(
  id: string,
  status: Extract<DeliverableStatus, "COMPLETED" | "FAILED">,
  data: Omit<Prisma.DeliverableUpdateManyMutationInput, "status"> = {},
  db: DeliverableDb = prisma,
): Promise<boolean> {
  return writeIfOwned(id, { ...data, status }, db);
}

/** Thrown inside a transaction to roll it back when the guarded finish matched no row. */
class LeaseLostError extends Error {
  constructor(id: string) {
    super(`deliverable ${id}: lease lost before completion`);
  }
}

/**
 * Guarded COMPLETED plus the engagement update, in ONE transaction: the
 * engagement changes only if this process still owned the row (exactly one row
 * updated); otherwise everything rolls back and false is returned (lost lease).
 * A DELIVERED engagement is never moved back: a generation that completes after
 * the engagement was published leaves its status alone.
 */
export async function completeDeliverableWithEngagement(
  id: string,
  data: Omit<Prisma.DeliverableUpdateManyMutationInput, "status">,
  engagementId: string,
  engagementData: Prisma.EngagementUpdateManyMutationInput,
): Promise<boolean> {
  try {
    await prisma.$transaction(async (tx) => {
      const res = await tx.deliverable.updateMany({ where: ownedWhere(id), data: { ...data, status: "COMPLETED" } });
      if (res.count !== 1) throw new LeaseLostError(id);
      await tx.engagement.updateMany({
        where: { id: engagementId, status: { not: "DELIVERED" } },
        data: engagementData,
      });
    });
    return true;
  } catch (err) {
    if (err instanceof LeaseLostError) return false;
    throw err;
  }
}

/**
 * Complete a replacement generation and make it the published one, in ONE
 * transaction (CORE #310): the guarded COMPLETED write also sets `publishedAt`
 * and `publishedBy`, and every other terminal row of the same type for the
 * engagement — the previously published one included — is deleted. If this
 * process no longer owns the row, nothing changes and the published row stays.
 * Returns the blob paths of the deleted rows, which the caller removes after
 * the commit (storage is not transactional).
 */
export async function completeAndPublishReplacing(
  id: string,
  data: Omit<Prisma.DeliverableUpdateManyMutationInput, "status" | "publishedAt" | "publishedBy">,
  target: { engagementId: string; type: DeliverableType; publishedBy: string },
): Promise<{ ok: true; replacedBlobPaths: string[] } | { ok: false }> {
  try {
    const replacedBlobPaths = await prisma.$transaction(async (tx) => {
      const res = await tx.deliverable.updateMany({
        where: ownedWhere(id),
        data: { ...data, status: "COMPLETED", publishedAt: new Date(), publishedBy: target.publishedBy },
      });
      if (res.count !== 1) throw new LeaseLostError(id);
      const replaced: Prisma.DeliverableWhereInput = {
        engagementId: target.engagementId,
        type: target.type,
        id: { not: id },
        status: { notIn: IN_FLIGHT_STATUSES },
      };
      const rows = await tx.deliverable.findMany({ where: replaced, select: { blobPath: true } });
      await tx.deliverable.deleteMany({ where: replaced });
      return rows.flatMap((row) => (row.blobPath ? [row.blobPath] : []));
    });
    return { ok: true, replacedBlobPaths };
  } catch (err) {
    if (err instanceof LeaseLostError) return { ok: false };
    throw err;
  }
}

/**
 * After a write that may have failed half-way (it threw), delete the uploaded
 * blob unless the row actually references it — a rolled-back completion leaves
 * it orphaned, while an ambiguous commit that did land must keep it.
 */
export async function discardBlobUnlessReferenced(
  id: string,
  blobPath: string,
  engagementId: string,
): Promise<void> {
  try {
    const referenced = await prisma.deliverable.findFirst({ where: { id, blobPath }, select: { id: true } });
    if (!referenced) await deleteBlob(blobPath, engagementId);
  } catch (err) {
    console.error("[job-lease][blob-cleanup-error]", id, err instanceof Error ? err.message : String(err));
  }
}

/**
 * Renew the lease every HEARTBEAT_MS while `work` runs; stop renewing once the
 * row is no longer ours (0 rows updated). Renewals are serialised: the next one
 * is scheduled only after the previous UPDATE settles, so a slow write can never
 * land after (and overwrite) a newer heartbeatAt. The timer is always cleared.
 */
export async function withDeliverableHeartbeat<T>(
  id: string,
  work: () => Promise<T>,
  db: DeliverableDb = prisma,
): Promise<T> {
  let stopped = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const schedule = () => {
    if (stopped) return;
    timer = setTimeout(renew, HEARTBEAT_MS);
    timer.unref?.();
  };
  const renew = () => {
    db.deliverable
      .updateMany({ where: ownedWhere(id), data: { heartbeatAt: new Date() } })
      .then((res) => {
        if (res.count === 0) stopped = true;
      })
      .catch((err: unknown) => {
        // A transient failure keeps renewing; the lease absorbs a few misses.
        console.error("[job-lease][heartbeat-error]", id, err instanceof Error ? err.message : String(err));
      })
      .finally(schedule);
  };
  schedule();
  try {
    return await work();
  } finally {
    stopped = true;
    if (timer) clearTimeout(timer);
  }
}

/** Outcome of createDeliverablesExclusive: the created value, or the types still generating. */
export type ExclusiveCreateResult<T> = { ok: true; value: T } | { ok: false; busyTypes: DeliverableType[] };

/**
 * Create deliverable rows only if no live RUNNING generation of `guardTypes`
 * exists for the engagement. Serialised per engagement with a transaction-scoped
 * advisory lock; stale rows are reaped first so a crashed run never blocks.
 */
export async function createDeliverablesExclusive<T>(
  engagementId: string,
  guardTypes: DeliverableType[],
  create: (tx: Prisma.TransactionClient) => Promise<T>,
): Promise<ExclusiveCreateResult<T>> {
  return prisma.$transaction(async (tx) => {
    await tx.$executeRaw`SELECT pg_advisory_xact_lock(hashtext(${engagementId}))`;
    await reapStaleDeliverables({ engagementId, type: { in: guardTypes } }, tx);
    const live = await tx.deliverable.findMany({
      where: { engagementId, type: { in: guardTypes }, status: "RUNNING" },
      select: { type: true },
    });
    if (live.length > 0) {
      return { ok: false as const, busyTypes: [...new Set(live.map((r) => r.type))] };
    }
    return { ok: true as const, value: await create(tx) };
  });
}
