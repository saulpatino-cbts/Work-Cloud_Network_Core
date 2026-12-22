"use server";

import { authorizeEngagement, denialMessage } from "@/lib/engagement-authz";
import { prisma } from "@/lib/prisma";
import { decrypt } from "@/lib/crypto";
import { revalidatePath } from "next/cache";
import { checkRateLimit } from "@/lib/rate-limit";
import { dedupeDiscoveryFindings } from "@/lib/dedupe-findings";
import { apiHeaders } from "@/lib/api-client";
import { sanitizeBackendDetail } from "@/lib/summarize-error";
import { displaySafeJobError } from "@/lib/discovery-job-display";
import { isRunnableCredential } from "@/lib/discovery-readiness";
import type { CloudCredential } from "@prisma/client";
import {
  ACTIVE_DISCOVERY_STATUSES,
  CANCEL_LEGACY_JOB_MESSAGE,
  DISCOVERY_CANCEL_CONFLICT_STATUS,
  DISCOVERY_CANCEL_LEGACY_MARKER,
  DISCOVERY_CANCEL_NOT_FOUND_STATUS,
  DISCOVERY_CREDENTIAL_UNREADABLE_MESSAGE,
  DISCOVERY_UNREACHABLE_MESSAGE,
  cancelQueuedJobLocally,
  claimDiscoveryJobs,
  discoveryReapOutcome,
  failQueuedJob,
  isAlreadyClaimedResponse,
  isFailedClaim,
  reapStaleDiscoveryJobs,
  type ClaimedDiscoveryJob,
} from "@/lib/discovery-jobs";

// Board CORE #193 (security review F1/F2): an appliance-identity credential is
// usable only once it has passed the appliance-identity test, which proves the
// client's role enforces the generated external ID and is not in the
// appliance's own account. Until then discovery refuses it.
const UNVERIFIED_APPLIANCE_CREDENTIAL_ERROR =
  "This AWS credential has not passed Test and save yet. Test it on the Cloud Credentials page first.";

// Review R3: the API answers 422 when a stored credential no longer passes the
// shared validator; its (sanitised) detail says what to re-save, so show it.
const HTTP_UNPROCESSABLE_ENTITY = 422;
const START_REFUSED_FALLBACK = "Discovery refused this credential. Re-save it on Cloud Credentials.";

// CORE #164: the API answers 503 (with Retry-After) when its discovery queue is
// full; the job stays QUEUED there, so it is failed here only while still QUEUED.
const HTTP_SERVICE_UNAVAILABLE = 503;
const DISCOVERY_BUSY_MESSAGE = "The discovery service is busy — try again shortly.";

function applianceCloudFor(cred: CloudCredential): "aws" | "azure" {
  return cred.platform === "AWS" ? "aws" : "azure";
}

// Platform-shaped /discovery/start payload; secrets are decrypted here, at the
// last moment before the internal API call, and never persisted in plaintext.
function buildStartPayload(cred: CloudCredential, jobId: string, engagementId: string) {
  if (cred.platform === "AWS") {
    return {
      job_id: jobId,
      engagement_id: engagementId,
      credential_id: cred.id,
      platform: "AWS",
      aws_role_arn: cred.awsRoleArn,
      // Appliance identity uses only the external ID the appliance generated;
      // a key credential uses the client-chosen one. Never mixed.
      aws_external_id:
        cred.awsAuthMode === "APPLIANCE_IDENTITY" ? cred.awsApplianceExternalId : cred.awsExternalId,
      aws_regions: cred.awsRegions,
      // Board CORE #193: the stored mode travels explicitly, and a key is sent
      // only with ACCESS_KEY, so the API never has to guess between the two.
      aws_auth_mode: cred.awsAuthMode,
      aws_access_key_id: cred.awsAuthMode === "ACCESS_KEY" ? cred.awsAccessKeyId : null,
      aws_secret_access_key:
        cred.awsAuthMode === "ACCESS_KEY" && cred.awsSecretEnc ? decrypt(cred.awsSecretEnc) : null,
    };
  }
  return {
    job_id: jobId,
    engagement_id: engagementId,
    credential_id: cred.id,
    tenant_id: cred.tenantId,
    subscription_ids: cred.subscriptionIds,
    sp_client_id: cred.spClientId,
    sp_client_secret: cred.spSecretEnc ? decrypt(cred.spSecretEnc) : null,
  };
}

