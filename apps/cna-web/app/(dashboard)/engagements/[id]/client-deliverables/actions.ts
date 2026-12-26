"use server";

import { authorizeEngagement, denialMessage, recordRefusedGate } from "@/lib/engagement-authz";
import { prisma } from "@/lib/prisma";
import { revalidatePath } from "next/cache";
import { after } from "next/server";
import type { DeliverableContext } from "@/lib/openai";
import { generateComprehensiveReport, type ProgressUpdate } from "@/lib/report-orchestrator";
import { deleteBlob, uploadDeliverable } from "@/lib/blob";
import {
  isBlobStorageAvailable, isPortalPublishingAvailable,
  PORTAL_UNAVAILABLE_MESSAGE, STORAGE_UNAVAILABLE_MESSAGE,
} from "@/lib/storage";
import { sanitizeBackendDetail } from "@/lib/summarize-error";
import { apiHeaders } from "@/lib/api-client";
import {
  DELETE_LIVE_GENERATION_MESSAGE, completeAndPublishReplacing, createDeliverablesExclusive, deletableWhere,
  discardBlobUnlessReferenced, finishDeliverable, isLiveGeneration, leaseClaimFields, withDeliverableHeartbeat,
  writeIfOwned,
} from "@/lib/job-lease";
import { FATAL_STEP_ID } from "@/lib/deliverable-failure";
import { recordAuditEvent } from "@/lib/audit";
import { checkRateLimit } from "@/lib/rate-limit";
import { safeErrorFields } from "@/lib/safe-error-log";
import { aiGenerationNotReadyMessage } from "@/lib/ai-engine-preflight";
import {
  boundPortalTtlHours,
  portalLinkBase,
  PORTAL_BASE_URL_UNAVAILABLE,
  PORTAL_TOKEN_DEFAULT_TTL_HOURS,
  signPortalToken,
  tokenExpirySeconds,
} from "@/lib/portal-token";
import { randomBytes } from "node:crypto";

// ─── Multi-subscription topology merge (same pattern as deliverables/actions.ts) ─
async function getMergedTopologyJson(engagementId: string): Promise<string | null> {
  const completedJobs = await prisma.discoveryJob.findMany({
    where: { engagementId, status: "COMPLETED" },
    orderBy: { completedAt: "desc" },
    select: { topologyJson: true, credentialId: true },
    take: 100,
  }).catch(() => []);

  if (!completedJobs.length) return null;

  const latestByCredential = new Map<string, string>();
  for (const job of completedJobs) {
    const key = job.credentialId ?? "__none__";
    if (!latestByCredential.has(key) && job.topologyJson) {
      latestByCredential.set(key, job.topologyJson);
    }
  }

  if (latestByCredential.size === 0) return null;
  if (latestByCredential.size === 1) return [...latestByCredential.values()][0];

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

// ─── Create Interactive Assessment with AI-generated content ──────────────────

const INTERACTIVE_TYPE = "INTERACTIVE_ASSESSMENT" as const;
// CORE #164: shown when an interactive assessment is still generating.
const INTERACTIVE_IN_PROGRESS_MESSAGE =
  "An interactive assessment is already being generated for this engagement. Wait for it to finish, then generate again.";

// The interactive assessment is the sectioned comprehensive report, so it goes
// through the same multi-pass orchestrator the deliverables page uses. That is
// 12+ AI calls, well past the Front Door / Container Apps ingress timeouts, so
// the row is created up front with status RUNNING and the generation is handed
// to next/server after(). The button polls getDeliverableProgress().

/**
 * CORE #310: make a completed replacement the published assessment, then
 * remove the replaced rows' blobs (after the commit; storage is not
 * transactional). A lost lease publishes nothing and discards only the new blob.
 */
async function publishReplacement(
  deliverableId: string,
  engagementId: string,
  publishedBy: string,
  data: { content: string; blobPath: string | null; progressLog: string },
): Promise<void> {
  const { blobPath } = data;
  const finished = await completeAndPublishReplacing(
    deliverableId, data, { engagementId, type: INTERACTIVE_TYPE, publishedBy },
  );
  if (!finished.ok) {
    // Lease lost (row replaced by a newer generation, deleted or reaped).
    console.warn("[runInteractiveAssessmentInBackground][lease-lost]", deliverableId);
    if (blobPath) await deleteBlob(blobPath, engagementId).catch(() => {});
    return;
  }
  const stale = finished.replacedBlobPaths.filter((path) => path !== blobPath);
  await Promise.all(stale.map((path) => deleteBlob(path, engagementId).catch(() => {})));
}

async function runInteractiveAssessmentInBackground(
  deliverableId: string,
  engagementId: string,
  ctx: DeliverableContext,
  publishedBy: string,
): Promise<void> {
  const steps: ProgressUpdate[] = [];
  // CORE #164: lease-guarded writes — see lib/job-lease.ts.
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
      const fileName = `interactive_assessment-${Date.now()}.md`;
      blobPath = await uploadDeliverable(engagementId, fileName, content).catch(() => null);
      // CORE #310: publish this row and remove the one it replaces in one
      // transaction, only now that the replacement exists. Until here the
      // previously published assessment stayed live, so a failed generation
      // leaves the client with what they had.
      await publishReplacement(deliverableId, engagementId, publishedBy, {
        content, blobPath, progressLog: JSON.stringify(steps),
      });
    } catch (err) {
      console.error("[runInteractiveAssessmentInBackground][error]", safeErrorFields(err));
      const msg = err instanceof Error ? err.message : String(err);
      const label =
        msg.includes("401") || msg.includes("PermissionDenied") || msg.includes("lacks the required")
          ? "Generation failed: the web app is missing the required 'Cognitive Services User' access on the active AI resource."
          : "Generation failed — the error has been logged. Retry, or contact your administrator if it persists.";
      await finishDeliverable(deliverableId, "FAILED", {
        progressLog: JSON.stringify([...steps, { stepId: FATAL_STEP_ID, label, status: "failed" }]),
      }).catch(() => false);
      if (blobPath) await discardBlobUnlessReferenced(deliverableId, blobPath, engagementId);
    }
  });
}

