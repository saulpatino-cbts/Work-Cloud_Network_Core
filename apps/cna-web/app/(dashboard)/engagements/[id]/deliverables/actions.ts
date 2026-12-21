"use server";

import { authorizeEngagement, denialMessage } from "@/lib/engagement-authz";
import { prisma } from "@/lib/prisma";
import { deleteBlob, uploadDeliverable } from "@/lib/blob";
import { isBlobStorageAvailable, STORAGE_UNAVAILABLE_MESSAGE } from "@/lib/storage";
import { generateDeliverableContent } from "@/lib/openai";
import type { DeliverableContext, DeliverableType as OpenAIDeliverableType } from "@/lib/openai";
import { generateComprehensiveReport, type ProgressUpdate } from "@/lib/report-orchestrator";
import { revalidatePath } from "next/cache";
import { after } from "next/server";
import type { DeliverableType } from "@prisma/client";
import { checkRateLimit } from "@/lib/rate-limit";
import { apiHeaders } from "@/lib/api-client";
import {
  DELETE_LIVE_GENERATION_MESSAGE,
  completeDeliverableWithEngagement,
  createDeliverablesExclusive,
  deletableWhere,
  discardBlobUnlessReferenced,
  finishDeliverable,
  isLeaseStale,
  isLiveGeneration,
  leaseClaimFields,
  ownedWhere,
  reapStaleDeliverables,
  withDeliverableHeartbeat,
  writeIfOwned,
} from "@/lib/job-lease";
import { FATAL_STEP_ID } from "@/lib/deliverable-failure";

// CORE #164: shown when a generation of the requested type is still live.
const GENERATION_IN_PROGRESS_MESSAGE =
  "An assessment of this type is already being generated for this engagement. Wait for it to finish, then generate again.";

// CORE #164: the owner lost its lease before the guarded completion landed.
const GENERATION_INTERRUPTED_MESSAGE = "This generation was interrupted before it finished. Generate it again.";

// CORE #164: the completion write itself failed (database error) after generation.
const COMPLETION_FAILED_MESSAGE =
  "The assessment was generated but could not be saved. Generate it again, or contact your administrator if it persists.";

// Engagement update applied when a generated assessment completes.
const ENGAGEMENT_REVIEW_UPDATE = { status: "REVIEW" } as const;
import { safeErrorFields } from "@/lib/safe-error-log";
import {
  AI_GENERATION_FAILED_MESSAGE,
  aiEngineRefusalMessage,
  aiGenerationNotReadyMessage,
} from "@/lib/ai-engine-preflight";

// ─── Multi-subscription topology merge ────────────────────────────────────────
// Each CloudCredential is one subscription sync group. We take the latest
// completed job per credential and merge all their topologies into one JSON
// so the assessment covers every scanned subscription, not just the most
// recently synced one.

async function getMergedTopologyJson(engagementId: string): Promise<string | null> {
  const completedJobs = await prisma.discoveryJob.findMany({
    where: { engagementId, status: "COMPLETED" },
    orderBy: { completedAt: "desc" },
    select: { topologyJson: true, credentialId: true },
    take: 100,
  }).catch(() => []);

  if (!completedJobs.length) return null;

  // Latest job per credential
  const latestByCredential = new Map<string, string>();
  for (const job of completedJobs) {
    const key = job.credentialId ?? "__none__";
    if (!latestByCredential.has(key) && job.topologyJson) {
      latestByCredential.set(key, job.topologyJson);
    }
  }

  if (latestByCredential.size === 0) return null;
  if (latestByCredential.size === 1) return [...latestByCredential.values()][0];

  // Merge: deduplicate subscriptions by subscription_id
  let tenantId = "";
  const seenSubIds = new Set<string>();
  const mergedSubs: unknown[] = [];

  for (const json of latestByCredential.values()) {
    try {
      const topo = JSON.parse(json) as { tenant_id?: string; subscriptions?: Array<{ subscription_id?: string }> };
      if (!tenantId && topo.tenant_id) tenantId = topo.tenant_id;
      for (const sub of topo.subscriptions ?? []) {
        if (sub.subscription_id && !seenSubIds.has(sub.subscription_id)) {
          seenSubIds.add(sub.subscription_id);
          mergedSubs.push(sub);
        }
      }
    } catch { /* skip malformed */ }
  }

  return JSON.stringify({ tenant_id: tenantId, subscriptions: mergedSubs });
}

