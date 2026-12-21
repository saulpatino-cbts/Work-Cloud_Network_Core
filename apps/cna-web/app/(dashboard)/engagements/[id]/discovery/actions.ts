"use server";

import { authorizeEngagement, denialMessage } from "@/lib/engagement-authz";
import { prisma } from "@/lib/prisma";
import { decrypt } from "@/lib/crypto";
import { revalidatePath } from "next/cache";
import { checkRateLimit } from "@/lib/rate-limit";
import { dedupeDiscoveryFindings } from "@/lib/dedupe-findings";
import { apiHeaders } from "@/lib/api-client";
import { sanitizeBackendDetail } from "@/lib/summarize-error";
import type { CloudCredential } from "@prisma/client";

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

function applianceCloudFor(cred: CloudCredential): "aws" | "azure" {
  return cred.platform === "AWS" ? "aws" : "azure";
}

function isRunnableCredential(cred: CloudCredential): boolean {
  if (cred.platform !== "AWS" || cred.awsAuthMode !== "APPLIANCE_IDENTITY") return true;
  return Boolean(cred.awsVerifiedAt && cred.awsRoleArn && cred.awsApplianceExternalId);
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

export type StartAllDiscoveryResult = {
  error?: string;
  started?: number;
  /** Review R4: labels of appliance-identity credentials not yet verified. */
  skippedUnverified?: string[];
};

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

  // Create all job records first in a single transaction so the UI
  // can display them immediately before any network I/O starts.
  const jobs = await prisma.$transaction(
    credentials.map((cred) =>
      prisma.discoveryJob.create({
        data: { engagementId, credentialId: cred.id, status: "QUEUED" },
      }),
    ),
  );

  // Fan out all API calls concurrently — previously sequential (for…of await)
  // which meant N credentials = N * round-trip latency before the action returned.
  const results = await Promise.allSettled(
    credentials.map(async (cred, i) => {
      const job = jobs[i];
      const res = await fetch(`${apiUrl}/discovery/start`, {
        method: "POST",
        headers: apiHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify(buildStartPayload(cred, job.id, engagementId)),
      });
      if (!res.ok) {
        // Same rule as startDiscovery: the raw body stays in the server log;
        // the job row gets the sanitised detail, which names the fix on a 422.
        const body = await res.text();
        console.error(`[startAllDiscovery] job ${job.id} API ${res.status}:`, body.slice(0, 500));
        const message = sanitizeBackendDetail(
          body,
          `Discovery failed to start (API error ${res.status}).`,
          applianceCloudFor(cred),
        );
        await prisma.discoveryJob.update({
          where: { id: job.id },
          data: { status: "FAILED", errorMessage: message },
        });
        throw new Error(message);
      }
    }),
  );

  const started = results.filter((r) => r.status === "fulfilled").length;
  const failed = results.filter((r) => r.status === "rejected").length;
  if (failed > 0) {
    console.error(
      `startAllDiscovery: ${failed} job(s) failed for engagement ${engagementId}:`,
      results.filter((r) => r.status === "rejected").map((r) => (r as PromiseRejectedResult).reason),
    );
    await Promise.allSettled(
      results.map((r, i) => {
        if (r.status === "rejected") {
          return prisma.discoveryJob.update({
            where: { id: jobs[i].id },
            data: { status: "FAILED", errorMessage: String((r as PromiseRejectedResult).reason) },
          });
        }
      }),
    );
    if (started === 0)
      return {
        error: `All ${failed} discovery job(s) failed to start. Check the credential configuration and try again — details are in the job list below.`,
        skippedUnverified,
      };
  }

  revalidatePath(`/engagements/${engagementId}`);
  return { started, skippedUnverified };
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

  const job = await prisma.discoveryJob.create({
    data: { engagementId, credentialId, status: "QUEUED" },
  });

  const apiUrl = process.env.CNA_API_INTERNAL_URL;
  if (!apiUrl) {
    await prisma.discoveryJob.update({
      where: { id: job.id },
      data: { status: "FAILED", errorMessage: "CNA_API_INTERNAL_URL is not configured." },
    });
    return { error: "Discovery API is not configured." };
  }

  try {
    const res = await fetch(`${apiUrl}/discovery/start`, {
      method: "POST",
      headers: apiHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify(buildStartPayload(cred, job.id, engagementId)),
    });

    if (!res.ok) {
      // PY-011 / C4: the raw API response body may echo request input (including
      // secrets) — keep it in the server log only and persist a bounded, sanitised
      // summary to the job row that the UI renders.
      const body = await res.text();
      console.error(`[startDiscovery] job ${job.id} API ${res.status}:`, body.slice(0, 500));
      const message = sanitizeBackendDetail(
        body,
        `Discovery failed to start (API error ${res.status}).`,
        applianceCloudFor(cred),
      );
      await prisma.discoveryJob.update({
        where: { id: job.id },
        data: { status: "FAILED", errorMessage: message },
      });
      if (res.status === HTTP_UNPROCESSABLE_ENTITY) {
        return { error: message || START_REFUSED_FALLBACK };
      }
      return { error: "Failed to start discovery. Check API logs." };
    }
  } catch (err: unknown) {
    const message = err instanceof Error ? err.message : String(err);
    console.error(`Discovery start failed for job ${job.id}:`, err);
    await prisma.discoveryJob.update({
      where: { id: job.id },
      data: { status: "FAILED", errorMessage: message },
    });
    return { error: "Could not reach the discovery service. Please try again, or contact your administrator if it persists." };
  }

  revalidatePath(`/engagements/${engagementId}`);
  return { jobId: job.id };
}
