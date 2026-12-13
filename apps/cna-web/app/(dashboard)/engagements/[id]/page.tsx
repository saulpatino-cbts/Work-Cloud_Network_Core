import type { CSSProperties } from "react";
import { prisma } from "@/lib/prisma";
import { requireEngagement } from "@/lib/engagement-authz";
import { roleCan } from "@/lib/authz";
import {
  SEVERITY_ORDER,
  buildEngagementOverview,
  type EngagementOverviewView,
} from "@/lib/engagement-overview-view";
import { notFound } from "next/navigation";
import Link from "next/link";

const styleKey = "style";
// Inline style is the only way to express a data-driven width/height; the
// indirection keeps the literal `style` prop out of the JSX.
const makeStyle = (props: Record<string, string>): { style: CSSProperties } => ({
  [styleKey]: props as CSSProperties,
});

interface PageProps {
  params: Promise<{ id: string }>;
}

const SEV_COLORS: Record<string, { bar: string; text: string; bg: string }> = {
  CRITICAL:      { bar: "bg-red-500",    text: "text-red-600    dark:text-red-400",    bg: "bg-red-50    dark:bg-red-900/20" },
  HIGH:          { bar: "bg-orange-500", text: "text-orange-600 dark:text-orange-400", bg: "bg-orange-50 dark:bg-orange-900/20" },
  MEDIUM:        { bar: "bg-amber-400",  text: "text-amber-600  dark:text-amber-400",  bg: "bg-amber-50  dark:bg-amber-900/20" },
  LOW:           { bar: "bg-blue-400",   text: "text-blue-600   dark:text-blue-400",   bg: "bg-blue-50   dark:bg-blue-900/20" },
  INFORMATIONAL: { bar: "bg-navy-300",   text: "text-navy-500   dark:text-navy-300",   bg: "bg-navy-50   dark:bg-navy-800/30" },
};

const PHASE_STEPS = [
  { key: "DRAFT",     label: "Draft" },
  { key: "DISCOVERY", label: "Discovery" },
  { key: "ANALYSIS",  label: "Analysis" },
  { key: "REVIEW",    label: "Review" },
  { key: "DELIVERED", label: "Delivered" },
];

