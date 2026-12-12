import type { UserRole } from "@prisma/client";

import { type Capability, roleCan } from "./authz";

// CORE #196 Decision 2: a CLIENT sees the engagement and its *published*
// deliverables only.
//
// The engagement overview page is gated at `engagement:read`, which CLIENT
// holds, and until this module existed its content was not filtered: finding
// severity counts, unpublished deliverable titles (labelled "Draft"), the
// document count and the last discovery date all rendered for every member.
//
// Two rules shape this file.
//
//  1. **Withheld data is absent, not flagged.** A React Server Component that
//     receives a value and declines to render it still serialises that value
//     into the RSC payload when it crosses into a client component, and still
//     holds it in server memory. So the filtering happens *here*, before the
//     page builds any JSX: `findings` is `null` for a viewer without
//     `engagement:readInternal`, and `deliverables.items` contains only rows
//     with a `publishedAt`. There is no "hidden" flag for a determined reader
//     to find.
//
//  2. **No call site hardcodes a role.** Every card and link declares the
//     `Capability` its target page is gated on, and this module resolves it
//     through `roleCan`. A link cannot drift away from the gate on the page it
//     points at without someone editing the declaration next to it.
//
// This module is deliberately pure: no Prisma, no React, no session. It takes
// the role and the already-fetched rows and returns what may be rendered, so
// `engagement-overview-view.test.ts` can drive every role through it directly.

export const SEVERITY_ORDER = ["CRITICAL", "HIGH", "MEDIUM", "LOW", "INFORMATIONAL"] as const;

export type Severity = (typeof SEVERITY_ORDER)[number];

/** A finding row, reduced to the two columns the overview counts. */
export interface OverviewFinding {
  severity: string;
  aiGenerated: boolean;
}

/** A deliverable row as the overview lists it. */
export interface OverviewDeliverable {
  id: string;
  title: string;
  type: string;
  publishedAt: Date | null;
  createdAt: Date;
}

/** Everything the page has fetched, before any capability filtering. */
export interface EngagementOverviewSource {
  engagementId: string;
  findings: readonly OverviewFinding[];
  deliverables: readonly OverviewDeliverable[];
  documentCount: number;
  /** Completion time of the most recent COMPLETED discovery job, or null. */
  lastDiscoveryAt: Date | null;
}

export interface FindingsView {
  bySeverity: Record<Severity, number>;
  total: number;
  /** The largest per-severity count, for scaling the bars. */
  maxSeverityCount: number;
  /** Findings that came from discovery rather than AI analysis. */
  liveCount: number;
  aiCount: number;
  viewAllHref: string;
}

export interface DeliverablesView {
  items: OverviewDeliverable[];
  /** The deliverables index, or null when the viewer may not open it. */
  viewAllHref: string | null;
}

export interface StatCardView {
  key: string;
  label: string;
  value: string | number;
  href: string;
  accent: boolean;
}

export interface QuickLinkView {
  label: string;
  desc: string;
  href: string;
  icon: string;
}

export interface EngagementOverviewView {
  findings: FindingsView | null;
  deliverables: DeliverablesView;
  statCards: StatCardView[];
  quickLinks: QuickLinkView[];
}

/** How many deliverables the overview lists before "View all". */
const DELIVERABLE_PREVIEW_LIMIT = 4;

/**
 * The "Jump to" grid. `capability` is the gate on the page each link targets
 * (see `app/(dashboard)/engagements/[id]/<href>/page.tsx`); a viewer without it
 * would get `notFound()`, so the link is not rendered for them.
 */