const INTERACTIVE_ASSESSMENT_RATE_LIMITED_MESSAGE =
  "Too many assessment requests. Please wait a minute and try again.";

// Create a single INTERACTIVE_ASSESSMENT deliverable record (replaces existing).
// Returns as soon as the row exists; generation continues in the background.
export async function createInteractiveAssessment(
  engagementId: string,
): Promise<{ error?: string; success?: boolean; deliverableId?: string }> {
  // Interactive assessment blobs use the configured Azure or S3 backend.
  if (!isBlobStorageAvailable()) return { error: STORAGE_UNAVAILABLE_MESSAGE };

  // The deliverable row below is created unpublished and becomes the published
  // assessment, replacing the current one, when generation completes (CORE
  // #310) — it is a publish, not a draft.
  const gate = await authorizeEngagement(engagementId, "deliverable:publish");
  if (!gate.ok) return { error: denialMessage(gate) };

  // CORE #179 (F-05): a sectioned report is a dozen paid AI calls carrying
  // assessment data, and it replaces the published one — throttle before any
  // read or delete. Same 5-per-60s default as deliverable generation.
  if (!(await checkRateLimit(gate.userId, "createInteractiveAssessment"))) {
    return { error: INTERACTIVE_ASSESSMENT_RATE_LIMITED_MESSAGE };
  }

  // CORE #179 (R-1): the published assessment is replaced below and failed
  // sections become placeholders, so refuse before any read or delete when the
  // engine cannot run (e.g. BYO without its data-egress acknowledgement).
  const notReady = await aiGenerationNotReadyMessage("createInteractiveAssessment");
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
      where: { engagementId, type: { not: "INTERACTIVE_ASSESSMENT" } },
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
    return { error: "No findings yet. Run discovery and/or AI analysis before generating the interactive assessment." };
  }

  const mergedTopologyJson = await getMergedTopologyJson(engagementId);
  const date = new Date().toISOString().split("T")[0];
  const title = `${engagement.clientOrg} — Interactive Assessment — ${date}`;

  const ctx: DeliverableContext = {
    type: "COMPREHENSIVE_ASSESSMENT",
    title,
    clientOrg: engagement.clientOrg,
    engagementName: engagement.name,
    findings,
    topologyJson: mergedTopologyJson,
    documents: documents.map((d) => ({ fileName: d.fileName, text: d.parsedText! })),
    customerLogoUrl: null,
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

  // CORE #164: one live interactive generation per engagement. Under the
  // per-engagement lock (stale rows reaped first), refuse while one is RUNNING;
  // otherwise create a fresh leased RUNNING row in the same transaction, so a
  // live run's row is never deleted under it.
  //
  // CORE #310: the replacement is created UNPUBLISHED and the published
  // assessment is kept; the runner swaps them atomically on COMPLETED. Only
  // earlier terminal rows that are not the published assessment (a failed or
  // interrupted attempt) are cleared here.
  const created = await createDeliverablesExclusive(engagementId, [INTERACTIVE_TYPE], async (tx) => {
    await tx.deliverable.deleteMany({
      where: {
        engagementId,
        type: INTERACTIVE_TYPE,
        status: { not: "RUNNING" },
        NOT: { status: "COMPLETED", publishedAt: { not: null } },
      },
    });
    return tx.deliverable.create({
      data: {
        engagementId,
        type: INTERACTIVE_TYPE,
        title,
        status: "RUNNING",
        progressLog: "[]",
        ...leaseClaimFields(),
      },
    });
  });
  if (!created.ok) return { error: INTERACTIVE_IN_PROGRESS_MESSAGE };
  const record = created.value;

  after(() => runInteractiveAssessmentInBackground(record.id, engagementId, ctx, gate.userId));

  revalidatePath(`/engagements/${engagementId}`);
  return { success: true, deliverableId: record.id };
}

