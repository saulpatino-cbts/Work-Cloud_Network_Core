import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// CORE #164 (T-706): one active discovery job per credential, 409 from
// /discovery/start is "already running", and the cancel action.

const mocks = vi.hoisted(() => ({
  authorize: vi.fn(),
  credFindUnique: vi.fn(),
  credFindMany: vi.fn(),
  jobFindFirst: vi.fn(),
  jobFindUnique: vi.fn(),
  jobCreate: vi.fn(),
  jobUpdate: vi.fn(),
  jobUpdateMany: vi.fn(),
  executeRaw: vi.fn(),
  fetch: vi.fn(),
  rateLimit: vi.fn(),
  txOptions: [] as unknown[],
  txLocks: [] as number[],
}));

vi.mock("@/lib/engagement-authz", () => ({
  authorizeEngagement: mocks.authorize,
  denialMessage: (r: { reason: string }) => (r.reason === "unauthenticated" ? "Not authenticated." : "Access denied."),
}));
vi.mock("@/lib/prisma", () => {
  const discoveryJob = {
    findFirst: mocks.jobFindFirst, findUnique: mocks.jobFindUnique, create: mocks.jobCreate,
    update: mocks.jobUpdate, updateMany: mocks.jobUpdateMany,
  };
  const tx = { discoveryJob, $executeRaw: mocks.executeRaw };
  return {
    prisma: {
      cloudCredential: { findUnique: mocks.credFindUnique, findMany: mocks.credFindMany },
      discoveryJob,
      // Records each transaction's options and how many advisory locks ran inside it.
      $transaction: async (fn: (t: typeof tx) => unknown, options?: unknown) => {
        mocks.txOptions.push(options);
        const start = mocks.executeRaw.mock.calls.length;
        try { return await fn(tx); } finally { mocks.txLocks.push(mocks.executeRaw.mock.calls.length - start); }
      },
    },
  };
});
vi.mock("@/lib/crypto", () => ({ decrypt: (v: string) => v }));
vi.mock("@/lib/rate-limit", () => ({ checkRateLimit: mocks.rateLimit }));
vi.mock("@/lib/dedupe-findings", () => ({ dedupeDiscoveryFindings: vi.fn() }));
vi.mock("@/lib/api-client", () => ({ apiHeaders: () => ({}) }));
// actions.ts also imports the job display allow-list, which needs the real module.
vi.mock("@/lib/summarize-error", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/summarize-error")>()),
  sanitizeBackendDetail: (_: unknown, f: string) => f,
}));
vi.mock("next/cache", () => ({ revalidatePath: vi.fn() }));

import {
  cancelDiscovery, startAllDiscovery, startDiscovery,
} from "../app/(dashboard)/engagements/[id]/discovery/actions";
import {
  CANCEL_LEGACY_JOB_MESSAGE,
  DISCOVERY_INTERRUPTED_MESSAGE, DISCOVERY_NEVER_STARTED_MESSAGE, deadQueuedWhere, deadRunningWhere,
  discoveryReapOutcome, reapStaleDiscoveryJobs, type DiscoveryLeaseRow,
  CLAIM_TX_MAX_WAIT_MS, CLAIM_TX_TIMEOUT_MS, DISCOVERY_CLAIM_FAILED_MESSAGE, claimDiscoveryJobs,
} from "./discovery-jobs";
import { LEASE_MS, LEGACY_STALE_MS } from "./job-lease";
import { CANCEL_RETRY_LABEL, cancelButtonLabel } from "./discovery-cancel-label";

const ENG = "eng-1";
const CRED = { id: "cred-a", engagementId: ENG, platform: "AZURE", subscriptionIds: [] };