/** Result of startAllDiscovery; `alreadyRunning` counts credentials whose job was already active. */
export interface StartAllDiscoveryResult {
  error?: string;
  started?: number;
  alreadyRunning?: number;
  message?: string;
  /** Review R4: labels of appliance-identity credentials not yet verified. */
  skippedUnverified?: string[];
}

function startAllMessage(started: number, alreadyRunning: number, notQueued = 0): string {
  const parts: string[] = [];
  if (started > 0) parts.push(`Started ${started} discovery job(s).`);
  if (alreadyRunning > 0) parts.push(`${alreadyRunning} credential(s) already had discovery in progress — not started again.`);
  if (notQueued > 0) parts.push(`${notQueued} credential(s) could not be queued — try again.`);
  return parts.join(" ");
}

function startFailedStatusMessage(status: number): string {
  return `Discovery failed to start (API error ${status}).`;
}

/**
 * Message for a failed /discovery/start. A 503 means the API's discovery queue
 * is full (DISCOVERY_MAX_PENDING) — say so rather than echoing the body; any
 * other status gets the sanitised backend detail, which names the fix on a 422.
 * CORE #324: the detail is kept only when the job display's allow-list would
 * show it unchanged (an API refusal or fixed message), so a proxy's or load
 * balancer's body never reaches the job row; otherwise the status text is stored.
 */
function startFailureMessage(status: number, body: string, cred: CloudCredential): string {
  if (status === HTTP_SERVICE_UNAVAILABLE) return DISCOVERY_BUSY_MESSAGE;
  const cloud = applianceCloudFor(cred);
  const fallback = startFailedStatusMessage(status);
  const detail = sanitizeBackendDetail(body, fallback, cloud);
  return displaySafeJobError(detail, cloud) === detail ? detail : fallback;
}

/** A start failure whose message is fixed text, safe to store on the job row. */
class DiscoveryStartFailure extends Error {}

/**
 * The job-row reason for a rejected dispatch (CORE #324): a DiscoveryStartFailure
 * carries its fixed text (unreadable credential, unreachable service, or the
 * start-failure message). postDiscoveryStart wraps every failure it raises, so
 * the fallback covers only an unexpected throw, whose text is never stored.
 */
function startFailureReason(rejection: unknown): string {
  return rejection instanceof DiscoveryStartFailure ? rejection.message : DISCOVERY_UNREACHABLE_MESSAGE;
}

/**
 * The /discovery/start body for one job, or a DiscoveryStartFailure carrying
 * DISCOVERY_CREDENTIAL_UNREADABLE_MESSAGE when the stored secret cannot be
 * decrypted (CORE #324): no request is sent, and the raw error stays in the log.
 */
function serializeStartPayload(cred: CloudCredential, jobId: string, engagementId: string): string {
  try {
    return JSON.stringify(buildStartPayload(cred, jobId, engagementId));
  } catch (err: unknown) {
    console.error(`[discovery] job ${jobId}: credential ${cred.id} could not be read:`, err);
    throw new DiscoveryStartFailure(DISCOVERY_CREDENTIAL_UNREADABLE_MESSAGE);
  }
}

/**
 * POST one claimed job to /discovery/start for startAllDiscovery. Resolves
 * "already-running" on a 409 (the API already claimed it — not a failure) and
 * throws the sanitised start-failure message on any other non-2xx.
 */
async function postDiscoveryStart(
  apiUrl: string,
  cred: CloudCredential,
  jobId: string,
  engagementId: string,
): Promise<"started" | "already-running"> {
  // Built before the request: an unreadable credential is not an unreachable service.
  const payload = serializeStartPayload(cred, jobId, engagementId);
  let res: Response;
  let body = "";
  try {
    res = await fetch(`${apiUrl}/discovery/start`, {
      method: "POST",
      headers: apiHeaders({ "Content-Type": "application/json" }),
      body: payload,
    });
    if (isAlreadyClaimedResponse(res.status)) return "already-running";
    if (!res.ok) body = await res.text();
  } catch (err: unknown) {
    // CORE #324: the thrown text stays in the server log; the job row gets the fixed message.
    console.error(`[startAllDiscovery] job ${jobId} could not reach the discovery service:`, err);
    throw new DiscoveryStartFailure(DISCOVERY_UNREACHABLE_MESSAGE);
  }
  if (!res.ok) {
    // Same rule as startDiscovery: the raw body stays in the server log;
    // the job row gets the sanitised detail (failQueuedJob, in the caller).
    console.error(`[startAllDiscovery] job ${jobId} API ${res.status}:`, body.slice(0, 500));
    throw new DiscoveryStartFailure(startFailureMessage(res.status, body, cred));
  }
  return "started";
}