const TYPE_LABELS: Record<string, string> = {
  COMPREHENSIVE_ASSESSMENT: "Comprehensive Assessment",
  EXECUTIVE_SUMMARY: "Executive Summary",
  TECHNICAL_FINDINGS: "Technical Findings",
  REMEDIATION_PLAN: "Remediation Plan",
  SPECIALIZATION_REPORT: "Specialization Report",
  ENCYCLOPEDIA_CONDENSED: "Networking Encyclopedia (Condensed)",
  ENCYCLOPEDIA_EXPANDED: "Networking Encyclopedia (Expanded)",
};

// Encyclopedia editions are rendered by the Python report engine via cna-api
// (not the OpenAI deliverable prompts).
const ENCYCLOPEDIA_EDITIONS: Record<string, "condensed" | "expanded"> = {
  ENCYCLOPEDIA_CONDENSED: "condensed",
  ENCYCLOPEDIA_EXPANDED: "expanded",
};

// COMPREHENSIVE_ASSESSMENT is dispatched to the background orchestrator, not
// generated inline with these single-shot types.
const SINGLE_SHOT_TYPES: OpenAIDeliverableType[] = [
  "EXECUTIVE_SUMMARY",
  "TECHNICAL_FINDINGS",
  "REMEDIATION_PLAN",
  "SPECIALIZATION_REPORT",
];

function buildTitle(type: string, clientOrg: string, seqNum: number): string {
  const label = TYPE_LABELS[type] ?? type.replace(/_/g, " ");
  const date = new Date().toISOString().split("T")[0];
  return `${clientOrg} — ${label} — ${date} — #${seqNum}`;
}

// ─── Background generation for the sectioned Comprehensive Assessment ────────
// Multi-pass generation (12+ AI calls) exceeds the Front Door / Container Apps
// ingress timeouts, so the orchestrator runs via next/server after() and the
// client polls getDeliverableProgress(). Progress steps accumulate in
// Deliverable.progressLog as a JSON array.

async function runComprehensiveInBackground(
  deliverableId: string,
  engagementId: string,
  ctx: DeliverableContext,
): Promise<void> {
  const steps: ProgressUpdate[] = [];
  // CORE #164: every write is lease-guarded — a run whose row was reaped,
  // deleted or replaced writes nothing.
  const persistProgress = async (update: ProgressUpdate) => {
    const existing = steps.findIndex((s) => s.stepId === update.stepId);
    if (existing >= 0) steps[existing] = update;
    else steps.push(update);
    await writeIfOwned(deliverableId, { progressLog: JSON.stringify(steps) })
      .catch(() => false); // progress persistence must never kill the run
  };

  await withDeliverableHeartbeat(deliverableId, async () => {
    // Kept in scope for the error path: a completion write that throws after
    // the upload must not leave the blob orphaned.
    let blobPath: string | null = null;
    try {
      const content = await generateComprehensiveReport(ctx, persistProgress);
      const fileName = `comprehensive_assessment-${Date.now()}.md`;
      blobPath = await uploadDeliverable(engagementId, fileName, content);
      // CORE #164: guarded COMPLETED and engagement → REVIEW commit together.
      const finished = await completeDeliverableWithEngagement(
        deliverableId,
        { content, blobPath, progressLog: JSON.stringify(steps) },
        engagementId,
        ENGAGEMENT_REVIEW_UPDATE,
      );
      if (!finished) {
        await discardOrphanBlob(deliverableId, blobPath, engagementId);
        return;
      }
    } catch (err) {
      console.error("[runComprehensiveInBackground][error]", safeErrorFields(err));
      await finishDeliverable(deliverableId, "FAILED", {
        progressLog: JSON.stringify([...steps, { stepId: FATAL_STEP_ID, label: "Generation failed — the error has been logged. Retry, or contact your administrator if it persists.", status: "failed" }]),
      }).catch(() => false);
      if (blobPath) await discardBlobUnlessReferenced(deliverableId, blobPath, engagementId);
    }
  });
}