function form(): FormData {
  const f = new FormData();
  f.set("engagementId", ENG);
  f.set("credentialId", CRED.id);
  return f;
}
/** A job with fresh timestamps — alive, so never reaped. */
const liveJob = (status: string, extra: Record<string, unknown> = {}) => ({
  engagementId: ENG, status, heartbeatAt: new Date(), updatedAt: new Date(), createdAt: new Date(),
  cancelRequestedAt: null, ...extra,
});
/** updateMany calls aimed at one job by id (the claim-time reaper is scope-wide and uses AND). */
const jobWrites = () =>
  mocks.jobUpdateMany.mock.calls.filter(([args]) => (args as { where: { id?: string } }).where.id);
const response = (status: number, body: unknown = {}) => ({
  ok: status >= 200 && status < 300, status,
  json: async () => body, text: async () => JSON.stringify(body),
});

beforeEach(() => {
  vi.resetAllMocks();
  mocks.txOptions.length = 0;
  mocks.txLocks.length = 0;
  vi.stubGlobal("fetch", mocks.fetch);
  vi.stubEnv("CNA_API_INTERNAL_URL", "http://cna-api.invalid");
  mocks.authorize.mockResolvedValue({ ok: true, userId: "u1" });
  mocks.rateLimit.mockResolvedValue(true);
  mocks.credFindUnique.mockResolvedValue(CRED);
  mocks.credFindMany.mockResolvedValue([CRED]);
  mocks.jobFindFirst.mockResolvedValue(null);
  mocks.jobCreate.mockResolvedValue({ id: "job-new", status: "QUEUED" });
  mocks.jobUpdateMany.mockResolvedValue({ count: 1 });
  mocks.fetch.mockResolvedValue(response(200));
});
afterEach(() => { vi.unstubAllEnvs(); vi.unstubAllGlobals(); });

describe("startDiscovery — one active job per credential", () => {
  it("locks the credential and reuses an active job without creating or dispatching", async () => {
    mocks.jobFindFirst.mockResolvedValue({ id: "job-live", status: "RUNNING" });
    await expect(startDiscovery(null, form())).resolves.toEqual({ jobId: "job-live" });

    const [strings, ...values] = mocks.executeRaw.mock.calls[0];
    expect((strings as string[]).join("?")).toContain("pg_advisory_xact_lock(hashtext(?))");
    expect(values).toEqual([CRED.id]);
    expect(mocks.jobFindFirst.mock.calls[0][0].where).toEqual({
      credentialId: CRED.id, status: { in: ["QUEUED", "RUNNING"] },
    });
    expect(mocks.jobCreate).not.toHaveBeenCalled();
    expect(mocks.fetch).not.toHaveBeenCalled();
  });

  it("creates and dispatches when no job is active", async () => {
    await expect(startDiscovery(null, form())).resolves.toEqual({ jobId: "job-new" });
    expect(mocks.jobCreate).toHaveBeenCalledTimes(1);
    expect(mocks.fetch).toHaveBeenCalledTimes(1);
  });

  it("treats a 409 from /discovery/start as already running, not a failure", async () => {
    mocks.fetch.mockResolvedValue(response(409, { detail: "job is RUNNING" }));
    await expect(startDiscovery(null, form())).resolves.toEqual({ jobId: "job-new" });
    expect(mocks.jobUpdate).not.toHaveBeenCalled();
    expect(jobWrites()).toEqual([]);
  });

  it("still fails a QUEUED job on a genuine API error, conditionally", async () => {
    mocks.fetch.mockResolvedValue(response(500));
    const result = await startDiscovery(null, form());
    expect(result.error).toBeDefined();
    expect(mocks.jobUpdateMany).toHaveBeenCalledWith(expect.objectContaining({
      where: { id: "job-new", status: "QUEUED" },
      data: expect.objectContaining({ status: "FAILED" }),
    }));
  });
});

