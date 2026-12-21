"use server";

import { assertAiEngineReady } from "@/lib/ai-engine";
import { aiEngineRefusalMessage, isAiEngineRefusal } from "@/lib/ai-engine-preflight";
import { authorizeEngagement, denialMessage } from "@/lib/engagement-authz";
import { prisma } from "@/lib/prisma";
import { analyzeEngagement, FOCUS_LABELS, type AnalysisFocus } from "@/lib/openai";
import { checkRateLimit } from "@/lib/rate-limit";
import { safeErrorFields } from "@/lib/safe-error-log";
import { revalidatePath } from "next/cache";

const ANALYSIS_RATE_LIMITED_MESSAGE = "Too many analysis requests. Please wait a minute and try again.";
/**
 * Label for engine refusals. Admins see the refusal detail and everyone else a
 * generic message (CORE #179, L-3), via the shared rule in ai-engine-preflight.
 */
const ANALYSIS_LABEL = "AI analysis";
const ANALYSIS_FAILED_MESSAGE =
  "AI analysis failed. Check that the active AI engine is reachable, then try again — the error class and status have been logged.";

/** Preflight (CORE #179, M-1): null when a completion can run, else the error to return. */
async function engineNotReady(scope: string): Promise<string | null> {
  try {
    await assertAiEngineReady();
    return null;
  } catch (err) {
    const refusal = await aiEngineRefusalMessage(err, ANALYSIS_LABEL);
    if (refusal) return refusal;
    console.error(`[${scope}][preflight]`, safeErrorFields(err));
    return ANALYSIS_FAILED_MESSAGE;
  }
}

const ALL_FOCUSES: AnalysisFocus[] = [
  "general",
  "zero_trust",
  "compliance_nist",
  "compliance_cis",
  "well_architected",
  "remediation_priority",
  "traffic_flow",
  "dependency_chains",
  "interconnect",
  "routing_decisions",
  "resilience",
];

export async function runAnalysis(
  _prev: { error?: string; success?: boolean; count?: number } | null,
  formData: FormData,
): Promise<{ error?: string; success?: boolean; count?: number }> {
  const engagementId = formData.get("engagementId") as string | null;
  const focus = (formData.get("focus") as AnalysisFocus | null) ?? "general";
  if (!engagementId) return { error: "Missing engagement ID." };

  const gate = await authorizeEngagement(engagementId, "analysis:run");
  if (!gate.ok) return { error: denialMessage(gate) };

  // CORE #179 (F-05): every run is a paid AI call carrying assessment data;
  // same 5-per-60s default as deliverable generation.
  if (!(await checkRateLimit(gate.userId, "runAnalysis"))) {
    return { error: ANALYSIS_RATE_LIMITED_MESSAGE };
  }

  const notReady = await engineNotReady("runAnalysis");
  if (notReady) return { error: notReady };

  // Gather all three data sources in parallel
  const [documents, existingFindings, latestJob] = await Promise.all([
    prisma.ingestedDocument.findMany({
      where: { engagementId, parsedText: { not: null } },
      select: { fileName: true, parsedText: true },
    }),
    prisma.finding.findMany({
      where: { engagementId },
      select: { title: true, severity: true, category: true, description: true },
    }),
    prisma.discoveryJob
      .findFirst({
        where: { engagementId, status: "COMPLETED" },
        orderBy: { completedAt: "desc" },
        select: { topologyJson: true },
      })
      .catch(() => null), // table may not be migrated in all envs
  ]);

  const hasTopology = !!latestJob?.topologyJson;
  const hasDocs = documents.length > 0;

  if (!hasTopology && !hasDocs) {
    return {
      error:
        "No data to analyze. Run a discovery first to capture topology, or upload network documents.",
    };
  }

  let rawFindings;
  try {
    rawFindings = await analyzeEngagement({
      topologyJson: latestJob?.topologyJson ?? null,
      documents: documents.map((d) => ({ fileName: d.fileName, text: d.parsedText! })),
      existingFindings,
      focus,
    });
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err);
    // CORE #179 (F-12): SDK errors can carry request metadata; log only the
    // error class and HTTP status, never the whole object.
    console.error("[runAnalysis][error]", safeErrorFields(err));
    const refusal = await aiEngineRefusalMessage(err, ANALYSIS_LABEL);
    if (refusal) return { error: refusal };
    if (msg.includes("401") || msg.includes("PermissionDenied") || msg.includes("lacks the required")) {
      return { error: "AI analysis failed: the web app is missing the required 'Cognitive Services User' access on the active AI resource." };
    }
    return { error: ANALYSIS_FAILED_MESSAGE };
  }

  const existingTitles = new Set(existingFindings.map((f) => f.title.toLowerCase().trim()));
  const newFindings = rawFindings.filter((f) => !existingTitles.has(f.title.toLowerCase().trim()));

  if (newFindings.length > 0) {
    await prisma.finding.createMany({
      data: newFindings.map((f) => ({
        engagementId,
        title: f.title,
        severity: f.severity,
        category: f.category,
        description: f.description,
        recommendation: f.recommendation,
        aiGenerated: true,
      })),
    });
  }

  await prisma.engagement.update({
    where: { id: engagementId },
    data: { status: "ANALYSIS" },
  });

  revalidatePath(`/engagements/${engagementId}`);
  return { success: true, count: newFindings.length };
}