async function runSingleShotInBackground(
  deliverableId: string,
  engagementId: string,
  ctx: DeliverableContext,
): Promise<void> {
  await withDeliverableHeartbeat(deliverableId, async () => {
    let blobPath: string | null = null;
    try {
      const content = await generateDeliverableContent(ctx);
      const fileName = `${ctx.type.toLowerCase()}-${Date.now()}-${Math.random().toString(36).slice(2, 6)}.md`;
      blobPath = await uploadDeliverable(engagementId, fileName, content);
      // CORE #164: the engagement moves to REVIEW when a generated assessment
      // completes (atomically with it), not when Generate All is dispatched.
      const finished = await completeDeliverableWithEngagement(
        deliverableId, { content, blobPath }, engagementId, ENGAGEMENT_REVIEW_UPDATE,
      );
      if (!finished) await discardOrphanBlob(deliverableId, blobPath, engagementId);
    } catch (err) {
      console.error("[runSingleShotInBackground][error]", safeErrorFields(err));
      await finishDeliverable(deliverableId, "FAILED").catch((statusError) => {
        console.error("[runSingleShotInBackground][status-update-error]", safeErrorFields(statusError));
        return false;
      });
      if (blobPath) await discardBlobUnlessReferenced(deliverableId, blobPath, engagementId);
    }
  });
}

// The lease was lost after the upload (row reaped, deleted or replaced): the
// blob belongs to no row, so remove it rather than leave it orphaned.
async function discardOrphanBlob(deliverableId: string, blobPath: string, engagementId: string) {
  console.warn("[deliverables][lease-lost]", deliverableId);
  await deleteBlob(blobPath, engagementId).catch(() => {});
}

type ActionResult = { error?: string; success?: boolean };
/** What an inline producer returns: the file to store, or a user-facing error. */
type InlineOutput = { content: string; fileName: string } | { error: string };

/**
 * CORE #164: generate one deliverable inline under the shared duplicate guard.
 * Claims a leased RUNNING row of `type` under the per-engagement lock (stale
 * rows reaped first; refused while a live run of the type exists), runs
 * `produce` with a heartbeat, uploads, then completes guarded together with
 * engagement → REVIEW. A producer error removes our own claim (as before, a
 * failed generation leaves no row); a failing completion write marks the row
 * FAILED (owner-guarded) and removes the blob unless the row references it.
 */
async function generateInlineClaimed(
  engagementId: string,
  type: DeliverableType,
  title: string,
  produce: () => Promise<InlineOutput>,
): Promise<ActionResult> {
  const claimed = await createDeliverablesExclusive(engagementId, [type], (tx) =>
    tx.deliverable.create({
      data: { engagementId, title, type, status: "RUNNING", progressLog: "[]", ...leaseClaimFields() },
      select: { id: true },
    }),
  );
  if (!claimed.ok) return { error: GENERATION_IN_PROGRESS_MESSAGE };
  const rowId = claimed.value.id;
  const releaseClaim = () => prisma.deliverable.deleteMany({ where: ownedWhere(rowId) }).catch(() => null);

  return withDeliverableHeartbeat(rowId, async (): Promise<ActionResult> => {
    let output: InlineOutput;
    let blobPath: string;
    try {
      output = await produce();
      if ("error" in output) {
        await releaseClaim();
        return { error: output.error };
      }
      blobPath = await uploadDeliverable(engagementId, output.fileName, output.content);
    } catch (err) {
      await releaseClaim();
      throw err;
    }

    let finished: boolean;
    try {
      finished = await completeDeliverableWithEngagement(
        rowId, { content: output.content, blobPath }, engagementId, ENGAGEMENT_REVIEW_UPDATE,
      );
    } catch (err) {
      console.error("[generateDeliverable][completion-error]", rowId, err);
      await finishDeliverable(rowId, "FAILED", {
        progressLog: JSON.stringify([{ stepId: FATAL_STEP_ID, label: COMPLETION_FAILED_MESSAGE, status: "failed" }]),
      }).catch(() => false);
      await discardBlobUnlessReferenced(rowId, blobPath, engagementId);
      return { error: COMPLETION_FAILED_MESSAGE };
    }
    if (!finished) {
      await discardOrphanBlob(rowId, blobPath, engagementId);
      return { error: GENERATION_INTERRUPTED_MESSAGE };
    }
    return { success: true };
  });
}