// Delete a deliverable (any type) — canonical delete used from client-deliverables page
export async function deleteDeliverableFromPortal(formData: FormData) {
  const deliverableId = formData.get("deliverableId") as string | null;
  const engagementId = formData.get("engagementId") as string | null;
  if (!deliverableId || !engagementId) return;

  const gate = await authorizeEngagement(engagementId, "deliverable:publish");
  if (!gate.ok) return;

  // SEC-002 / C5: authorise on the target row's engagement. DATA-001 / C6:
  // delete the backing blob (best-effort) before removing the row so customer
  // artifacts are not orphaned in object storage.
  const record = await prisma.deliverable.findFirst({
    where: { id: deliverableId, engagementId },
    select: { blobPath: true, status: true, heartbeatAt: true, updatedAt: true },
  });
  if (!record) return;
  // CORE #164: never delete a live generation under its runner — that would
  // free the duplicate guard for a concurrent second run. Expired leases may go.
  if (isLiveGeneration(record)) {
    console.warn("[deleteDeliverableFromPortal][refused-live]", deliverableId, DELETE_LIVE_GENERATION_MESSAGE);
    return;
  }
  // Scope storage cleanup to this authorized engagement on either cloud.
  if (record.blobPath && isBlobStorageAvailable()) {
    try {
      await deleteBlob(record.blobPath, engagementId);
    } catch (err) {
      console.error(`[deleteDeliverableFromPortal] blob delete failed for ${record.blobPath}; deleting row anyway (orphaned blob):`, err);
    }
  }

  await prisma.deliverable.deleteMany({ where: { AND: [{ id: deliverableId, engagementId }, deletableWhere()] } });
  revalidatePath(`/engagements/${engagementId}`);
}

// Delete an uploaded document
export async function deleteDocument(formData: FormData) {
  const documentId = formData.get("documentId") as string | null;
  const engagementId = formData.get("engagementId") as string | null;
  if (!documentId || !engagementId) return;

  const gate = await authorizeEngagement(engagementId, "document:manage");
  if (!gate.ok) return;

  // SEC-002 / C5: authorise on the target row's engagement. DATA-001 / C6:
  // delete the backing blob (best-effort) before removing the row.
  const record = await prisma.ingestedDocument.findFirst({
    where: { id: documentId, engagementId },
    select: { blobPath: true },
  });
  if (!record) return;
  // Scope storage cleanup to this authorized engagement on either cloud.
  if (record.blobPath && isBlobStorageAvailable()) {
    try {
      await deleteBlob(record.blobPath, engagementId);
    } catch (err) {
      console.error(`[deleteDocument] blob delete failed for ${record.blobPath}; deleting row anyway (orphaned blob):`, err);
    }
  }

  await prisma.ingestedDocument.deleteMany({ where: { id: documentId, engagementId } });
  revalidatePath(`/engagements/${engagementId}`);
}