export async function startAllDiscovery(engagementId: string): Promise<StartAllDiscoveryResult> {
  const gate = await authorizeEngagement(engagementId, "discovery:run");
  if (!gate.ok) return { error: denialMessage(gate) };

  // OWA-02: Rate limit starting all discovery (5 requests per 60s)
  const isAllowed = await checkRateLimit(gate.userId, "startAllDiscovery");
  if (!isAllowed) {
    return { error: "Too many requests. Please wait before starting discovery again." };
  }

  const allCredentials = await prisma.cloudCredential.findMany({
    where: { engagementId },
  });
  if (!allCredentials.length) return { error: "No credentials configured." };
  const credentials = allCredentials.filter(isRunnableCredential);
  const skippedUnverified = allCredentials
    .filter((cred) => !isRunnableCredential(cred))
    .map((cred) => cred.label);
  if (skippedUnverified.length) {
    console.warn(
      `startAllDiscovery: skipped ${skippedUnverified.length} unverified credential(s) for engagement ${engagementId}:`,
      skippedUnverified,
    );
  }
  if (!credentials.length) {
    return {
      error: `${UNVERIFIED_APPLIANCE_CREDENTIAL_ERROR} Not verified: ${skippedUnverified.join(", ")}.`,
      skippedUnverified,
    };
  }

  // Clean up legacy duplicate findings at this mutation point (see helper).
  await dedupeDiscoveryFindings(engagementId);

  const apiUrl = process.env.CNA_API_INTERNAL_URL;
  if (!apiUrl) return { error: "Discovery API is not configured." };

  // CORE #164: claim one job per credential (each in its own short transaction
  // under a per-credential advisory lock), reusing any job already
  // QUEUED/RUNNING. A credential whose claim failed is reported and skipped;
  // the others are still dispatched. Each new claim is POSTed as soon as it
  // commits (onClaimed), not after the whole batch, so an early QUEUED job
  // cannot age past the queued-reap cutoff while later credentials are claimed.
  const credById = new Map(credentials.map((cred) => [cred.id, cred]));
  const toDispatch: { cred: CloudCredential; claim: ClaimedDiscoveryJob }[] = [];
  const dispatches: Promise<"started" | "already-running">[] = [];
  let alreadyRunning = 0;
  const claimResults = await claimDiscoveryJobs(engagementId, credentials.map((c) => c.id), (claim) => {
    if (claim.reused) {
      alreadyRunning += 1;
      return;
    }
    const cred = credById.get(claim.credentialId);
    if (!cred) return; // unreachable: every claimed id comes from credentials
    toDispatch.push({ cred, claim });
    // Not awaited here: the next credential is claimed while this POST runs.
    // The no-op catch marks a rejection handled until allSettled reads it below,
    // so a fast failure is not reported as an unhandled rejection meanwhile.
    const dispatch = postDiscoveryStart(apiUrl, cred, claim.job.id, engagementId);
    dispatch.catch(() => {});
    dispatches.push(dispatch);
  });
  const claimFailures = claimResults.filter(isFailedClaim);
  const results = await Promise.allSettled(dispatches);

  let started = 0;
  let failed = claimFailures.length;
  const failures: Promise<boolean>[] = [];
  results.forEach((r, i) => {
    if (r.status === "fulfilled") {
      if (r.value === "already-running") alreadyRunning += 1;
      else started += 1;
      return;
    }
    failed += 1;
    // Only a still-QUEUED job is marked FAILED; the API's own status wins otherwise.
    const reason = startFailureReason(r.reason);
    failures.push(failQueuedJob(toDispatch[i].claim.job.id, reason).catch(() => false));
  });
  if (failed > 0) {
    console.error(
      `startAllDiscovery: ${failed} job(s) failed for engagement ${engagementId}:`,
      results.filter((r) => r.status === "rejected").map((r) => String((r as PromiseRejectedResult).reason)),
    );
    await Promise.all(failures);
    if (started === 0 && alreadyRunning === 0)
      return {
        error: `All ${failed} discovery job(s) failed to start. Check the credential configuration and try again — details are in the job list below.`,
        skippedUnverified,
      };
  }

  revalidatePath(`/engagements/${engagementId}`);
  return {
    started,
    alreadyRunning,
    message: startAllMessage(started, alreadyRunning, claimFailures.length),
    skippedUnverified,
  };
}

