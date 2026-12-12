import { describe, expect, it } from "vitest";
import type { UserRole } from "@prisma/client";

import {
  type EngagementCardSource,
  type EngagementOverviewSource,
  buildEngagementCardView,
  buildEngagementOverview,
} from "./engagement-overview-view";

// CORE #196 Decision 2 guard: "a CLIENT sees the engagement and its published
// deliverables only."
//
// This drives the view builders directly rather than rendering the page. That
// is the stronger test for the property under review: the claim is not "the
// page does not display the counts" but "the counts never reach the browser",
// and only the data shape can show that. A render test would pass just as
// happily on a component that received the findings and chose not to paint
// them — which is exactly the bug class this change exists to close, because a
// value handed to a client component is serialised into the RSC payload
// whether or not any JSX reads it.
//
// `./authz` is deliberately NOT mocked: the real capability table decides, so
// a grant quietly widened in `POLICY` fails here too.

const ALL_ROLES: UserRole[] = ["CLIENT", "ANALYST", "REVIEWER", "ADMIN"];
const INTERNAL_ROLES: UserRole[] = ["ANALYST", "REVIEWER", "ADMIN"];

const ENGAGEMENT_ID = "eng_fixture_0001";

// Obviously fictional fixture values. No real name, address, credential or
// customer identifier belongs in this file.
const PUBLISHED_TITLE = "Published Summary for Example Org";
const SECOND_PUBLISHED_TITLE = "Published Appendix for Example Org";
const DRAFT_TITLE = "UNPUBLISHED DRAFT — Example Org internal working copy";
const SECOND_DRAFT_TITLE = "UNPUBLISHED DRAFT — Example Org pricing notes";

const PUBLISHED_AT = new Date("2026-03-04T00:00:00.000Z");
const CREATED_AT = new Date("2026-03-01T00:00:00.000Z");
const DISCOVERY_AT = new Date("2026-02-28T00:00:00.000Z");

function source(overrides: Partial<EngagementOverviewSource> = {}): EngagementOverviewSource {
  return {
    engagementId: ENGAGEMENT_ID,
    findings: [
      { severity: "CRITICAL", aiGenerated: false },
      { severity: "CRITICAL", aiGenerated: true },
      { severity: "HIGH", aiGenerated: false },
      { severity: "MEDIUM", aiGenerated: true },
      { severity: "LOW", aiGenerated: false },
      { severity: "INFORMATIONAL", aiGenerated: true },
    ],
    deliverables: [
      { id: "d1", title: DRAFT_TITLE, type: "COMPREHENSIVE_ASSESSMENT", publishedAt: null, createdAt: CREATED_AT },
      { id: "d2", title: PUBLISHED_TITLE, type: "EXECUTIVE_SUMMARY", publishedAt: PUBLISHED_AT, createdAt: CREATED_AT },
      { id: "d3", title: SECOND_DRAFT_TITLE, type: "COST_ANALYSIS", publishedAt: null, createdAt: CREATED_AT },
      { id: "d4", title: SECOND_PUBLISHED_TITLE, type: "TECHNICAL_REPORT", publishedAt: PUBLISHED_AT, createdAt: CREATED_AT },
      { id: "d5", title: "UNPUBLISHED DRAFT — fifth row, beyond the preview limit", publishedAt: null, type: "COST_ANALYSIS", createdAt: CREATED_AT },
    ],
    documentCount: 7,
    lastDiscoveryAt: DISCOVERY_AT,
    ...overrides,
  };
}

/** Everything the built view could possibly put in front of a reader, as text. */
function renderedText(value: unknown): string {
  return JSON.stringify(value);
}

