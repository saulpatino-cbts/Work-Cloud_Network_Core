// CORE #164 (T-706): one active discovery job per credential.
//
// A double click, two tabs or two analysts could previously queue several
// discovery jobs for one credential; they ran concurrently and raced on the
// findings. Job creation now runs inside a transaction that takes a
// transaction-scoped Postgres advisory lock on the credential id, then reuses
// an existing QUEUED/RUNNING job instead of creating another. The lock is
// released automatically at commit/rollback, so there is nothing to clean up.
//
// Reaping: the API also reaps its own jobs, but a hard API crash (no SIGTERM)
// or the web dying between claim and POST leaves a row no runner will ever
// finish. The web therefore expires dead rows too — inside the claim lock, and
// on the poll route — with conditional updates, so the two reapers and a live
// runner never overwrite each other.
import type { DiscoveryJob, DiscoveryJobStatus, Prisma } from "@prisma/client";
import { prisma } from "@/lib/prisma";
import { LEASE_MS } from "@/lib/job-lease";

/** Statuses that count as "a discovery is already in flight for this credential". */
export const ACTIVE_DISCOVERY_STATUSES: readonly DiscoveryJobStatus[] = ["QUEUED", "RUNNING"];

/** errorMessage for a RUNNING job whose runner stopped heartbeating. */
export const DISCOVERY_INTERRUPTED_MESSAGE = "Discovery was interrupted — start it again.";
/** errorMessage for a QUEUED job no runner ever claimed. */
export const DISCOVERY_NEVER_STARTED_MESSAGE = "Discovery never started — start it again.";
/**
 * errorMessage when the start payload could not be built — the stored secret
 * could not be decrypted (missing key, bad ciphertext) — so no request was
 * sent. The thrown text stays in the server log (CORE #324).
 */
export const DISCOVERY_CREDENTIAL_UNREADABLE_MESSAGE = "The saved credential could not be read — ask an administrator to check the credential encryption key, then re-save it on Cloud Credentials.";
/**
 * errorMessage when the /discovery/start request itself failed (network error,
 * DNS, refused connection). The thrown text stays in the server log (CORE #324).
 */
export const DISCOVERY_UNREACHABLE_MESSAGE = "The discovery service could not be reached — start discovery again.";

/** What a dead job becomes when reaped; null when it is alive or terminal. */
export type DiscoveryReapOutcome = "INTERRUPTED" | "CANCELLED" | "NEVER_STARTED" | null;

export interface DiscoveryLeaseRow {
  status: DiscoveryJobStatus | string;
  heartbeatAt: Date | null;
  updatedAt: Date;
  createdAt: Date;
  cancelRequestedAt: Date | null;
}

/**
 * Pure: classify a job. RUNNING is dead when its heartbeat expired (LEASE_MS);
 * a dead job whose cancel was requested becomes CANCELLED. A RUNNING job with
 * no heartbeat (started by an older API image) is never expired here: its
 * cutoff is the API's CNA_STALE_JOB_MINUTES, which the web does not read, so
 * the API's own reaper owns it. QUEUED is dead once older than LEASE_MS: the
 * start POST never landed.
 */
export function discoveryReapOutcome(row: DiscoveryLeaseRow, now: Date = new Date()): DiscoveryReapOutcome {
  const t = now.getTime();
  if (row.status === "QUEUED") {
    return row.createdAt.getTime() < t - LEASE_MS ? "NEVER_STARTED" : null;
  }
  if (row.status !== "RUNNING") return null;
  // Legacy (heartbeat-less) RUNNING rows are left to the API's reaper.
  if (!row.heartbeatAt || row.heartbeatAt.getTime() >= t - LEASE_MS) return null;
  return row.cancelRequestedAt ? "CANCELLED" : "INTERRUPTED";
}

/** The RUNNING half of discoveryReapOutcome as a Prisma filter (leased rows only). */
export function deadRunningWhere(now: Date = new Date()): Prisma.DiscoveryJobWhereInput {
  return { status: "RUNNING", heartbeatAt: { not: null, lt: new Date(now.getTime() - LEASE_MS) } };
}