const QUICK_LINKS: readonly (QuickLinkView & { capability: Capability })[] = [
  { label: "Connections",  desc: "Cloud credentials & discovery runs",    href: "connections",  capability: "engagement:readInternal", icon: "M13 10V3L4 14h7v7l9-11h-7z" },
  { label: "Findings",     desc: "Security risk matrix & AI analysis",    href: "findings",     capability: "engagement:readInternal", icon: "M12 9v2m0 4h.01M10.29 3.86L1.82 18a2 2 0 001.71 3h16.94a2 2 0 001.71-3L13.71 3.86a2 2 0 00-3.42 0z" },
  { label: "Inventory",    desc: "VNets, NSGs, IPs & resources",          href: "inventory",    capability: "engagement:readInternal", icon: "M4 6h16M4 10h16M4 14h16M4 18h16" },
  { label: "Diagram",      desc: "Build and export architecture diagrams", href: "diagram",     capability: "engagement:readInternal", icon: "M7 8h10M7 12h7m-7 4h10M5 4h14a2 2 0 012 2v12a2 2 0 01-2 2H5a2 2 0 01-2-2V6a2 2 0 012-2z" },
  { label: "Documents",    desc: "Upload configs & architecture notes",   href: "documents",    capability: "engagement:readInternal", icon: "M9 12h6m-6 4h6m2 5H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z" },
  { label: "Deliverables", desc: "Generate & publish reports",            href: "deliverables", capability: "engagement:readInternal", icon: "M5 8h14M5 8a2 2 0 110-4h14a2 2 0 110 4M5 8v10a2 2 0 002 2h10a2 2 0 002-2V8m-9 4h4" },
  { label: "Presentation", desc: "Interactive full-report view",          href: "presentation", capability: "engagement:readInternal", icon: "M8 13v-1m4 1v-3m4 3V8M8 21l4-4 4 4M3 4h18M4 4h16v12a1 1 0 01-1 1H5a1 1 0 01-1-1V4z" },
];

/** The engagement sub-path the deliverables index lives at. */
const DELIVERABLES_PATH = "deliverables";
const DELIVERABLES_CAPABILITY: Capability = "engagement:readInternal";
const FINDINGS_PATH = "findings";
const FINDINGS_CAPABILITY: Capability = "engagement:readInternal";

/**
 * The stat row. Each card both *reports* a number drawn from work in progress
 * and *links* to an internal page, so one capability covers both: a viewer who
 * may not open the page may not have the number either.
 */
const STAT_CARDS: readonly {
  key: string;
  label: string;
  href: string;
  capability: Capability;
  value: (source: EngagementOverviewSource) => string | number;
  accent: (source: EngagementOverviewSource) => boolean;
  /** Overrides `label` when the source says the activity has not happened. */
  emptyLabel?: string;
}[] = [
  {
    key: "findings",
    label: "Total findings",
    href: FINDINGS_PATH,
    capability: FINDINGS_CAPABILITY,
    value: (s) => s.findings.length,
    accent: (s) => s.findings.length > 0,
  },
  {
    key: "documents",
    label: "Documents",
    href: "documents",
    capability: "engagement:readInternal",
    value: (s) => s.documentCount,
    accent: () => false,
  },
  {
    key: "deliverables",
    label: "Deliverables",
    href: DELIVERABLES_PATH,
    capability: DELIVERABLES_CAPABILITY,
    value: (s) => s.deliverables.length,
    accent: () => false,
  },
  {
    key: "discovery",
    label: "Last discovery",
    emptyLabel: "Discovery",
    href: "connections",
    capability: "engagement:readInternal",
    value: (s) => (s.lastDiscoveryAt ? s.lastDiscoveryAt.toLocaleDateString() : "Not run"),
    accent: (s) => s.lastDiscoveryAt !== null,
  },
];

function engagementHref(engagementId: string, path: string): string {
  return path === "" ? `/engagements/${engagementId}` : `/engagements/${engagementId}/${path}`;
}

function buildFindingsView(
  source: EngagementOverviewSource,
  engagementId: string,
): FindingsView {
  const bySeverity = Object.fromEntries(
    SEVERITY_ORDER.map((severity) => [
      severity,
      source.findings.filter((f) => f.severity === severity).length,
    ]),
  ) as Record<Severity, number>;

  return {
    bySeverity,
    total: source.findings.length,
    maxSeverityCount: Math.max(0, ...SEVERITY_ORDER.map((s) => bySeverity[s])),
    liveCount: source.findings.filter((f) => !f.aiGenerated).length,
    aiCount: source.findings.filter((f) => f.aiGenerated).length,
    viewAllHref: engagementHref(engagementId, FINDINGS_PATH),
  };
}

/**
 * What `role` may see on the engagement overview.
 *
 * A null or unrecognised role is treated exactly as a role holding nothing:
 * `roleCan` fails closed, so the result carries no findings, no internal links
 * and only published deliverables. The page still gates itself with
 * `requireEngagement` — this function narrows what a permitted viewer sees, it
 * never stands in for the gate.
 */