describe("startAllDiscovery", () => {
  it("skips credentials with an active job and counts them separately", async () => {
    const credB = { ...CRED, id: "cred-b" };
    mocks.credFindMany.mockResolvedValue([CRED, credB]);
    mocks.jobFindFirst.mockImplementation(async ({ where }: { where: { credentialId: string } }) =>
      where.credentialId === CRED.id ? { id: "job-live", status: "RUNNING" } : null);

    const result = await startAllDiscovery(ENG);

    expect(result).toMatchObject({ started: 1, alreadyRunning: 1 });
    expect(result.message).toMatch(/already had discovery in progress/);
    expect(mocks.jobCreate).toHaveBeenCalledTimes(1);
    expect(mocks.fetch).toHaveBeenCalledTimes(1);
    // locks are taken in sorted order — no deadlock between concurrent bulk starts
    expect(mocks.executeRaw.mock.calls.map((c) => c[1])).toEqual(["cred-a", "cred-b"]);
  });

  it("counts a 409 as already running and does not mark the job FAILED", async () => {
    mocks.fetch.mockResolvedValue(response(409));
    const result = await startAllDiscovery(ENG);
    expect(result).toMatchObject({ started: 0, alreadyRunning: 1 });
    expect(result.error).toBeUndefined();
    expect(jobWrites()).toEqual([]);
    expect(mocks.jobUpdate).not.toHaveBeenCalled();
  });
});

describe("cancelDiscovery", () => {
  it("authorizes on the job's engagement and refuses a denied caller before any call", async () => {
    mocks.jobFindUnique.mockResolvedValue(liveJob("QUEUED"));
    mocks.authorize.mockResolvedValue({ ok: false, reason: "forbidden" });

    await expect(cancelDiscovery("job-1")).resolves.toEqual({ error: "Access denied." });
    expect(mocks.authorize).toHaveBeenCalledWith(ENG, "discovery:run");
    expect(mocks.fetch).not.toHaveBeenCalled();
    expect(mocks.jobUpdateMany).not.toHaveBeenCalled();
  });

  it("calls the API cancel endpoint", async () => {
    mocks.jobFindUnique.mockResolvedValue(liveJob("RUNNING"));
    mocks.fetch.mockResolvedValue(response(200, { status: "RUNNING", cancel_requested: true }));

    await expect(cancelDiscovery("job-1")).resolves.toEqual({ status: "CANCEL_REQUESTED" });
    expect(mocks.fetch).toHaveBeenCalledWith(
      "http://cna-api.invalid/discovery/jobs/job-1/cancel",
      expect.objectContaining({ method: "POST" }),
    );
    expect(mocks.jobUpdateMany).not.toHaveBeenCalled();
  });

  it("cancels a QUEUED job locally when the API is unreachable", async () => {
    mocks.jobFindUnique.mockResolvedValue(liveJob("QUEUED"));
    mocks.fetch.mockRejectedValue(new Error("ECONNREFUSED"));

    await expect(cancelDiscovery("job-1")).resolves.toEqual({ status: "CANCELLED" });
    expect(mocks.jobUpdateMany).toHaveBeenCalledWith({
      where: { id: "job-1", status: "QUEUED" },
      // Review PRRT_kwDOUbVS1c7HHnNk: a locally cancelled job is terminal, so it gets completedAt.
      data: { status: "CANCELLED", completedAt: expect.any(Date) },
    });
  });

  it("does not cancel a job that left QUEUED while the API was unreachable", async () => {
    mocks.jobFindUnique.mockResolvedValue(liveJob("RUNNING"));
    mocks.fetch.mockRejectedValue(new Error("ECONNREFUSED"));
    mocks.jobUpdateMany.mockResolvedValue({ count: 0 });

    const result = await cancelDiscovery("job-1");
    expect(result.error).toBeDefined();
    expect(result.status).toBeUndefined();
  });

  it("reports an already-finished job on 409", async () => {
    mocks.jobFindUnique.mockResolvedValue(liveJob("RUNNING"));
    mocks.fetch.mockResolvedValue(response(409));
    await expect(cancelDiscovery("job-1")).resolves.toEqual({ error: "This discovery job has already finished." });
  });

  it("explains a 409 for a job an older API version is running", async () => {
    mocks.jobFindUnique.mockResolvedValue(liveJob("RUNNING"));
    mocks.fetch.mockResolvedValue(
      response(409, {
        detail:
          "This job was started by an older API version and cannot be cancelled; it will finish or be reaped.",
      }),
    );
    await expect(cancelDiscovery("job-1")).resolves.toEqual({ error: CANCEL_LEGACY_JOB_MESSAGE });
  });
});