/** The QUEUED half of discoveryReapOutcome as a Prisma filter. */
export function deadQueuedWhere(now: Date = new Date()): Prisma.DiscoveryJobWhereInput {
  return { status: "QUEUED", createdAt: { lt: new Date(now.getTime() - LEASE_MS) } };
}

type JobDb = Pick<Prisma.TransactionClient, "discoveryJob">;

/**
 * Expire dead discovery jobs matching `scope`. Every write is a conditional
 * updateMany that re-applies the dead predicate, so a job that heartbeats,
 * finishes or is claimed concurrently is left alone. Returns the count.
 */
export async function reapStaleDiscoveryJobs(
  scope: Prisma.DiscoveryJobWhereInput,
  db: JobDb = prisma,
  now: Date = new Date(),
): Promise<number> {
  const running = deadRunningWhere(now);
  const [cancelled, interrupted, neverStarted] = [
    await db.discoveryJob.updateMany({
      where: { AND: [scope, running, { cancelRequestedAt: { not: null } }] },
      data: { status: "CANCELLED", completedAt: now },
    }),
    await db.discoveryJob.updateMany({
      where: { AND: [scope, running, { cancelRequestedAt: null }] },
      data: { status: "FAILED", errorMessage: DISCOVERY_INTERRUPTED_MESSAGE, completedAt: now },
    }),
    await db.discoveryJob.updateMany({
      where: { AND: [scope, deadQueuedWhere(now)] },
      data: { status: "FAILED", errorMessage: DISCOVERY_NEVER_STARTED_MESSAGE, completedAt: now },
    }),
  ];
  return cancelled.count + interrupted.count + neverStarted.count;
}

/** HTTP status the API returns from /discovery/start when the job is no longer QUEUED. */
export const DISCOVERY_ALREADY_CLAIMED_STATUS = 409;

/** HTTP status the API returns from the cancel endpoint when the job is already terminal. */
export const DISCOVERY_CANCEL_CONFLICT_STATUS = 409;

/**
 * Marker in the API's 409 detail when a RUNNING job was started by an older API
 * version, whose worker cannot honour a cooperative cancel (CORE #164).
 */
export const DISCOVERY_CANCEL_LEGACY_MARKER = "older API version";

export const CANCEL_LEGACY_JOB_MESSAGE =
  "This discovery was started before the latest update and can't be cancelled. It will finish, or be marked interrupted if it stops responding.";

/** HTTP status the API returns from the cancel endpoint when the job does not exist. */
export const DISCOVERY_CANCEL_NOT_FOUND_STATUS = 404;

export interface ClaimedDiscoveryJob {
  credentialId: string;
  job: Pick<DiscoveryJob, "id" | "status">;
  /** True when an already-active job was returned instead of creating one. */
  reused: boolean;
}

type JobTx = Pick<Prisma.TransactionClient, "discoveryJob" | "$executeRaw">;

/** Pure: a 409 from /discovery/start means another worker already claimed the job. */
export function isAlreadyClaimedResponse(status: number): boolean {
  return status === DISCOVERY_ALREADY_CLAIMED_STATUS;
}

/**
 * Within an open transaction: lock `credentialId`, then return its active job
 * or create a new QUEUED one. Callers must hold no other credential locks in a
 * different order (see claimDiscoveryJobs, which sorts).
 */
export async function claimInTx(
  tx: JobTx,
  engagementId: string,
  credentialId: string,
): Promise<ClaimedDiscoveryJob> {
  // Tagged template: credentialId is sent as a bound parameter, never interpolated.
  await tx.$executeRaw`SELECT pg_advisory_xact_lock(hashtext(${credentialId}))`;
  // Expire a dead job first, so an orphan can never block the credential forever.
  await reapStaleDiscoveryJobs({ credentialId }, tx);
  const existing = await tx.discoveryJob.findFirst({
    where: { credentialId, status: { in: [...ACTIVE_DISCOVERY_STATUSES] } },
    orderBy: { createdAt: "desc" },
    select: { id: true, status: true },
  });
  if (existing) return { credentialId, job: existing, reused: true };
  const job = await tx.discoveryJob.create({
    data: { engagementId, credentialId, status: "QUEUED" },
    select: { id: true, status: true },
  });
  return { credentialId, job, reused: false };
}