/** Poll target for the deliverables page while a report is QUEUED/RUNNING. */
export async function getDeliverableProgress(
  deliverableId: string,
): Promise<{ status: string; steps: ProgressUpdate[] } | null> {
  const progressSelect = {
    status: true, progressLog: true, engagementId: true, heartbeatAt: true, updatedAt: true,
  } as const;
  let deliverable = await prisma.deliverable.findUnique({
    where: { id: deliverableId },
    select: progressSelect,
  });
  if (!deliverable) return null;

  // Progress of an in-flight generation is work in progress, not published output.
  const gate = await authorizeEngagement(deliverable.engagementId, "engagement:readInternal");
  if (!gate.ok) return null;

  // CORE #164: a row whose runner died (web restart) is reaped here so polling
  // always reaches a terminal state.
  if (isLeaseStale(deliverable) && (await reapStaleDeliverables({ id: deliverableId }).catch(() => 0)) > 0) {
    deliverable = await prisma.deliverable.findUnique({
      where: { id: deliverableId },
      select: progressSelect,
    });
    if (!deliverable) return null;
  }

  let steps: ProgressUpdate[] = [];
  try {
    steps = deliverable.progressLog ? (JSON.parse(deliverable.progressLog) as ProgressUpdate[]) : [];
  } catch { /* malformed progress — return empty */ }
  return { status: deliverable.status, steps };
}

// OWA-07: SSRF Defense - Validate that external image URLs are restricted to trusted domains
function validateLogoUrl(url: string | null): { error?: string } | null {
  if (!url || url.trim() === "") return null;
  try {
    if (!url.startsWith("/")) {
      const parsed = new URL(url);
      const allowedLogoHosts = ["cdn.cbts.com", "storage.azure.com", "githubusercontent.com", "cbts.com"];
      const isAllowed = allowedLogoHosts.some(
        (host) => parsed.hostname === host || parsed.hostname.endsWith("." + host)
      );
      if (!isAllowed) {
        return { error: "Logo URL must be hosted on an approved CDN (e.g., *.cbts.com)." };
      }
    }
    return null;
  } catch {
    return { error: "Invalid customer logo URL format." };
  }
}

// ─── Generate single assessment ───────────────────────────────────────────────