// ─── Publish client portal ───────────────────────────────────────────────────
// Delegates to the CNA API, which uploads the published deliverables to a
// private per-engagement blob container.
//
// Board CORE #260 changed what the client is handed. The portal may need to be
// reachable for 30 days, and neither cloud can serve a 30-day object URL — an
// Azure user delegation SAS caps at 7 days and an S3 pre-signed URL dies with
// the ECS task session. So this action mints a signed portal access token,
// records it, and asks the API to publish a portal whose links point back at
// THIS appliance. The appliance validates the token per request and mints a
// short-lived object URL then. The link lives 30 days; the object credential
// lives minutes; and the link can be revoked, which no signed URL can be.
//
// Ordering matters and is fail-closed: the token row is written only AFTER the
// API reports a successful publication. If publishing fails, no row exists, so
// the token embedded in anything that was uploaded authenticates to nothing.

export async function publishClientPortal(
  engagementId: string,
  ttlHours: number = PORTAL_TOKEN_DEFAULT_TTL_HOURS,
): Promise<{
  error?: string;
  portalUrl?: string;
  expiresAt?: string;
  deliverableCount?: number;
}> {
  // CR-CORE-01 / AWS-F-04: publishing uploads the deliverables to the
  // appliance's object storage through the API, which picks its deployer from
  // CNA_APPLIANCE_CLOUD (board CORE #70) — both clouds are wired. What is left
  // to guard is an appliance whose storage is not configured at all: disable
  // the control cleanly rather than return a backend storage failure.
  if (!isPortalPublishingAvailable()) return { error: PORTAL_UNAVAILABLE_MESSAGE };

  const gate = await authorizeEngagement(engagementId, "deliverable:publish");
  if (!gate.ok) {
    // Board CORE #261: issuing a 30-day bearer link is an authority worth
    // recording a reach for. No `targetId`: the token id is minted below, and
    // minting one for a refused attempt would put a row in the trail naming a
    // credential that was never issued.
    await recordRefusedGate(gate, {
      action: "portal.access.issue",
      engagementId,
      targetType: "PortalAccessToken",
    });
    return { error: denialMessage(gate) };
  }

  const apiUrl = process.env.CNA_API_INTERNAL_URL;
  if (!apiUrl) return { error: "Discovery API is not configured." };

  // Minted before the publish call because the API bakes this base into every
  // link of the generated portal page. `randomBytes` rather than letting the
  // database default the id: the id must exist before the row does.
  const effectiveTtl = boundPortalTtlHours(ttlHours);
  const tokenId = randomBytes(16).toString("base64url");
  const expiresAt = tokenExpirySeconds(new Date(Date.now() + effectiveTtl * 3600 * 1000));
  let linkBase: string;
  try {
    linkBase = portalLinkBase(signPortalToken({ jti: tokenId, engagementId, expiresAt }));
  } catch (err: unknown) {
    // A missing signing key or public URL. The message is one of this
    // module's own constants, never the underlying error.
    const message = err instanceof Error ? err.message : "";
    return {
      error: message === PORTAL_BASE_URL_UNAVAILABLE
        ? PORTAL_BASE_URL_UNAVAILABLE
        : "This appliance cannot sign a client portal link.",
    };
  }

  try {
    const res = await fetch(`${apiUrl}/publish`, {
      method: "POST",
      headers: apiHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({
        engagement_id: engagementId,
        ttl_hours: effectiveTtl,
        portal_link_base: linkBase,
      }),
    });

    if (!res.ok) {
      const body = (await res.json().catch(() => null)) as { detail?: string } | null;
      return {
        error: sanitizeBackendDetail(
          body?.detail,
          "Publishing the client portal failed. Please try again, or contact your administrator if it persists.",
        ),
      };
    }

    const data = (await res.json()) as {
      portal_url: string;
      expires_at: string;
      deliverable_count: number;
      storage_scope?: string | null;
      index_object?: string | null;
    };

    // The API confirms an appliance-mediated publication by returning the
    // scope it wrote into and the name it gave the portal page. Without both
    // there is nothing for the redirect endpoint to serve, so no token row is
    // written and the link that was baked in stays inert.
    if (!data.storage_scope || !data.index_object) {
      return {
        error:
          "The publishing service did not return an appliance-mediated portal. " +
          "Update the API image and try again.",
      };
    }

    // Republishing SUPERSEDES. The publish just overwrote the objects every
    // older link for this engagement points at, so those links now resolve to
    // content the operator did not publish for their holders — and the
    // "Withdraw portal link" control only ever shows the newest link, so an
    // operator who republished and then withdrew would believe access was gone
    // while an earlier link kept resolving. One link per engagement at a time
    // is the only state an operator can reason about.
    const now = new Date();
    const superseded = await prisma.portalAccessToken.updateMany({
      where: { engagementId, revokedAt: null, expiresAt: { gt: now } },
      data: { revokedAt: now, revokedById: gate.userId },
    });

    await prisma.portalAccessToken.create({
      data: {
        id: tokenId,
        engagementId,
        scope: data.storage_scope,
        cloud: process.env.CNA_APPLIANCE_CLOUD ?? "",
        indexObject: data.index_object,
        expiresAt,
      },
    });

    if (superseded.count > 0) {
      await recordAuditEvent({
        action: "portal.access.revoke",
        actorId: gate.userId,
        actorRole: gate.role,
        engagementId,
        targetType: "PortalAccessToken",
        targetId: tokenId,
        metadata: { revokedCount: superseded.count, reason: "superseded-by-republish" },
      });
    }

    await recordAuditEvent({
      action: "portal.access.issue",
      actorId: gate.userId,
      actorRole: gate.role,
      engagementId,
      targetType: "PortalAccessToken",
      targetId: tokenId,
      metadata: {
        ttlHours: effectiveTtl,
        expiresAt: expiresAt.toISOString(),
        deliverableCount: data.deliverable_count,
      },
    });

    revalidatePath(`/engagements/${engagementId}/client-deliverables`);
    return {
      portalUrl: data.portal_url,
      expiresAt: data.expires_at,
      deliverableCount: data.deliverable_count,
    };
  } catch (err: unknown) {
    // The error NAME only. A fetch or Prisma error renders its input, and
    // this function's inputs include the minted link base — which carries the
    // token. The token never reaches a log line (board CORE #260).
    const name = err instanceof Error ? err.name : "unknown error";
    console.error(`[publishClientPortal] failed: ${name}`);
    return {
      error:
        "Could not reach the publishing service. Please try again, or contact your administrator if it persists.",
    };
  }
}