/** Upper bound for one credential's claim transaction (lock, reap, reuse-or-create). */
export const CLAIM_TX_TIMEOUT_MS = 10_000;
/** How long a claim may wait for a pooled connection before failing. */
export const CLAIM_TX_MAX_WAIT_MS = 5_000;
/** Explicit interactive-transaction options for a claim, instead of Prisma's 5 s default. */
export const CLAIM_TX_OPTIONS = { timeout: CLAIM_TX_TIMEOUT_MS, maxWait: CLAIM_TX_MAX_WAIT_MS } as const;

/** A credential whose claim transaction threw; its error is reported, the others still dispatch. */
export interface FailedDiscoveryClaim {
  credentialId: string;
  error: string;
}

export type DiscoveryClaimResult = ClaimedDiscoveryJob | FailedDiscoveryClaim;

/** User-facing reason for a claim that failed (the database detail stays in the server log). */
export const DISCOVERY_CLAIM_FAILED_MESSAGE = "Discovery could not be queued for this credential — try again.";

export function isFailedClaim(claim: DiscoveryClaimResult): claim is FailedDiscoveryClaim {
  return "error" in claim;
}

/**
 * Claim one discovery job per credential, reusing any active job. Each
 * credential is claimed in its own short transaction holding exactly one
 * advisory lock, so a large bulk start never runs one long transaction and two
 * concurrent bulk starts cannot deadlock. A claim that throws is reported for
 * that credential only — earlier and later claims are still returned so the
 * caller dispatches them rather than stranding them QUEUED. Returns results in
 * the order of `credentialIds`.
 *
 * `onClaimed` runs as soon as each credential's claim commits, before the next
 * credential is claimed, so a caller can dispatch incrementally instead of
 * letting early QUEUED jobs age towards the queued-reap cutoff while the rest of
 * the batch is claimed. It should start async work and return (keep the
 * promise); a synchronous throw is logged and never turns the committed claim
 * into a claim failure.
 */
export async function claimDiscoveryJobs(
  engagementId: string,
  credentialIds: readonly string[],
  onClaimed?: (claim: ClaimedDiscoveryJob) => void,
): Promise<DiscoveryClaimResult[]> {
  const byId = new Map<string, DiscoveryClaimResult>();
  for (const credentialId of [...new Set(credentialIds)].sort()) {
    let claim: ClaimedDiscoveryJob;
    try {
      claim = await prisma.$transaction((tx) => claimInTx(tx, engagementId, credentialId), CLAIM_TX_OPTIONS);
    } catch (err) {
      console.error(
        `[claimDiscoveryJobs] credential ${credentialId}: claim failed:`,
        err instanceof Error ? err.message : String(err),
      );
      byId.set(credentialId, { credentialId, error: DISCOVERY_CLAIM_FAILED_MESSAGE });
      continue;
    }
    byId.set(credentialId, claim);
    try {
      onClaimed?.(claim);
    } catch (err) {
      console.error(
        `[claimDiscoveryJobs] credential ${credentialId}: onClaimed failed:`,
        err instanceof Error ? err.message : String(err),
      );
    }
  }
  return credentialIds.map((id) => byId.get(id) ?? { credentialId: id, error: DISCOVERY_CLAIM_FAILED_MESSAGE });
}

/**
 * Mark a job FAILED only while it is still QUEUED — once the API has claimed
 * it (RUNNING) or it reached a terminal state, the API's status wins.
 */
export async function failQueuedJob(jobId: string, errorMessage: string): Promise<boolean> {
  const { count } = await prisma.discoveryJob.updateMany({
    where: { id: jobId, status: "QUEUED" },
    data: { status: "FAILED", errorMessage, completedAt: new Date() },
  });
  return count > 0;
}

/** Local fallback when the API is unreachable: only a QUEUED job may be cancelled here. */
export async function cancelQueuedJobLocally(jobId: string): Promise<boolean> {
  const { count } = await prisma.discoveryJob.updateMany({
    where: { id: jobId, status: "QUEUED" },
    data: { status: "CANCELLED", completedAt: new Date() },
  });
  return count > 0;
}