export async function generateDeliverable(
  _prev: { error?: string; success?: boolean } | null,
  formData: FormData,
): Promise<{ error?: string; success?: boolean }> {
  // Generated assessment blobs use the configured Azure or S3 backend.
  if (!isBlobStorageAvailable()) return { error: STORAGE_UNAVAILABLE_MESSAGE };

  const engagementId = formData.get("engagementId") as string | null;
  if (!engagementId) return { error: "Missing required fields." };

  const gate = await authorizeEngagement(engagementId, "deliverable:generate");
  if (!gate.ok) return { error: denialMessage(gate) };

  // OWA-02: Rate limit deliverable generation (5 requests per 60s)
  const isAllowed = await checkRateLimit(gate.userId, "generateDeliverable");
  if (!isAllowed) {
    return { error: "Too many requests. Please wait before generating deliverables again." };
  }

  const type = formData.get("type") as string | null;
  const customerLogoUrl = (formData.get("customerLogoUrl") as string | null) ?? null;
  const validationError = validateLogoUrl(customerLogoUrl);
  if (validationError) return validationError;

  if (!type) return { error: "Missing required fields." };

  // CORE #179 (R-1): AI-generated types create a deliverable row; refuse before
  // any row exists when the engine cannot run. Encyclopedia editions are built
  // by cna-api without an AI call and stay available.
  if (!(type in ENCYCLOPEDIA_EDITIONS)) {
    const notReady = await aiGenerationNotReadyMessage("generateDeliverable");
    if (notReady) return { error: notReady };
  }

  const [engagement, findings, documents, existingDeliverables, credentials] = await Promise.all([
    prisma.engagement.findUnique({ where: { id: engagementId } }),
    prisma.finding.findMany({
      where: { engagementId },
      orderBy: [{ severity: "asc" }, { createdAt: "asc" }],
    }),
    prisma.ingestedDocument.findMany({
      where: { engagementId, parsedText: { not: null } },
      select: { fileName: true, parsedText: true },
    }),
    prisma.deliverable.findMany({
      where: { engagementId },
      orderBy: { createdAt: "desc" },
      select: { type: true, title: true },
    }),
    prisma.cloudCredential.findMany({
      where: { engagementId },
      select: { label: true, platform: true, tenantId: true, subscriptionIds: true },
    }),
  ]);

  if (!engagement) return { error: "Engagement not found." };
  if (findings.length === 0) {
    return { error: "No findings yet. Run discovery and/or AI analysis before generating assessments." };
  }

  // Merged topology from ALL subscription sync groups
  const mergedTopologyJson = await getMergedTopologyJson(engagementId);

  const title = buildTitle(type, engagement.clientOrg, existingDeliverables.length + 1);

  if (type in ENCYCLOPEDIA_EDITIONS) {
    const apiUrl = process.env.CNA_API_INTERNAL_URL;
    if (!apiUrl) return { error: "Report API is not configured (CNA_API_INTERNAL_URL unset)." };
    // CORE #164: encyclopedia editions share the leased, locked claim, so two
    // clicks cannot render the same edition twice concurrently.
    const outcome = await generateInlineClaimed(engagementId, type as DeliverableType, title, async () => {
      try {
        const res = await fetch(`${apiUrl}/reports/${engagementId}/encyclopedia`, {
          method: "POST",
          headers: apiHeaders({ "Content-Type": "application/json" }),
          body: JSON.stringify({
            edition: ENCYCLOPEDIA_EDITIONS[type],
            client_org: engagement.clientOrg,
            engagement_name: engagement.name,
            generated_at: new Date().toISOString(),
          }),
          cache: "no-store",
          signal: AbortSignal.timeout(90_000),
        });
        if (!res.ok) {
          console.error("[generateDeliverable][encyclopedia]", { status: res.status });
          return { error: `Encyclopedia generation failed (API error ${res.status}).` };
        }
        const json = (await res.json().catch(() => null)) as { content?: unknown } | null;
        if (!json || typeof json.content !== "string") {
          return { error: "Encyclopedia generation failed (invalid API response)." };
        }
        return { content: json.content, fileName: `${type.toLowerCase()}-${Date.now()}.html` };
      } catch (err) {
        console.error("[generateDeliverable][encyclopedia][error]", safeErrorFields(err));
        return { error: "Could not reach the report service. Please try again, or contact your administrator if it persists." };
      }
    });
    revalidatePath(`/engagements/${engagementId}`);
    return outcome;
  }
  const deliverableCtx: DeliverableContext = {
    type: type as OpenAIDeliverableType,
    title,
    clientOrg: engagement.clientOrg,
    engagementName: engagement.name,
    findings,
    topologyJson: mergedTopologyJson,
    documents: documents.map((d) => ({ fileName: d.fileName, text: d.parsedText! })),
    customerLogoUrl,
    credentialsInfo: credentials.map((c) => ({
      label: c.label,
      platform: c.platform,
      tenantId: c.tenantId,
      subscriptionIds: c.subscriptionIds,
    })),
    previousAssessments: existingDeliverables.map((d) => ({
      type: d.type,
      title: d.title,
    })),
  };

  // Sectioned Comprehensive Assessment: 12+ AI calls exceed edge timeouts, so
  // create the row immediately (RUNNING) and generate in the background.
  if (type === "COMPREHENSIVE_ASSESSMENT") {
    // CORE #164: one live generation per type per engagement, claimed with a lease.
    const created = await createDeliverablesExclusive(engagementId, ["COMPREHENSIVE_ASSESSMENT"], (tx) =>
      tx.deliverable.create({
        data: {
          engagementId,
          title,
          type: type as DeliverableType,
          status: "RUNNING",
          progressLog: "[]",
          ...leaseClaimFields(),
        },
      }),
    );
    if (!created.ok) return { error: GENERATION_IN_PROGRESS_MESSAGE };
    const row = created.value;
    after(() => runComprehensiveInBackground(row.id, engagementId, deliverableCtx));
    revalidatePath(`/engagements/${engagementId}`);
    return { success: true };
  }

  // CORE #164: single-shot types share the duplicate guard with Generate All —
  // claim a leased RUNNING row under the per-engagement lock (stale rows reaped
  // first), generate inline with a heartbeat, then finish guarded.
  const outcome = await generateInlineClaimed(engagementId, type as DeliverableType, title, async () => {
    try {
      const content = await generateDeliverableContent(deliverableCtx);
      return { content, fileName: `${type.toLowerCase()}-${Date.now()}.md` };
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      console.error("[generateDeliverable][error]", safeErrorFields(err));
      // Same admin-only rule as the preflight for a refusal raised mid-completion.
      // Returning an error releases this call's claimed row (generateInlineClaimed).
      const refusal = await aiEngineRefusalMessage(err);
      if (refusal) return { error: refusal };
      if (msg.includes("401") || msg.includes("PermissionDenied") || msg.includes("lacks the required")) {
        return { error: "AI generation failed: the web app is missing the required 'Cognitive Services User' access on the active AI resource." };
      }
      return { error: AI_GENERATION_FAILED_MESSAGE };
    }
  });

  revalidatePath(`/engagements/${engagementId}`);
  return outcome;
}