// ── CORE #164 review fix: dead jobs must never block a credential ────────────

describe("discoveryReapOutcome (pure)", () => {
  const NOW = new Date("2026-12-21T12:00:00Z");
  const ago = (ms: number) => new Date(NOW.getTime() - ms);
  const row = (o: Partial<DiscoveryLeaseRow>): DiscoveryLeaseRow => ({
    status: "RUNNING", heartbeatAt: NOW, updatedAt: NOW, createdAt: NOW, cancelRequestedAt: null, ...o,
  });

  it("expires RUNNING on an old heartbeat, not on a fresh one", () => {
    expect(discoveryReapOutcome(row({ heartbeatAt: ago(LEASE_MS + 1) }), NOW)).toBe("INTERRUPTED");
    expect(discoveryReapOutcome(row({ heartbeatAt: ago(LEASE_MS - 1), updatedAt: ago(LEGACY_STALE_MS * 2) }), NOW)).toBeNull();
  });

  it("never expires a heartbeat-less (legacy) RUNNING job — the API's reaper owns it", () => {
    expect(discoveryReapOutcome(row({ heartbeatAt: null, updatedAt: ago(LEASE_MS + 1) }), NOW)).toBeNull();
    expect(discoveryReapOutcome(row({ heartbeatAt: null, updatedAt: ago(LEGACY_STALE_MS * 10) }), NOW)).toBeNull();
    expect(discoveryReapOutcome(
      row({ heartbeatAt: null, updatedAt: ago(LEGACY_STALE_MS * 10), cancelRequestedAt: ago(LEASE_MS) }), NOW,
    )).toBeNull();
  });

  it("turns a dead job with a pending cancel into CANCELLED", () => {
    expect(discoveryReapOutcome(row({ heartbeatAt: ago(LEASE_MS + 1), cancelRequestedAt: ago(LEASE_MS) }), NOW)).toBe("CANCELLED");
  });

  it("expires QUEUED older than the lease; leaves terminal jobs alone", () => {
    expect(discoveryReapOutcome(row({ status: "QUEUED", createdAt: ago(LEASE_MS + 1) }), NOW)).toBe("NEVER_STARTED");
    expect(discoveryReapOutcome(row({ status: "QUEUED", createdAt: ago(LEASE_MS - 1) }), NOW)).toBeNull();
    expect(discoveryReapOutcome(row({ status: "FAILED", heartbeatAt: ago(LEGACY_STALE_MS * 9) }), NOW)).toBeNull();
  });
});

describe("reapStaleDiscoveryJobs (conditional writes)", () => {
  const NOW = new Date("2026-12-21T12:00:00Z");

  it("writes CANCELLED / FAILED / never-started under the dead predicates, scoped", async () => {
    await reapStaleDiscoveryJobs({ id: "job-1" }, undefined, NOW);
    const calls = mocks.jobUpdateMany.mock.calls.map(([a]) => a);
    expect(calls).toEqual([
      { where: { AND: [{ id: "job-1" }, deadRunningWhere(NOW), { cancelRequestedAt: { not: null } }] },
        data: { status: "CANCELLED", completedAt: NOW } },
      { where: { AND: [{ id: "job-1" }, deadRunningWhere(NOW), { cancelRequestedAt: null }] },
        data: { status: "FAILED", errorMessage: DISCOVERY_INTERRUPTED_MESSAGE, completedAt: NOW } },
      { where: { AND: [{ id: "job-1" }, deadQueuedWhere(NOW)] },
        data: { status: "FAILED", errorMessage: DISCOVERY_NEVER_STARTED_MESSAGE, completedAt: NOW } },
    ]);
    // Leased rows only: `lt` never matches NULL, and `not: null` says so explicitly.
    expect(deadRunningWhere(NOW)).toEqual({
      status: "RUNNING",
      heartbeatAt: { not: null, lt: new Date(NOW.getTime() - LEASE_MS) },
    });
    expect(JSON.stringify(deadRunningWhere(NOW))).not.toContain("updatedAt");
    expect(deadQueuedWhere(NOW)).toEqual({ status: "QUEUED", createdAt: { lt: new Date(NOW.getTime() - LEASE_MS) } });
  });
});