describe("buildEngagementOverview — CLIENT", () => {
  const view = buildEngagementOverview("CLIENT", source());
  const text = renderedText(view);

  it("withholds findings entirely rather than flagging them", () => {
    // `null`, not an object with zeroes or a `hidden` flag: nothing to recover.
    expect(view.findings).toBeNull();
  });

  it("carries no severity count anywhere in the view model", () => {
    for (const severity of ["CRITICAL", "HIGH", "MEDIUM", "LOW", "INFORMATIONAL"]) {
      expect(text).not.toContain(severity);
    }
  });

  it("carries no discovery date and no document count", () => {
    // Not a bare year: published deliverable timestamps legitimately carry one.
    expect(text).not.toContain(DISCOVERY_AT.toISOString());
    expect(text).not.toContain(DISCOVERY_AT.toLocaleDateString());
    expect(text).not.toContain("Discovery");
    expect(text).not.toContain("Documents");
    // The document count (7) must not survive in any stat card.
    expect(view.statCards.map((c) => c.value)).not.toContain(7);
  });

  it("lists published deliverable titles only", () => {
    expect(view.deliverables.items.map((d) => d.title)).toEqual([
      PUBLISHED_TITLE,
      SECOND_PUBLISHED_TITLE,
    ]);
    for (const title of [DRAFT_TITLE, SECOND_DRAFT_TITLE]) {
      expect(text).not.toContain(title);
    }
    expect(text).not.toContain("UNPUBLISHED DRAFT");
  });

  it("every listed deliverable has a publishedAt", () => {
    expect(view.deliverables.items.every((d) => d.publishedAt !== null)).toBe(true);
  });

  it("offers no link to a page it would be refused on", () => {
    expect(view.statCards).toEqual([]);
    expect(view.quickLinks).toEqual([]);
    expect(view.deliverables.viewAllHref).toBeNull();
  });

  it("lists nothing when every deliverable is unpublished", () => {
    const onlyDrafts = buildEngagementOverview(
      "CLIENT",
      source({
        deliverables: [
          { id: "d1", title: DRAFT_TITLE, type: "COST_ANALYSIS", publishedAt: null, createdAt: CREATED_AT },
        ],
      }),
    );
    expect(onlyDrafts.deliverables.items).toEqual([]);
  });

  // The two cases below pin the bugs a read-only reviewer found in the first
  // cut of this module: the filter applied *after* the four-row preview cap,
  // and the cap applied to a CLIENT at all.

  it("is not hidden behind drafts that fill the preview cap", () => {
    const buried = buildEngagementOverview(
      "CLIENT",
      source({
        deliverables: [
          { id: "d1", title: `${DRAFT_TITLE} 1`, type: "COST_ANALYSIS", publishedAt: null, createdAt: CREATED_AT },
          { id: "d2", title: `${DRAFT_TITLE} 2`, type: "COST_ANALYSIS", publishedAt: null, createdAt: CREATED_AT },
          { id: "d3", title: `${DRAFT_TITLE} 3`, type: "COST_ANALYSIS", publishedAt: null, createdAt: CREATED_AT },
          { id: "d4", title: `${DRAFT_TITLE} 4`, type: "COST_ANALYSIS", publishedAt: null, createdAt: CREATED_AT },
          { id: "d5", title: PUBLISHED_TITLE, type: "EXECUTIVE_SUMMARY", publishedAt: PUBLISHED_AT, createdAt: CREATED_AT },
        ],
      }),
    );
    // Slicing before filtering would have thrown the one published row away.
    expect(buried.deliverables.items.map((d) => d.title)).toEqual([PUBLISHED_TITLE]);
  });

  it("receives every published deliverable, not a capped preview", () => {
    // A CLIENT has no "View all" and no deliverables index — `/deliverables`
    // and `/client-deliverables` are both gated at `engagement:readInternal` —
    // so a cap here would make the oldest published rows unreachable.
    const many = Array.from({ length: 9 }, (_, i) => ({
      id: `pub${i}`,
      title: `Published Report ${i} for Example Org`,
      type: "TECHNICAL_REPORT",
      publishedAt: PUBLISHED_AT,
      createdAt: CREATED_AT,
    }));
    const view9 = buildEngagementOverview("CLIENT", source({ deliverables: many }));
    expect(view9.deliverables.items).toHaveLength(9);
    expect(view9.deliverables.viewAllHref).toBeNull();
  });
});

describe("buildEngagementOverview — a role with no grants", () => {
  // A stale session, a hand-edited row or a role added to the enum without a
  // policy decision must fail closed, exactly as `roleCan` does.
  for (const role of [null, undefined, "NOT_A_ROLE" as unknown as UserRole]) {
    it(`withholds everything for ${String(role)}`, () => {
      const view = buildEngagementOverview(role, source());
      expect(view.findings).toBeNull();
      expect(view.statCards).toEqual([]);
      expect(view.quickLinks).toEqual([]);
      expect(view.deliverables.viewAllHref).toBeNull();
      expect(view.deliverables.items.every((d) => d.publishedAt !== null)).toBe(true);
    });
  }
});