export async function startDiscovery(
  _prev: { error?: string; jobId?: string } | null,
  formData: FormData,
): Promise<{ error?: string; jobId?: string }> {
  const engagementId = formData.get("engagementId") as string | null;
  const credentialId = formData.get("credentialId") as string | null;
  if (!engagementId || !credentialId) return { error: "Missing parameters." };

  const gate = await authorizeEngagement(engagementId, "discovery:run");
  if (!gate.ok) return { error: denialMessage(gate) };

  // OWA-02: Rate limit starting single discovery (5 requests per 60s)
  const isAllowed = await checkRateLimit(gate.userId, "startDiscovery");
  if (!isAllowed) {
    return { error: "Too many requests. Please wait before starting discovery again." };
  }

  const cred = await prisma.cloudCredential.findUnique({
    where: { id: credentialId },
  });
  if (!cred || cred.engagementId !== engagementId) return { error: "Credential not found." };
  if (!isRunnableCredential(cred)) return { error: UNVERIFIED_APPLIANCE_CREDENTIAL_ERROR };

  // Clean up legacy duplicate findings at this mutation point (see helper).
  await dedupeDiscoveryFindings(engagementId);

  // CORE #164: one active job per credential — reuse an in-flight job rather
  // than queueing a second, concurrent discovery for the same credential.
  const [claim] = await claimDiscoveryJobs(engagementId, [credentialId]);
  if (isFailedClaim(claim)) return { error: claim.error };
  const job = claim.job;
  if (claim.reused) {
    revalidatePath(`/engagements/${engagementId}`);
    return { jobId: job.id };
  }

  const apiUrl = process.env.CNA_API_INTERNAL_URL;
  if (!apiUrl) {
    await failQueuedJob(job.id, "CNA_API_INTERNAL_URL is not configured.");
    return { error: "Discovery API is not configured." };
  }

  // Built before the request: an unreadable credential is not an unreachable service.
  let payload: string;
  try {
    payload = serializeStartPayload(cred, job.id, engagementId);
  } catch {
    // serializeStartPayload logged the raw error; the job row gets the fixed message.
    await failQueuedJob(job.id, DISCOVERY_CREDENTIAL_UNREADABLE_MESSAGE);
    return { error: DISCOVERY_CREDENTIAL_UNREADABLE_MESSAGE };
  }

  try {
    const res = await fetch(`${apiUrl}/discovery/start`, {
      method: "POST",
      headers: apiHeaders({ "Content-Type": "application/json" }),
      body: payload,
    });

    // 409: the API already claimed this job (no longer QUEUED) — it is running, not failed.
    if (!res.ok && !isAlreadyClaimedResponse(res.status)) {
      // PY-011 / C4: the raw API response body may echo request input (including
      // secrets) — keep it in the server log only and persist a bounded, sanitised
      // summary to the job row that the UI renders.
      const body = await res.text();
      console.error(`[startDiscovery] job ${job.id} API ${res.status}:`, body.slice(0, 500));
      const message = startFailureMessage(res.status, body, cred);
      // Only a still-QUEUED job is marked FAILED; the API's own status wins otherwise.
      await failQueuedJob(job.id, message);
      if (res.status === HTTP_UNPROCESSABLE_ENTITY) {
        // A refusal the API wrote is shown; anything else gets the fixed fallback.
        return { error: message && message !== startFailedStatusMessage(res.status) ? message : START_REFUSED_FALLBACK };
      }
      if (res.status === HTTP_SERVICE_UNAVAILABLE) return { error: DISCOVERY_BUSY_MESSAGE };
      return { error: "Failed to start discovery. Check API logs." };
    }
  } catch (err: unknown) {
    // CORE #324: the thrown text (a fetch failure can name hosts or addresses)
    // stays in the server log; the job row gets the fixed message.
    console.error(`Discovery start failed for job ${job.id}:`, err);
    await failQueuedJob(job.id, DISCOVERY_UNREACHABLE_MESSAGE);
    return { error: "Could not reach the discovery service. Please try again, or contact your administrator if it persists." };
  }

  revalidatePath(`/engagements/${engagementId}`);
  return { jobId: job.id };
}

