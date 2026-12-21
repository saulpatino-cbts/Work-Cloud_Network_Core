"use server";

import { assertAiEngineReady } from "@/lib/ai-engine";
import { AiEngineUnavailableError } from "@/lib/ai-engine-rules";
import { authorizeEngagement, denialMessage, requireSession } from "@/lib/engagement-authz";
import { prisma } from "@/lib/prisma";
import { analyzeEngagement, type AnalysisFocus } from "@/lib/openai";
import { checkRateLimit } from "@/lib/rate-limit";
import { safeErrorFields } from "@/lib/safe-error-log";
import { revalidatePath } from "next/cache";

const ANALYSIS_RATE_LIMITED_MESSAGE = "Too many analysis requests. Please wait a minute and try again.";
// Non-admins get this instead of the engine's configuration detail (CORE #179,
// L-3) — the same contract as the copilot chat route.
const ANALYSIS_UNAVAILABLE_MESSAGE =
  "AI analysis is not available right now. Contact an administrator.";
const ANALYSIS_FAILED_MESSAGE =
  "AI analysis failed. Check that the active AI engine is reachable, then try again — the error class and status have been logged.";

/**
 * Engine configuration messages (no key, missing data-egress acknowledgement)
 * are written for the operator and carry no secrets, but they describe the
 * appliance's AI configuration — show them to platform admins only.
 */
async function unavailableMessage(err: AiEngineUnavailableError): Promise<string> {
  const caller = await requireSession();
  return caller?.platformRole === "ADMIN"
    ? `AI analysis is unavailable: ${err.message}`
    : ANALYSIS_UNAVAILABLE_MESSAGE;
}

/** Preflight (CORE #179, M-1): null when a completion can run, else the error to return. */
async function engineNotReady(scope: string): Promise<string | null> {
  try {
    await assertAiEngineReady();
    return null;
  } catch (err) {
    if (err instanceof AiEngineUnavailableError) return unavailableMessage(err);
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
    if (msg.includes("401") || msg.includes("PermissionDenied") || msg.includes("lacks the required")) {
      return { error: "AI analysis failed: the web app is missing the required 'Cognitive Services User' access on the active AI resource." };
    }
    if (err instanceof AiEngineUnavailableError) {
      return { error: await unavailableMessage(err) };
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

  // Every focus failed: leave the existing AI findings and the engagement
  // status exactly as they were (CORE #179, M-1).
  if (failed === settled.length) {
    const unavailable = settled.find(
      (r): r is PromiseRejectedResult =>
        r.status === "rejected" && r.reason instanceof AiEngineUnavailableError,
    );
    if (unavailable) {
      return { error: await unavailableMessage(unavailable.reason as AiEngineUnavailableError) };
    }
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

  // A partially failed run that produced nothing new is not a replacement:
  // keep the existing AI findings and status and report the failure.
  if (failed > 0 && unique.length === 0) {
    const first = settled.find((r): r is PromiseRejectedResult => r.status === "rejected");
    console.error("[runAllAnalysis][error]", safeErrorFields(first?.reason));
    return {
      error: `${failed} of ${settled.length} analysis types failed and the rest produced no findings; existing AI findings were kept. Check active AI engine connectivity.`,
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