// ─── Revoke client portal access ─────────────────────────────────────────────
// Board CORE #260. The reason the indirection design was chosen over a longer
// signed URL: a SAS, a pre-signed URL and a CloudFront signed URL are all
// irrevocable once issued — nothing can withdraw them before they expire. At
// seven days that was tolerable. A 30-day bearer link that stays live after a
// client relationship ends is a materially different risk, so withdrawing one
// is a feature, not a follow-on.
//
// Revocation is a row update, and it takes effect on the NEXT request: the
// redirect endpoint reads `revokedAt` on every exchange. An object URL already
// minted keeps working until it expires on its own, which is minutes, not
// days — that short window is the whole point of minting them short.
//
// Every live link for the engagement is withdrawn, not one chosen by id. An
// operator revoking access wants access gone, and leaving an older link alive
// because its id was not the one on screen is the failure mode worth closing.

export async function revokePortalAccess(
  engagementId: string,
): Promise<{ error?: string; revokedCount?: number }> {
  // The same authority that issues a link withdraws it.
  const gate = await authorizeEngagement(engagementId, "deliverable:publish");
  if (!gate.ok) {
    await recordRefusedGate(gate, {
      action: "portal.access.revoke",
      engagementId,
      targetType: "PortalAccessToken",
    });
    return { error: denialMessage(gate) };
  }

  const now = new Date();
  let revokedCount: number;
  try {
    const result = await prisma.portalAccessToken.updateMany({
      where: { engagementId, revokedAt: null, expiresAt: { gt: now } },
      data: { revokedAt: now, revokedById: gate.userId },
    });
    revokedCount = result.count;
  } catch (err) {
    // Name only, for the same reason as the publish path: a Prisma error
    // renders the query it failed on, and this module's queries sit beside
    // the ones that carry a portal token id.
    console.error(`[revokePortalAccess] failed: ${err instanceof Error ? err.name : "unknown error"}`);
    return { error: "Could not withdraw the portal link. Please try again." };
  }

  await recordAuditEvent({
    action: "portal.access.revoke",
    actorId: gate.userId,
    actorRole: gate.role,
    engagementId,
    targetType: "PortalAccessToken",
    metadata: { revokedCount },
  });

  revalidatePath(`/engagements/${engagementId}/client-deliverables`);
  return { revokedCount };
}
