import { beforeEach, describe, expect, it, vi } from "vitest";
import type { UserRole } from "@prisma/client";

/**
 * CORE #196 Decision 2, the half the pure-builder tests cannot reach.
 *
 * `engagement-overview-view.test.ts` proves the view model withholds work in
 * progress. It says nothing about whether the page *asks the database for it*,
 * and the two layers can drift apart silently: an edit that restores the old
 * unconditional `include` would leave that suite green while putting every
 * unpublished deliverable title, every finding severity and the document count
 * back into server memory on a request a CLIENT may make.
 *
 * So this file drives the real page function with `@/lib/prisma` and
 * `@/lib/engagement-authz` mocked and asserts on the *query arguments*. Only
 * who is calling (the role) and what the database returns are faked:
 * `@/lib/authz` is NOT mocked, so the real capability table decides here too,
 * exactly as in the builder suite.
 *
 * The third assertion is deliberately blunt in the style of
 * `log-redaction.guard.test.ts`: no Prisma argument this page builds, for any
 * role, may mention `user` or `password` anywhere in its structure. The page
 * used to carry `members: { include: { user: true } }`, which selects every
 * `User` column including the break-glass `passwordHash`. A blunt rule fires on
 * shapes nobody has thought of, which is the class of change that would bring
 * that back.
 */

const mocks = vi.hoisted(() => ({
  requireEngagement: vi.fn(),
  engagementFindUnique: vi.fn(),
  discoveryJobFindFirst: vi.fn(),
  notFound: vi.fn(() => {
    throw new Error("notFound() called");
  }),
}));

vi.mock("@/lib/engagement-authz", () => ({
  requireEngagement: mocks.requireEngagement,
}));

vi.mock("@/lib/prisma", () => ({
  prisma: {
    engagement: { findUnique: mocks.engagementFindUnique },
    discoveryJob: { findFirst: mocks.discoveryJobFindFirst },
  },
}));

vi.mock("next/navigation", () => ({ notFound: mocks.notFound }));

const { default: EngagementOverviewPage } = await import(
  "@/app/(dashboard)/engagements/[id]/page"
);

const ENGAGEMENT_ID = "eng_fixture_0001";

const INTERNAL_ROLES: UserRole[] = ["ANALYST", "REVIEWER", "ADMIN"];

/** The engagement row the first query returns, whatever the role. */
const BASE_ROW = {
  status: "DISCOVERY",
  deliverables: [
    {
      id: "del_fixture_0001",
      title: "Published Summary for Example Org",
      type: "EXEC_SUMMARY",
      publishedAt: new Date("2026-03-04T00:00:00.000Z"),
      createdAt: new Date("2026-03-01T00:00:00.000Z"),
    },
  ],
};

const INTERNAL_ROW = {
  findings: [{ severity: "HIGH", aiGenerated: false }],
  documents: [{ id: "doc_fixture_0001" }],
};

async function renderFor(role: UserRole): Promise<void> {
  mocks.requireEngagement.mockResolvedValue(role);
  // Keyed on what the call asks for rather than on call order, so the stub
  // cannot quietly answer a reordered page with the wrong row.
  mocks.engagementFindUnique.mockImplementation(async (args: { select: Record<string, unknown> }) =>
    "deliverables" in args.select ? BASE_ROW : INTERNAL_ROW,
  );
  mocks.discoveryJobFindFirst.mockResolvedValue({
    completedAt: new Date("2026-02-28T00:00:00.000Z"),
  });
  await EngagementOverviewPage({ params: Promise.resolve({ id: ENGAGEMENT_ID }) });
}

/** Every string that appears as a key or a value anywhere in `value`. */
function allTokens(value: unknown, out: string[] = []): string[] {
  if (typeof value === "string") out.push(value);
  else if (Array.isArray(value)) for (const item of value) allTokens(item, out);
  else if (value && typeof value === "object") {
    for (const [key, item] of Object.entries(value)) {
      out.push(key);
      allTokens(item, out);
    }
  }
  return out;
}

describe("engagement overview page query shape", () => {
  beforeEach(() => {
    // `clearAllMocks` leaves queued implementations in place; reset them so one
    // test cannot answer the next one's queries.
    mocks.requireEngagement.mockReset();
    mocks.engagementFindUnique.mockReset();
    mocks.discoveryJobFindFirst.mockReset();
    mocks.notFound.mockReset().mockImplementation(() => {
      throw new Error("notFound() called");
    });
  });

  it("asks the database for published deliverables only when the viewer is a CLIENT", async () => {
    await renderFor("CLIENT");

    expect(mocks.engagementFindUnique).toHaveBeenCalledTimes(1);
    const [args] = mocks.engagementFindUnique.mock.calls[0];
    expect(args.select.deliverables.where).toEqual({ publishedAt: { not: null } });
  });

  it("does not read findings, documents or discovery runs for a CLIENT", async () => {
    await renderFor("CLIENT");

    // One query, and it selects neither findings nor documents.
    expect(mocks.engagementFindUnique).toHaveBeenCalledTimes(1);
    const [args] = mocks.engagementFindUnique.mock.calls[0];
    expect(Object.keys(args.select).sort()).toEqual(["deliverables", "status"]);
    expect(mocks.discoveryJobFindFirst).not.toHaveBeenCalled();
  });

  it.each(INTERNAL_ROLES)(
    "reads the unfiltered deliverables, the findings and the discovery run for %s",
    async (role) => {
      await renderFor(role);

      expect(mocks.engagementFindUnique).toHaveBeenCalledTimes(2);
      const [first] = mocks.engagementFindUnique.mock.calls[0];
      expect(first.select.deliverables.where).toEqual({});
      const [second] = mocks.engagementFindUnique.mock.calls[1];
      expect(Object.keys(second.select).sort()).toEqual(["documents", "findings"]);
      expect(mocks.discoveryJobFindFirst).toHaveBeenCalledTimes(1);
    },
  );

  it.each(["CLIENT", ...INTERNAL_ROLES] as UserRole[])(
    "never selects or includes user rows for %s",
    async (role) => {
      await renderFor(role);

      const calls = [
        ...mocks.engagementFindUnique.mock.calls,
        ...mocks.discoveryJobFindFirst.mock.calls,
      ];
      expect(calls.length).toBeGreaterThan(0);
      for (const call of calls) {
        const tokens = allTokens(call).map((t) => t.toLowerCase());
        expect(tokens).not.toContain("user");
        expect(tokens).not.toContain("members");
        expect(tokens.filter((t) => t.includes("password"))).toEqual([]);
      }
    },
  );
});