/** Result of cancelDiscovery. `cancelRequested` means a RUNNING job will stop at its next checkpoint. */
export interface CancelDiscoveryResult {
  error?: string;
  status?: "CANCELLED" | "CANCEL_REQUESTED";
}

const CANCEL_UNREACHABLE_MESSAGE =
  "Could not reach the discovery service to cancel this job. Try again, or contact your administrator if it persists.";

export async function cancelDiscovery(jobId: string): Promise<CancelDiscoveryResult> {
  if (!jobId) return { error: "Missing parameters." };
  // The job's engagement is what the caller must be authorized on.
  const leaseSelect = {
    engagementId: true, status: true, heartbeatAt: true, updatedAt: true, createdAt: true, cancelRequestedAt: true,
  } as const;
  let found = await prisma.discoveryJob.findUnique({ where: { id: jobId }, select: leaseSelect });
  if (!found) return { error: "Discovery job not found." };
  const { engagementId } = found;

  const gate = await authorizeEngagement(engagementId, "discovery:run");
  if (!gate.ok) return { error: denialMessage(gate) };

  // A dead job (runner gone) is expired here, so a retried cancel resolves it
  // instead of waiting on a runner that will never honour the request.
  if (discoveryReapOutcome(found) && (await reapStaleDiscoveryJobs({ id: jobId }).catch(() => 0)) > 0) {
    found = await prisma.discoveryJob.findUnique({ where: { id: jobId }, select: leaseSelect });
    revalidatePath(`/engagements/${engagementId}`);
    if (found?.status === "CANCELLED") return { status: "CANCELLED" };
    return { error: "This discovery job had stopped responding and was marked failed — start it again." };
  }

  if (!ACTIVE_DISCOVERY_STATUSES.includes(found.status)) {
    return { error: "This discovery job has already finished." };
  }

  const apiUrl = process.env.CNA_API_INTERNAL_URL;
  let res: Response | null = null;
  if (apiUrl) {
    try {
      res = await fetch(`${apiUrl}/discovery/jobs/${encodeURIComponent(jobId)}/cancel`, {
        method: "POST",
        headers: apiHeaders(),
      });
    } catch (err: unknown) {
      console.error(`[cancelDiscovery] job ${jobId}: API unreachable:`, err instanceof Error ? err.message : String(err));
      res = null;
    }
  }

  let result: CancelDiscoveryResult;
  if (!res) {
    // API unreachable (or not configured): a QUEUED job never reached a runner,
    // so it is safe to cancel it here. A RUNNING job needs the API.
    const cancelled = await cancelQueuedJobLocally(jobId);
    result = cancelled ? { status: "CANCELLED" } : { error: CANCEL_UNREACHABLE_MESSAGE };
  } else if (res.status === DISCOVERY_CANCEL_CONFLICT_STATUS) {
    const body = (await res.json().catch(() => ({}))) as { detail?: unknown };
    const legacy = typeof body.detail === "string" && body.detail.includes(DISCOVERY_CANCEL_LEGACY_MARKER);
    result = { error: legacy ? CANCEL_LEGACY_JOB_MESSAGE : "This discovery job has already finished." };
  } else if (res.status === DISCOVERY_CANCEL_NOT_FOUND_STATUS) {
    result = { error: "Discovery job not found." };
  } else if (!res.ok) {
    console.error(`[cancelDiscovery] job ${jobId}: API ${res.status}`);
    result = { error: "Failed to cancel discovery. Check API logs." };
  } else {
    const body = (await res.json().catch(() => ({}))) as { status?: string; cancel_requested?: boolean };
    result = body.cancel_requested ? { status: "CANCEL_REQUESTED" } : { status: "CANCELLED" };
  }

  revalidatePath(`/engagements/${engagementId}`);
  return result;
}