export function buildEngagementOverview(
  role: UserRole | null | undefined,
  source: EngagementOverviewSource,
): EngagementOverviewView {
  const { engagementId } = source;
  const canReadInternal = roleCan(role, "engagement:readInternal");

  // Work in progress is withheld by *removing* it, not by flagging it: a page
  // that never receives the counts cannot serialise them to the browser.
  const findings = canReadInternal ? buildFindingsView(source, engagementId) : null;

  // A CLIENT sees published deliverables only. The overview is, today, the one
  // place they can see them at all — `client-deliverables` is the staff-side
  // publishing screen and is gated at `engagement:readInternal`.
  //
  // The four-row cap is therefore a *preview* cap for internal roles only: they
  // get `viewAllHref` and the `/deliverables` index behind it. Capping a CLIENT
  // would silently drop their oldest published deliverables — rows are ordered
  // newest first — with no "View all" and no other page to reach them from, so
  // a CLIENT gets every published row. Filter first, then cap: capping first
  // would let four drafts hide a published deliverable.
  const published = source.deliverables.filter((d) => d.publishedAt !== null);
  const visibleDeliverables = canReadInternal
    ? [...source.deliverables].slice(0, DELIVERABLE_PREVIEW_LIMIT)
    : published;

  return {
    findings,
    deliverables: {
      items: visibleDeliverables,
      viewAllHref: roleCan(role, DELIVERABLES_CAPABILITY)
        ? engagementHref(engagementId, DELIVERABLES_PATH)
        : null,
    },
    statCards: STAT_CARDS.filter((card) => roleCan(role, card.capability)).map((card) => ({
      key: card.key,
      label: card.emptyLabel && !card.accent(source) ? card.emptyLabel : card.label,
      value: card.value(source),
      href: engagementHref(engagementId, card.href),
      accent: card.accent(source),
    })),
    quickLinks: QUICK_LINKS.filter((link) => roleCan(role, link.capability)).map((link) => ({
      label: link.label,
      desc: link.desc,
      href: engagementHref(engagementId, link.href),
      icon: link.icon,
    })),
  };
}

// ── Dashboard engagement card ───────────────────────────────────────────────
//
// The engagement list at /dashboard is the second place Decision 2 reaches: it
// renders a findings count and a document count on every card, and a Delete
// control, for every member of the engagement — a CLIENT included. Those are
// the same work-in-progress numbers the overview withholds, so they are
// withheld the same way and by the same rule.

export interface EngagementCardSource {
  id: string;
  name: string;
  clientOrg: string;
  status: string;
  updatedAt: Date;
  findingCount: number;
  documentCount: number;
}

export interface EngagementCardStat {
  key: string;
  label: string;
  value: number;
  icon: string;
}

/**
 * Deliberately *not* `extends EngagementCardSource`. Spreading the source into
 * the view model would carry `findingCount` and `documentCount` through to the
 * page untouched, and the dashboard cards are rendered inside a client
 * boundary — the withheld numbers would reach the browser in the payload while
 * no JSX displayed them, which is the exact failure this module exists to
 * prevent. Only the fields below leave this function.
 */
export interface EngagementCardView {
  id: string;
  name: string;
  clientOrg: string;
  status: string;
  updatedAt: Date;
  /** Empty for a viewer without `engagement:readInternal`. */
  stats: EngagementCardStat[];
  canDelete: boolean;
}

const CARD_STATS: readonly {
  key: string;
  label: string;
  capability: Capability;
  icon: string;
  value: (source: EngagementCardSource) => number;
}[] = [
  {
    key: "findings",
    label: "findings",
    capability: "engagement:readInternal",
    icon: "M12 9v2m0 4h.01M10.29 3.86L1.82 18a2 2 0 001.71 3h16.94a2 2 0 001.71-3L13.71 3.86a2 2 0 00-3.42 0z",
    value: (s) => s.findingCount,
  },
  {
    key: "documents",
    label: "docs",
    capability: "engagement:readInternal",
    icon: "M9 12h6m-6 4h6m2 5H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z",
    value: (s) => s.documentCount,
  },
];

/**
 * What `role` may see of one engagement on the dashboard list.
 *
 * `canDelete` only decides whether the control is offered; `deleteEngagement`
 * makes the real decision and is unchanged.
 */
export function buildEngagementCardView(
  role: UserRole | null | undefined,
  source: EngagementCardSource,
): EngagementCardView {
  return {
    id: source.id,
    name: source.name,
    clientOrg: source.clientOrg,
    status: source.status,
    updatedAt: source.updatedAt,
    stats: CARD_STATS.filter((stat) => roleCan(role, stat.capability)).map((stat) => ({
      key: stat.key,
      label: stat.label,
      value: stat.value(source),
      icon: stat.icon,
    })),
    canDelete: roleCan(role, "engagement:delete"),
  };
}
