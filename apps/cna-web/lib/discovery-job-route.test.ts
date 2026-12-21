/**
 * CORE #164 — the discovery poll route expires a job whose runner died, scoped
 * to that job and only for an authorized caller, so polling always terminates.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  requireSession: vi.fn(),
  authorize: vi.fn(),
  jobFindUnique: vi.fn(),
  jobUpdateMany: vi.fn(),
  groupBy: vi.fn(),
}));

vi.mock("@/lib/engagement-authz", () => ({
  requireSession: mocks.requireSession,
  authorizeEngagement: mocks.authorize,
}));
vi.mock("@/lib/prisma", () => ({
  prisma: {
    discoveryJob: { findUnique: mocks.jobFindUnique, updateMany: mocks.jobUpdateMany },
    finding: { groupBy: mocks.groupBy },
  },
}));

import { GET } from "../app/api/discovery-jobs/[jobId]/route";
import { LEASE_MS } from "./job-lease";

const job = (status: string, heartbeatAgoMs: number) => ({
  id: "job-1", engagementId: "eng-1", status, startedAt: null, completedAt: null,
  findingsCount: 0, errorMessage: null, progressLog: null, cancelRequestedAt: null,
  heartbeatAt: new Date(Date.now() - heartbeatAgoMs), createdAt: new Date(), topologyJson: null,
  updatedAt: new Date(),
});
const call = () => GET(new Request("http://x/api/discovery-jobs/job-1"), { params: Promise.resolve({ jobId: "job-1" }) });

beforeEach(() => {
  vi.resetAllMocks();
  mocks.requireSession.mockResolvedValue({ userId: "u1" });
  mocks.authorize.mockResolvedValue({ ok: true, userId: "u1" });
  mocks.jobUpdateMany.mockResolvedValue({ count: 0 });
});

describe("GET /api/discovery-jobs/[jobId] — dead-job reap", () => {
  it("expires a dead RUNNING job (scoped to its id) and returns the terminal state", async () => {
    mocks.jobFindUnique
      .mockResolvedValueOnce(job("RUNNING", LEASE_MS + 60_000))
      .mockResolvedValueOnce({ ...job("FAILED", LEASE_MS + 60_000), errorMessage: "interrupted" });
    mocks.jobUpdateMany.mockResolvedValueOnce({ count: 0 }).mockResolvedValueOnce({ count: 1 });

    const res = await call();
    const body = await res.json();
    expect(body.status).toBe("FAILED");
    expect(res.headers.get("Cache-Control")).toBe("no-store");
    expect(mocks.jobUpdateMany).toHaveBeenCalled();
    for (const [{ where }] of mocks.jobUpdateMany.mock.calls) {
      expect(where.AND[0]).toEqual({ id: "job-1" });
    }
  });

  it("does not write for a live job", async () => {
    mocks.jobFindUnique.mockResolvedValue(job("RUNNING", 1_000));
    expect((await (await call()).json()).status).toBe("RUNNING");
    expect(mocks.jobUpdateMany).not.toHaveBeenCalled();
  });

  it("does not write for an unauthorized caller", async () => {
    mocks.jobFindUnique.mockResolvedValue(job("RUNNING", LEASE_MS + 60_000));
    mocks.authorize.mockResolvedValue({ ok: false, reason: "forbidden" });
    expect((await call()).status).toBe(403);
    expect(mocks.jobUpdateMany).not.toHaveBeenCalled();
  });
});