describe("buildEngagementOverview — internal roles keep everything", () => {
  for (const role of INTERNAL_ROLES) {
    describe(role, () => {
      const view = buildEngagementOverview(role, source());

      it("receives the full severity breakdown", () => {
        expect(view.findings).not.toBeNull();
        expect(view.findings!.total).toBe(6);
        expect(view.findings!.bySeverity).toEqual({
          CRITICAL: 2,
          HIGH: 1,
          MEDIUM: 1,
          LOW: 1,
          INFORMATIONAL: 1,
        });
        expect(view.findings!.maxSeverityCount).toBe(2);
        expect(view.findings!.liveCount).toBe(3);
        expect(view.findings!.aiCount).toBe(3);
      });

      it("receives unpublished deliverable titles, newest first, capped at four", () => {
        expect(view.deliverables.items).toHaveLength(4);
        expect(view.deliverables.items.map((d) => d.title)).toContain(DRAFT_TITLE);
        expect(view.deliverables.viewAllHref).toBe(`/engagements/${ENGAGEMENT_ID}/deliverables`);
      });

      it("receives every stat card and every quick link", () => {
        expect(view.statCards.map((c) => c.key)).toEqual([
          "findings",
          "documents",
          "deliverables",
          "discovery",
        ]);
        expect(view.statCards.find((c) => c.key === "documents")!.value).toBe(7);
        expect(view.statCards.find((c) => c.key === "discovery")!.label).toBe("Last discovery");
        expect(view.quickLinks).toHaveLength(7);
      });

      it("builds hrefs under the engagement it was given", () => {
        for (const link of [...view.quickLinks, ...view.statCards]) {
          expect(link.href.startsWith(`/engagements/${ENGAGEMENT_ID}/`)).toBe(true);
        }
      });
    });
  }
});

describe("buildEngagementOverview — empty-state labelling", () => {
  it("names the discovery card 'Discovery' when none has completed", () => {
    const view = buildEngagementOverview("ANALYST", source({ lastDiscoveryAt: null }));
    const card = view.statCards.find((c) => c.key === "discovery")!;
    expect(card.label).toBe("Discovery");
    expect(card.value).toBe("Not run");
    expect(card.accent).toBe(false);
  });

  it("reports a zero max severity count rather than -Infinity with no findings", () => {
    const view = buildEngagementOverview("ANALYST", source({ findings: [] }));
    expect(view.findings!.maxSeverityCount).toBe(0);
    expect(view.findings!.total).toBe(0);
  });
});

// ── Dashboard card ──────────────────────────────────────────────────────────

function cardSource(overrides: Partial<EngagementCardSource> = {}): EngagementCardSource {
  return {
    id: ENGAGEMENT_ID,
    name: "Example Org Cloud Network Assessment",
    clientOrg: "Example Org",
    status: "ANALYSIS",
    updatedAt: CREATED_AT,
    findingCount: 42,
    documentCount: 7,
    ...overrides,
  };
}

describe("buildEngagementCardView", () => {
  it("gives a CLIENT no finding or document count and no delete control", () => {
    const card = buildEngagementCardView("CLIENT", cardSource());
    expect(card.stats).toEqual([]);
    expect(card.canDelete).toBe(false);
    expect(renderedText(card)).not.toContain("42");
  });

  it("fails closed for an unknown role", () => {
    const card = buildEngagementCardView(null, cardSource());
    expect(card.stats).toEqual([]);
    expect(card.canDelete).toBe(false);
  });

  it("gives internal roles both counts", () => {
    for (const role of INTERNAL_ROLES) {
      const card = buildEngagementCardView(role, cardSource());
      expect(card.stats.map((s) => s.value)).toEqual([42, 7]);
    }
  });

  it("offers the delete control to ADMIN only", () => {
    for (const role of ALL_ROLES) {
      expect(buildEngagementCardView(role, cardSource()).canDelete).toBe(role === "ADMIN");
    }
  });

  it("passes the engagement's own fields through untouched", () => {
    const card = buildEngagementCardView("CLIENT", cardSource());
    expect(card.id).toBe(ENGAGEMENT_ID);
    expect(card.clientOrg).toBe("Example Org");
    expect(card.status).toBe("ANALYSIS");
  });
});