describe("claimDiscoveryJobs — one short transaction per credential", () => {
  it("claims each credential in its own transaction with explicit timeout/maxWait", async () => {
    const credB = { ...CRED, id: "cred-b" };
    mocks.credFindMany.mockResolvedValue([credB, CRED]);
    await startAllDiscovery(ENG);

    expect(mocks.txOptions).toEqual([
      { timeout: CLAIM_TX_TIMEOUT_MS, maxWait: CLAIM_TX_MAX_WAIT_MS },
      { timeout: CLAIM_TX_TIMEOUT_MS, maxWait: CLAIM_TX_MAX_WAIT_MS },
    ]);
    // exactly one advisory lock per transaction, in sorted credential order
    expect(mocks.executeRaw.mock.calls.map((c) => c[1])).toEqual(["cred-a", "cred-b"]);
    expect(mocks.txLocks).toEqual([1, 1]);
  });
});

describe("claim expires an orphan before deciding to reuse", () => {
  it("reaps the credential's dead jobs under the lock, then creates a fresh job", async () => {
    const order: string[] = [];
    mocks.executeRaw.mockImplementation(async () => { order.push("lock"); });
    let orphanAlive = true;
    mocks.jobUpdateMany.mockImplementation(async ({ where }: { where: { AND?: unknown[] } }) => {
      order.push("reap");
      if (where.AND && orphanAlive) { orphanAlive = false; return { count: 1 }; }
      return { count: 0 };
    });
    // The orphan only counts as active until it has been reaped.
    mocks.jobFindFirst.mockImplementation(async () => {
      order.push("find");
      return orphanAlive ? { id: "job-orphan", status: "RUNNING" } : null;
    });

    await expect(startDiscovery(null, form())).resolves.toEqual({ jobId: "job-new" });
    expect(order.slice(0, 5)).toEqual(["lock", "reap", "reap", "reap", "find"]);
    for (const [{ where }] of mocks.jobUpdateMany.mock.calls.slice(0, 3)) {
      expect((where as { AND: unknown[] }).AND[0]).toEqual({ credentialId: CRED.id });
    }
    expect(mocks.jobCreate).toHaveBeenCalledTimes(1);
    expect(mocks.fetch).toHaveBeenCalledTimes(1);
  });
});

describe("cancelDiscovery on a dead job", () => {
  it("resolves a retried cancel of a dead job locally instead of waiting forever", async () => {
    const dead = { heartbeatAt: new Date(Date.now() - LEASE_MS - 60_000), cancelRequestedAt: new Date(Date.now() - LEASE_MS) };
    mocks.jobFindUnique
      .mockResolvedValueOnce(liveJob("RUNNING", dead))
      .mockResolvedValueOnce(liveJob("CANCELLED", dead));

    await expect(cancelDiscovery("job-1")).resolves.toEqual({ status: "CANCELLED" });
    expect(mocks.jobUpdateMany.mock.calls[0][0].where.AND[0]).toEqual({ id: "job-1" });
    expect(mocks.fetch).not.toHaveBeenCalled();
  });
});

describe("cancel button label", () => {
  it("stays a clickable retry once a cancel was requested", () => {
    expect(cancelButtonLabel(false, false)).toBe("Cancel");
    expect(cancelButtonLabel(true, false)).toBe(CANCEL_RETRY_LABEL);
    expect(CANCEL_RETRY_LABEL).toMatch(/retry/i);
    expect(cancelButtonLabel(true, true)).toBe("Cancelling…");
  });
});