// ─── Generate all assessment types ────────────────────────────────────────────

export async function generateAllAssessments(
  _prev: { error?: string; success?: boolean; count?: number } | null,
  formData: FormData,
): Promise<{ error?: string; success?: boolean; count?: number; deliverableIds?: string[] }> {
  // Generated assessment blobs use the configured Azure or S3 backend.
  if (!isBlobStorageAvailable()) return { error: STORAGE_UNAVAILABLE_MESSAGE };

  const engagementId = formData.get("engagementId") as string | null;
  if (!engagementId) return { error: "Missing engagement ID." };

  const gate = await authorizeEngagement(engagementId, "deliverable:generate");
  if (!gate.ok) return { error: denialMessage(gate) };

  // OWA-02: Rate limit generating all assessments (5 requests per 60s)
  const isAllowed = await checkRateLimit(gate.userId, "generateAllAssessments");
  if (!isAllowed) {
    return { error: "Too many requests. Please wait before generating deliverables again." };
  }

  const customerLogoUrl = (formData.get("customerLogoUrl") as string | null) ?? null;
  const validationError = validateLogoUrl(customerLogoUrl);
  if (validationError) return validationError;

  // CORE #179 (R-1): every type here is AI-generated; refuse before any row
  // exists when the engine cannot run.
  const notReady = await aiGenerationNotReadyMessage("generateAllAssessments");
  if (notReady) return { error: notReady };

  const [engagement, findings, documents, existingDeliverables, credentials] = await Promise.all([
    prisma.engagement.findUnique({ where: { id: engagementId } }),
    prisma.finding.findMany({
      where: { engagementId },
      orderBy: [{ severity: "asc" }, { createdAt: "asc" }],
    }),
    prisma.ingestedDocument.findMany({
      where: { engagementId, parsedText: { not: null } },
      select: { fileName: true, parsedText: true },
    }),
    prisma.deliverable.findMany({
      where: { engagementId },
      orderBy: { createdAt: "desc" },
      select: { type: true, title: true },
    }),
    prisma.cloudCredential.findMany({
      where: { engagementId },
      select: { label: true, platform: true, tenantId: true, subscriptionIds: true },
    }),
  ]);

  if (!engagement) return { error: "Engagement not found." };
  if (findings.length === 0) {
    return { error: "No findings yet. Run discovery and/or AI analysis before generating assessments." };
  }

  const docInput = documents.map((d) => ({ fileName: d.fileName, text: d.parsedText! }));
  const mergedTopologyJson = await getMergedTopologyJson(engagementId);
  const credentialsInfo = credentials.map((c) => ({
    label: c.label,
    platform: c.platform,
    tenantId: c.tenantId,
    subscriptionIds: c.subscriptionIds,
  }));
  const previousAssessments = existingDeliverables.map((d) => ({ type: d.type, title: d.title }));

  // Create all rows before dispatch so the page can poll every background job.
  const comprehensiveTitle = buildTitle(
    "COMPREHENSIVE_ASSESSMENT",
    engagement.clientOrg,
    existingDeliverables.length + 1,
  );
  // CORE #164: refuse while any of these types is still generating, and claim
  // every new row with this process's lease in the same create.
  const created = await createDeliverablesExclusive(
    engagementId,
    ["COMPREHENSIVE_ASSESSMENT", ...SINGLE_SHOT_TYPES],
    async (tx) => {
      const lease = leaseClaimFields();
      const newRows = [
        await tx.deliverable.create({
          data: {
            engagementId,
            title: comprehensiveTitle,
            type: "COMPREHENSIVE_ASSESSMENT",
            status: "RUNNING",
            progressLog: "[]",
            ...lease,
          },
        }),
      ];
      for (const [i, type] of SINGLE_SHOT_TYPES.entries()) {
        newRows.push(
          await tx.deliverable.create({
            data: {
              engagementId,
              title: buildTitle(type, engagement.clientOrg, existingDeliverables.length + i + 2),
              type: type as DeliverableType,
              status: "RUNNING",
              progressLog: "[]",
              ...lease,
            },
          }),
        );
      }
      return newRows;
    },
  );
  if (!created.ok) return { error: GENERATION_IN_PROGRESS_MESSAGE };
  const rows = created.value;
  const [comprehensiveRow, ...singleShotRows] = rows;

  after(async () => {
    await Promise.all([
      runComprehensiveInBackground(comprehensiveRow.id, engagementId, {
        type: "COMPREHENSIVE_ASSESSMENT",
        title: comprehensiveTitle,
        clientOrg: engagement.clientOrg,
        engagementName: engagement.name,
        findings,
        topologyJson: mergedTopologyJson,
        documents: docInput,
        customerLogoUrl,
        credentialsInfo,
        previousAssessments,
      }),
      ...singleShotRows.map((row, i) =>
        runSingleShotInBackground(row.id, engagementId, {
          type: SINGLE_SHOT_TYPES[i],
          title: buildTitle(
            SINGLE_SHOT_TYPES[i],
            engagement.clientOrg,
            existingDeliverables.length + i + 2,
          ),
          clientOrg: engagement.clientOrg,
          engagementName: engagement.name,
          findings,
          topologyJson: mergedTopologyJson,
          documents: docInput,
          customerLogoUrl,
          credentialsInfo,
          previousAssessments,
        }),
      ),
    ]);
  });

  // CORE #164: no engagement → REVIEW here. Each runner moves the engagement to
  // REVIEW atomically with its own guarded completion, so an engagement is in
  // REVIEW only once a generated assessment actually exists.
  revalidatePath(`/engagements/${engagementId}`);
  return {
    success: true,
    count: rows.length,
    deliverableIds: rows.map((row) => row.id),
  };
}