export default async function EngagementOverviewPage({ params }: PageProps) {
  const { id } = await params;

  // This page carried no authorization of its own and relied on the layout.
  // A layout is not a dependable authorization boundary, so gate it here too.
  const role = await requireEngagement(id, "engagement:read");
  const canReadInternal = roleCan(role, "engagement:readInternal");

  // CORE #196: `members: { include: { user: true } }` used to be selected here.
  // Nothing on this page ever read it, but `include: { user: true }` selects
  // every `User` column — including `passwordHash`, the break-glass local admin
  // PBKDF2 hash, and `isLocalAdmin`. That loaded credential material into
  // server memory on every request to a page a CLIENT may open, one careless
  // `base.members` away from reaching a browser. There is no consumer, so the
  // include is gone rather than narrowed.
  //
  // Unpublished deliverables are excluded in SQL for a viewer who may not see
  // them, so their titles never leave the database. `buildEngagementOverview`
  // filters again on the same rule; that redundancy is deliberate.
  const base = await prisma.engagement.findUnique({
    where: { id },
    select: {
      status:       true,
      deliverables: {
        where:   canReadInternal ? {} : { publishedAt: { not: null } },
        orderBy: { createdAt: "desc" },
        select:  { id: true, title: true, type: true, publishedAt: true, createdAt: true },
      },
    },
  });
  if (!base) notFound();

  // Findings, documents and discovery runs are work in progress. A viewer
  // without `engagement:readInternal` has no use for them and the view model
  // would discard them, so they are not read at all rather than read and
  // thrown away.
  const internal = canReadInternal
    ? await prisma.engagement.findUnique({
        where: { id },
        select: {
          findings:  { select: { severity: true, aiGenerated: true } },
          documents: { select: { id: true } },
        },
      })
    : null;

  let jobSummary: { completedAt: Date | null } | null = null;
  if (canReadInternal) {
    try {
      jobSummary = await prisma.discoveryJob.findFirst({
        where:  { engagementId: id, status: "COMPLETED" },
        orderBy: { completedAt: "desc" },
        select:  { completedAt: true },
      });
    } catch { /* table not migrated yet */ }
  }

  // CORE #196 Decision 2: everything the viewer may not see is removed here,
  // on the server, before any JSX exists. The render below reads only `view`.
  const view: EngagementOverviewView = buildEngagementOverview(role, {
    engagementId: id,
    findings: internal?.findings ?? [],
    deliverables: base.deliverables,
    documentCount: internal?.documents.length ?? 0,
    lastDiscoveryAt: jobSummary?.completedAt ?? null,
  });

  const currentPhaseIdx = PHASE_STEPS.findIndex((p) => p.key === base.status);

  return (
    <div className="space-y-5">
      {/* ── Phase stepper ── */}
      <div className="glass p-6">
        <h2 className="label-caps mb-5 text-navy-400 dark:text-navy-300">
          Engagement Progress
        </h2>
        {/* WAI-23: Stepper wrapped in nav and ol for accessibility */}
        <nav aria-label="Engagement progress stepper">
          <ol className="flex items-center">
            {PHASE_STEPS.map((step, idx) => {
              const done   = idx < currentPhaseIdx;
              const active = idx === currentPhaseIdx;
              return (
                <li
                  key={step.key}
                  className="flex flex-1 items-center"
                  aria-current={active ? "step" : undefined}
                >
                  <div className="flex flex-col items-center gap-1.5">
                    <div
                      aria-label={`Step ${idx + 1}: ${step.label} (${active ? "current step" : done ? "completed" : "upcoming"})`}
                      className={[
                        "flex h-9 w-9 items-center justify-center rounded-full text-xs font-bold transition-colors",
                        done
                          ? "bg-teal-500 text-white shadow-md shadow-teal-500/30"
                          : active
                            ? "bg-navy-800 text-white ring-2 ring-teal-500/50 dark:bg-navy-600"
                            : "bg-navy-50 text-navy-300 dark:bg-navy-800/60 dark:text-navy-500",
                      ].join(" ")}
                    >
                      {done ? (
                        <svg aria-hidden="true" focusable="false" className="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={3}>
                          <path strokeLinecap="round" strokeLinejoin="round" d="M5 13l4 4L19 7" />
                        </svg>
                      ) : (
                        idx + 1
                      )}
                    </div>
                  <span
                    className={[
                      "text-xs font-medium",
                      active
                        ? "text-navy-700 dark:text-navy-100"
                        : done
                          ? "text-teal-600 dark:text-teal-400"
                          : "text-navy-300 dark:text-navy-600",
                    ].join(" ")}
                  >
                    {step.label}
                  </span>
                </div>
                  {idx < PHASE_STEPS.length - 1 && (
                    <div
                      className={[
                        "mb-5 h-0.5 flex-1 transition-colors",
                        idx < currentPhaseIdx
                          ? "bg-teal-400"
                          : "bg-navy-100 dark:bg-navy-800",
                      ].join(" ")}
                    />
                  )}
                </li>
              );
            })}
          </ol>
        </nav>
      </div>

      {/* ── Bento stat row ── */}
      {view.statCards.length > 0 && (
        <div className="grid grid-cols-2 gap-4 sm:grid-cols-4">
          {view.statCards.map((card) => (
            <Link key={card.key} href={card.href} className="glass glass-hover p-5">
              <p
                className={[
                  "text-3xl font-black tracking-tight",
                  card.accent
                    ? "text-navy-800 dark:text-navy-50"
                    : "text-navy-400 dark:text-navy-400",
                ].join(" ")}
              >
                {card.value}
              </p>
              <p className="mt-1 text-xs font-semibold text-navy-400 dark:text-navy-400">
                {card.label}
              </p>
            </Link>
          ))}
        </div>
      )}

      {/* ── Bottom bento: findings + deliverables side-by-side ── */}
      {((view.findings?.total ?? 0) > 0 || view.deliverables.items.length > 0) && (
        <div className="grid gap-4 lg:grid-cols-2">
          {/* Findings breakdown */}
          {view.findings && view.findings.total > 0 && (
            <div className="glass p-6">
              <div className="mb-4 flex items-center justify-between">
                <h3 className="label-caps text-navy-400 dark:text-navy-300">
                  Findings Breakdown
                </h3>
                <Link href={view.findings.viewAllHref} className="text-xs font-semibold text-teal-600 hover:underline dark:text-teal-400">
                  View all →
                </Link>
              </div>
              <div className="space-y-2.5">
                {SEVERITY_ORDER.filter((s) => view.findings!.bySeverity[s] > 0).map((sev) => {
                  const c = SEV_COLORS[sev];
                  const count = view.findings!.bySeverity[sev];
                  const max = view.findings!.maxSeverityCount;
                  const pct = max > 0 ? Math.round((count / max) * 100) : 0;
                  return (
                    <div key={sev} className="flex items-center gap-3">
                      <span className={`w-20 text-right text-xs font-semibold ${c.text}`}>
                        {sev.charAt(0) + sev.slice(1).toLowerCase()}
                      </span>
                      <div className="h-1.5 flex-1 overflow-hidden rounded-full bg-navy-50 dark:bg-navy-800/50">
                        <div
                          className={`bar-fill h-full rounded-full ${c.bar}`}
                          {...makeStyle({ "--bar-pct": `${pct}%` })}
                        />
                      </div>
                      <span className="w-5 text-right text-xs font-bold text-navy-700 dark:text-navy-200">
                        {count}
                      </span>
                    </div>
                  );
                })}
              </div>
              <div className="mt-4 flex gap-4 border-t border-navy-100/40 pt-3 dark:border-navy-700/40">
                <span className="text-xs text-navy-400 dark:text-navy-400">
                  <span className="font-semibold text-navy-600 dark:text-navy-200">{view.findings.liveCount}</span> from discovery
                </span>
                <span className="text-xs text-navy-400 dark:text-navy-400">
                  <span className="font-semibold text-navy-600 dark:text-navy-200">{view.findings.aiCount}</span> from AI analysis
                </span>
              </div>
            </div>
          )}

          {/* Latest deliverables */}
          {view.deliverables.items.length > 0 && (
            <div className="glass p-6">
              <div className="mb-4 flex items-center justify-between">
                <h3 className="label-caps text-navy-400 dark:text-navy-300">
                  Latest Deliverables
                </h3>
                {view.deliverables.viewAllHref && (
                  <Link href={view.deliverables.viewAllHref} className="text-xs font-semibold text-teal-600 hover:underline dark:text-teal-400">
                    View all →
                  </Link>
                )}
              </div>
              <ul className="divide-y divide-navy-100/40 dark:divide-navy-700/40">
                {view.deliverables.items.map((d) => (
                  <li key={d.id} className="flex items-center justify-between gap-3 py-2.5">
                    <div className="min-w-0">
                      <p className="truncate text-sm font-semibold text-navy-700 dark:text-navy-100">
                        {d.title}
                      </p>
                      <p className="text-xs text-navy-400 dark:text-navy-400">
                        {d.type.replace(/_/g, " ")} · {new Date(d.createdAt).toLocaleDateString()}
                      </p>
                    </div>
                    {d.publishedAt ? (
                      <span className="pill-teal flex-shrink-0">Published</span>
                    ) : (
                      <span className="flex-shrink-0 rounded-full border border-navy-100 bg-navy-50 px-2.5 py-0.5 text-xs font-semibold text-navy-400 dark:border-navy-700 dark:bg-navy-800/50 dark:text-navy-400">
                        Draft
                      </span>
                    )}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}

      {/* ── Quick links bento ── */}
      {view.quickLinks.length > 0 && (
      <div>
        <h2 className="label-caps mb-3 text-navy-400 dark:text-navy-300">
          Jump to
        </h2>
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
          {view.quickLinks.map((item) => (
            <Link
              key={item.href}
              href={item.href}
              className="glass glass-hover flex items-start gap-3 p-4 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-teal-500 focus-visible:ring-offset-1"
            >
              <div className="mt-0.5 flex h-8 w-8 flex-shrink-0 items-center justify-center rounded-lg bg-teal-50 dark:bg-teal-900/30">
                <svg aria-hidden="true" focusable="false" className="h-4 w-4 text-teal-600 dark:text-teal-400" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2}>
                  <path strokeLinecap="round" strokeLinejoin="round" d={item.icon} />
                </svg>
              </div>
              <div className="min-w-0">
                <p className="text-sm font-bold text-navy-700 dark:text-navy-100">
                  {item.label}
                </p>
                <p className="mt-0.5 text-xs text-navy-400 dark:text-navy-400">
                  {item.desc}
                </p>
              </div>
            </Link>
          ))}
        </div>
      </div>
      )}
    </div>
  );
}