describe("a failed claim does not strand the others (PRRT_kwDOUbVS1c7HH4EB)", () => {
  const credB = { ...CRED, id: "cred-b" };
  const failOn = (credentialId: string) =>
    mocks.executeRaw.mockImplementation(async (_s: unknown, id: string) => {
      if (id === credentialId) throw new Error("lock timeout");
      return 1;
    });

  it("claimDiscoveryJobs reports the failing credential and keeps the earlier claim", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    failOn("cred-b");
    const results = await claimDiscoveryJobs(ENG, ["cred-a", "cred-b"]);
    expect(results).toEqual([
      expect.objectContaining({ job: expect.objectContaining({ id: "job-new" }) }),
      { credentialId: "cred-b", error: DISCOVERY_CLAIM_FAILED_MESSAGE },
    ]);
  });

  it("startAllDiscovery still dispatches the successful claims and counts the failure", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    mocks.credFindMany.mockResolvedValue([CRED, credB]);
    failOn("cred-a");
    const result = await startAllDiscovery(ENG);
    expect(mocks.fetch).toHaveBeenCalledTimes(1); // cred-b dispatched
    expect(result).toMatchObject({ started: 1 });
    expect(result.message).toMatch(/1 credential\(s\) could not be queued/);
  });

  it("startDiscovery returns the claim error", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    failOn("cred-a");
    await expect(startDiscovery(null, form())).resolves.toEqual({ error: DISCOVERY_CLAIM_FAILED_MESSAGE });
    expect(mocks.fetch).not.toHaveBeenCalled();
  });
});

describe("bulk start dispatches each claim as soon as it commits (PRRT_kwDOUbVS1c7HKPAo)", () => {
  const credB = { ...CRED, id: "cred-b" };

  it("POSTs the first credential's job before the next credential is claimed", async () => {
    const events: string[] = [];
    mocks.credFindMany.mockResolvedValue([CRED, credB]);
    mocks.executeRaw.mockImplementation(async (_s: unknown, id: string) => { events.push(`lock:${id}`); return 1; });
    mocks.jobCreate.mockImplementation(async ({ data }: { data: { credentialId: string } }) =>
      ({ id: `job-${data.credentialId}`, status: "QUEUED" }));
    mocks.fetch.mockImplementation(async (_url: string, init: { body: string }) => {
      events.push(`post:${JSON.parse(init.body).job_id}`);
      return response(200);
    });

    const result = await startAllDiscovery(ENG);

    expect(events).toEqual(["lock:cred-a", "post:job-cred-a", "lock:cred-b", "post:job-cred-b"]);
    expect(result).toMatchObject({ started: 2, alreadyRunning: 0 });
  });

  it("keeps per-credential failure handling: a failed POST fails only its own QUEUED job", async () => {
    mocks.credFindMany.mockResolvedValue([CRED, credB]);
    mocks.jobCreate.mockImplementation(async ({ data }: { data: { credentialId: string } }) =>
      ({ id: `job-${data.credentialId}`, status: "QUEUED" }));
    mocks.fetch.mockImplementation(async (_url: string, init: { body: string }) =>
      response(JSON.parse(init.body).job_id === "job-cred-a" ? 500 : 200));
    vi.spyOn(console, "error").mockImplementation(() => {});

    const result = await startAllDiscovery(ENG);

    expect(result).toMatchObject({ started: 1 });
    expect(jobWrites().map(([a]) => (a as { where: unknown }).where)).toEqual([{ id: "job-cred-a", status: "QUEUED" }]);
  });

  it("claimDiscoveryJobs calls onClaimed per committed claim; a throwing callback is not a claim failure", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const seen: string[] = [];
    const results = await claimDiscoveryJobs(ENG, ["cred-b", "cred-a"], (claim) => {
      seen.push(claim.credentialId);
      throw new Error("callback bug");
    });
    expect(seen).toEqual(["cred-a", "cred-b"]);
    expect(results.every((r) => !("error" in r))).toBe(true);
  });
});