// ─── Delete assessment ─────────────────────────────────────────────────────────

export async function deleteDeliverable(formData: FormData) {
  const deliverableId = formData.get("deliverableId") as string | null;
  const engagementId = formData.get("engagementId") as string | null;
  if (!deliverableId || !engagementId) return;

  const gate = await authorizeEngagement(engagementId, "deliverable:generate");
  if (!gate.ok) return;

  // SEC-002 / C5: authorise on the target row's engagement. Scope the lookup and
  // the delete by engagementId so a member of one engagement cannot delete
  // another engagement's deliverable by supplying a mismatched id.
  const record = await prisma.deliverable.findFirst({
    where: { id: deliverableId, engagementId },
    select: { blobPath: true, status: true, heartbeatAt: true, updatedAt: true },
  });
  if (!record) return;
  // CORE #164: never delete a live generation under its runner — that would
  // free the duplicate guard for a concurrent second run. Expired leases may go.
  if (isLiveGeneration(record)) {
    console.warn("[deleteDeliverable][refused-live]", deliverableId, DELETE_LIVE_GENERATION_MESSAGE);
    return;
  }
  // Storage independently validates the row's path against the authorized engagement.
  if (record.blobPath && isBlobStorageAvailable()) {
    await deleteBlob(record.blobPath, engagementId);
  }

  await prisma.deliverable.deleteMany({ where: { AND: [{ id: deliverableId, engagementId }, deletableWhere()] } });
  revalidatePath(`/engagements/${engagementId}`);
}

// ─── Publish assessment ────────────────────────────────────────────────────────

export async function publishDeliverable(formData: FormData) {
  const deliverableId = formData.get("deliverableId") as string | null;
  const engagementId = formData.get("engagementId") as string | null;
  if (!deliverableId || !engagementId) return;

  const gate = await authorizeEngagement(engagementId, "deliverable:publish");
  if (!gate.ok) return;

  // SEC-002 / C5: scope the publish to {id, engagementId} so a member cannot
  // publish another engagement's draft deliverable to a client portal. If the
  // deliverable does not belong to this engagement, nothing is updated and the
  // engagement status is left unchanged.
  const published = await prisma.deliverable.updateMany({
    where: { id: deliverableId, engagementId },
    data: { publishedAt: new Date(), publishedBy: gate.userId },
  });
  if (published.count === 0) return;

  await prisma.engagement.update({
    where: { id: engagementId },
    data: { status: "DELIVERED" },
  });

  revalidatePath(`/engagements/${engagementId}`);
}