export async function runAllAnalysis(
  _prev: { error?: string; success?: boolean; count?: number } | null,
  formData: FormData,
): Promise<{ error?: string; success?: boolean; count?: number }> {
  const engagementId = formData.get("engagementId") as string | null;
  if (!engagementId) return { error: "Missing engagement ID." };

  const gate = await authorizeEngagement(engagementId, "analysis:run");
  if (!gate.ok) return { error: denialMessage(gate) };

  // Checked before anything below, so a refused run changes nothing.
  if (!(await checkRateLimit(gate.userId, "runAllAnalysis"))) {
    return { error: ANALYSIS_RATE_LIMITED_MESSAGE };
  }

  // CORE #179 (M-1): refuse before reading or replacing anything when no
  // completion can run (no BYO acknowledgement, no key, engine unconfigured).
  const notReady = await engineNotReady("runAllAnalysis");
  if (notReady) return { error: notReady };

  const [documents, existingFindings, priorAiFindings, latestJob] = await Promise.all([
    prisma.ingestedDocument.findMany({
      where: { engagementId, parsedText: { not: null } },
      select: { fileName: true, parsedText: true },
    }),
    // Only analyst findings: the AI findings are replaced below, so they must
    // neither steer the prompt nor suppress their own regenerated titles.
    prisma.finding.findMany({
      where: { engagementId, aiGenerated: false },
      select: { title: true, severity: true, category: true, description: true },
    }),
    // The AI findings this run replaces, captured before the provider calls:
    // AI findings another run or compliance check writes while these calls
    // are in flight are not this run's to delete.
    prisma.finding.findMany({
      where: { engagementId, aiGenerated: true },
      select: { id: true },
    }),
    prisma.discoveryJob
      .findFirst({
        where: { engagementId, status: "COMPLETED" },
        orderBy: { completedAt: "desc" },
        select: { topologyJson: true },
      })
      .catch(() => null),
  ]);

  if (!latestJob?.topologyJson && documents.length === 0) {
    return { error: "No data to analyze. Run a discovery first or upload documents." };
  }

  const docInput = documents.map((d) => ({ fileName: d.fileName, text: d.parsedText! }));
  const topologyJson = latestJob?.topologyJson ?? null;

  // Run all focuses in parallel; collect any that succeed
  const settled = await Promise.allSettled(
    ALL_FOCUSES.map((focus) =>
      analyzeEngagement({ topologyJson, documents: docInput, existingFindings, focus }),
    ),
  );

  const allRaw = settled.flatMap((r) => (r.status === "fulfilled" ? r.value : []));
  const failed = settled.filter((r) => r.status === "rejected").length;

  // An engine refusal in any focus (for example the acknowledgement withdrawn
  // while the calls ran) ends the run before any write, even when other foci
  // succeeded: a partial set must not replace the AI findings (PR #305 review).
  const refused = settled.find(
    (r): r is PromiseRejectedResult => r.status === "rejected" && isAiEngineRefusal(r.reason),
  );
  const refusal = refused ? await aiEngineRefusalMessage(refused.reason, ANALYSIS_LABEL) : null;
  if (refusal) return { error: refusal };

  // Every focus failed: leave the existing AI findings and the engagement
  // status exactly as they were (CORE #179, M-1).
  if (failed === settled.length) {
    const first = settled.find((r): r is PromiseRejectedResult => r.status === "rejected");
    console.error("[runAllAnalysis][error]", safeErrorFields(first?.reason));
    return { error: `All ${failed} analysis types failed. Check active AI engine connectivity.` };
  }

  // Deduplicate by title (case-insensitive) against each other + analyst findings
  const seen = new Set(existingFindings.map((f) => f.title.toLowerCase()));
  const unique = allRaw.filter((f) => {
    const key = f.title.toLowerCase();
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });

  // A partially failed run is not a replacement when it has something to lose:
  // the AI findings are not tagged by focus, so replacing them would delete
  // the failed foci's findings too. Keep the existing AI findings and status
  // and report the failure. With no prior AI findings nothing is deleted, so
  // the partial set is still written (PR #305 review).
  if (failed > 0 && (unique.length === 0 || priorAiFindings.length > 0)) {
    // The fixed labels of the failed foci, so an operator can see which one
    // keeps failing; never error text (PR #305 review).
    const failedFoci = ALL_FOCUSES.filter((_, i) => settled[i].status === "rejected").map((f) => FOCUS_LABELS[f]);
    const first = settled.find((r): r is PromiseRejectedResult => r.status === "rejected");
    console.error("[runAllAnalysis][error]", { failedFoci }, safeErrorFields(first?.reason));
    const outcome = unique.length === 0 ? "the rest produced no findings" : "a partial run does not replace them";
    return {
      error: `${failed} of ${settled.length} analysis types failed (${failedFoci.join(", ")}) and ${outcome}; existing AI findings were kept. Check active AI engine connectivity and run the analysis again.`,
    };
  }

  // Replace semantics, atomically: the stale AI findings go only in the same
  // transaction that writes their replacements, and only the ones read before
  // the provider calls.
  await prisma.$transaction([
    prisma.finding.deleteMany({
      where: { engagementId, aiGenerated: true, id: { in: priorAiFindings.map((f) => f.id) } },
    }),
    prisma.finding.createMany({
      data: unique.map((f) => ({
        engagementId,
        title: f.title,
        severity: f.severity,
        category: f.category,
        description: f.description,
        recommendation: f.recommendation,
        aiGenerated: true,
      })),
    }),
    prisma.engagement.update({
      where: { id: engagementId },
      data: { status: "ANALYSIS" },
    }),
  ]);

  revalidatePath(`/engagements/${engagementId}`);
  return { success: true, count: unique.length };
}
