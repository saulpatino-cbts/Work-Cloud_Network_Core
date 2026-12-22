"use server";

import type { Prisma } from "@prisma/client";
import { recordAuditEvent } from "@/lib/audit";
import {
  authorizeAnyEngagement,
  authorizeEngagement,
  denialMessage,
  recordRefusedGate,
} from "@/lib/engagement-authz";
import { checkRateLimit } from "@/lib/rate-limit";
import { prisma } from "@/lib/prisma";
import { encrypt } from "@/lib/crypto";
import { sanitizeBackendDetail } from "@/lib/summarize-error";
import { apiHeaders } from "@/lib/api-client";
import {
  AWS_EXTERNAL_ID_FORMAT_ERROR,
  AWS_ROLE_ARN_FORMAT_ERROR,
  generateApplianceExternalId,
  isApplianceExternalId,
  isValidExternalId,
  parseAwsRoleArn,
  resolveAwsAuthMode,
  serverApplianceCloud,
  APPLIANCE_IDENTITY_CLOUD,
  type AwsAuthModeValue,
} from "@/lib/aws-auth-mode";
import { revalidatePath } from "next/cache";

type AzureCredentialFields = {
  tenantId: string;
  subscriptionIds: string[];
  spClientId: string;
  spSecretEnc: string;
};

async function saveAzureCredential(
  db: Pick<Prisma.TransactionClient, "cloudCredential">,
  engagementId: string,
  label: string,
  fields: AzureCredentialFields,
): Promise<void> {
  // Enforce the platform in the write. If no Azure row matches, the unique
  // engagement/label index makes a conflicting insert fail, not overwrite.
  const { count } = await db.cloudCredential.updateMany({
    where: { engagementId, label, platform: "AZURE" },
    data: fields,
  });
  if (count === 0) {
    await db.cloudCredential.create({
      data: { engagementId, label, platform: "AZURE", ...fields },
    });
  }
}

// ─── Add credential ───────────────────────────────────────────────────────────

export async function addCloudCredential(
  _prev: { error?: string; success?: boolean } | null,
  formData: FormData,
): Promise<{ error?: string; success?: boolean }> {
  const engagementId = formData.get("engagementId") as string | null;
  const label = (formData.get("label") as string | null)?.trim() ?? "";
  const tenantId = (formData.get("tenantId") as string | null)?.trim() ?? "";
  const subscriptionIdsRaw = (formData.get("subscriptionIds") as string | null)?.trim() ?? "";
  const spClientId = (formData.get("spClientId") as string | null)?.trim() ?? "";
  const spClientSecret = (formData.get("spClientSecret") as string | null)?.trim() ?? "";

  if (!engagementId || !label || !tenantId) {
    return { error: "Label and Tenant ID are required." };
  }
  if (!spClientId || !spClientSecret) {
    return { error: "Service Principal Client ID and Secret are required." };
  }

  const gate = await authorizeEngagement(engagementId, "credential:manage");
  if (!gate.ok) {
    // Board CORE #261: the refusal is recorded before the action gives up.
    // `label` is NOT passed — it is submitted free text from a caller who just
    // failed the check — and neither is any part of the service-principal
    // secret the same form carried.
    await recordRefusedGate(gate, {
      action: "credential.save",
      engagementId,
      targetType: "CloudCredential",
    });
    return { error: denialMessage(gate) };
  }

  const subscriptionIds = subscriptionIdsRaw
    ? subscriptionIdsRaw.split(",").map((s) => s.trim()).filter(Boolean)
    : [];

  const spSecretEnc = encrypt(spClientSecret);

  try {
    await saveAzureCredential(prisma, engagementId, label, {
      tenantId,
      subscriptionIds,
      spClientId,
      spSecretEnc,
    });
  } catch (err: unknown) {
    if (!isUniqueViolation(err)) throw err;
    return { error: CREDENTIAL_LABEL_CONFLICT_ERROR };
  }

  // DATA-009: that the credential changed, and which one. Never the secret,
  // and never the encrypted secret either.
  await recordAuditEvent({
    action: "credential.save",
    actorId: gate.userId,
    actorEmail: gate.email,
    actorRole: gate.role,
    engagementId,
    targetType: "CloudCredential",
    targetLabel: label,
    metadata: { platform: "AZURE", tenantId, subscriptionCount: subscriptionIds.length },
  });

  revalidatePath(`/engagements/${engagementId}`);
  return { success: true };
}

// ─── Bulk-add credentials (one per subscription) ─────────────────────────────

const AZURE_BULK_SAVE_TIMEOUT_MS = 30_000;
const AZURE_BULK_SAVE_TRANSACTION_ERROR =
  "The bulk save could not finish. Try again with fewer subscriptions.";

export async function addBulkCredentials(params: {
  engagementId: string;
  tenantId: string;
  spClientId: string;
  spClientSecret: string;
  subscriptions: { name: string; subscriptionId: string; tenantId?: string }[];
}): Promise<{ error?: string; success?: boolean; count?: number }> {
  const { engagementId, tenantId, spClientId, spClientSecret, subscriptions } = params;

  if (!engagementId || !tenantId || !spClientId || !spClientSecret) {
    return { error: "Tenant ID, Client ID, and Client Secret are all required." };
  }
  if (!subscriptions.length) {
    return { error: "Add at least one subscription." };
  }

  const gate = await authorizeEngagement(engagementId, "credential:manage");
  if (!gate.ok) {
    await recordRefusedGate(gate, {
      action: "credential.save",
      engagementId,
      targetType: "CloudCredential",
    });
    return { error: denialMessage(gate) };
  }

  const spSecretEnc = encrypt(spClientSecret);

  // Deduplicate by label before saving (last row with same name wins).
  const byLabel = new Map<string, (typeof subscriptions)[0]>();
  for (const sub of subscriptions) byLabel.set(sub.name, sub);
  const unique = Array.from(byLabel.values());

  try {
    await prisma.$transaction(async (tx) => {
      for (const sub of unique) {
        const effectiveTenantId = (sub.tenantId?.trim() || tenantId).trim();
        await saveAzureCredential(tx, engagementId, sub.name, {
          tenantId: effectiveTenantId,
          subscriptionIds: [sub.subscriptionId],
          spClientId,
          spSecretEnc,
        });
      }
    }, { timeout: AZURE_BULK_SAVE_TIMEOUT_MS });
  } catch (err: unknown) {
    // Translate known errors only after the enclosing transaction has failed.
    if (isUniqueViolation(err)) return { error: CREDENTIAL_LABEL_CONFLICT_ERROR };
    if (isPrismaErrorCode(err, "P2028")) return { error: AZURE_BULK_SAVE_TRANSACTION_ERROR };
    throw err;
  }

  await recordAuditEvent({
    action: "credential.save",
    actorId: gate.userId,
    actorEmail: gate.email,
    actorRole: gate.role,
    engagementId,
    targetType: "CloudCredential",
    metadata: { platform: "AZURE", tenantId, bulk: true, credentialCount: unique.length },
  });

  revalidatePath(`/engagements/${engagementId}`);
  return { success: true, count: unique.length };
}

// ─── Delete credential ────────────────────────────────────────────────────────

export async function deleteCloudCredential(
  _prev: { error?: string; deleted?: boolean } | null,
  formData: FormData,
): Promise<{ error?: string; deleted?: boolean }> {
  try {
    const credentialId = formData.get("credentialId") as string | null;
    const engagementId = formData.get("engagementId") as string | null;
    if (!credentialId || !engagementId) return { error: "Missing parameters." };

    const gate = await authorizeEngagement(engagementId, "credential:manage");
    if (!gate.ok) {
      // Inside this action's try/catch, which returns a generic failure on any
      // throw. `recordRefusedGate` cannot reject, so the caller still gets the
      // authorization message rather than "Failed to delete credential".
      await recordRefusedGate(gate, {
        action: "credential.delete",
        engagementId,
        targetType: "CloudCredential",
        // `credentialId` is submitted and unverified at this point: the row it
        // names may belong to another engagement, or to nothing. It is an id
        // column, bounded and control-stripped, and it is the only thing that
        // says WHICH credential was reached for.
        targetId: credentialId,
      });
      return { error: denialMessage(gate) };
    }

    // SEC-002 / C5: authorise on the *target row's* engagement, not the
    // caller-supplied engagementId alone. Confirm the credential actually
    // belongs to the engagement the caller is a member of before mutating it,
    // and scope every downstream delete/update by that engagementId too.
    // DATA-009 widens this select: the label and platform are read before the
    // row goes away so the audit entry can name what was removed.
    const cred = await prisma.cloudCredential.findFirst({
      where: { id: credentialId, engagementId },
      select: { id: true, label: true, platform: true },
    });
    if (!cred) return { error: "Credential not found." };

    // Delete all discovery findings tied to this subscription before removing the credential
    await prisma.finding.deleteMany({ where: { credentialId, engagementId, aiGenerated: false } });

    // Null out credentialId on any discovery jobs referencing this credential
    // before deleting to satisfy the FK constraint on older DB migrations.
    await prisma.discoveryJob.updateMany({
      where: { credentialId, engagementId },
      data: { credentialId: null },
    });
    await prisma.cloudCredential.deleteMany({ where: { id: credentialId, engagementId } });

    await recordAuditEvent({
      action: "credential.delete",
      actorId: gate.userId,
      actorEmail: gate.email,
      actorRole: gate.role,
      engagementId,
      targetType: "CloudCredential",
      targetId: credentialId,
      targetLabel: cred.label,
      metadata: { platform: cred.platform },
    });

    return { deleted: true };
  } catch {
    return { error: "Failed to delete credential. Please try again." };
  }
}

// ─── Test Azure connection ────────────────────────────────────────────────────
// Called directly from a client component (not via form submission).

export async function testAzureConnection(params: {
  tenantId: string;
  spClientId: string;
  spClientSecret: string;
}): Promise<{ ok: boolean; subscriptions?: string[]; error?: string }> {
  // No engagement id reaches this action, so authorize on the capability itself:
  // only someone who manages credentials somewhere may use the probe, and only
  // at a bounded rate (it reaches Azure under the appliance's identity).
  const gate = await authorizeAnyEngagement("credential:manage");
  if (!gate.ok) return { ok: false, error: denialMessage(gate) };
  if (!(await checkRateLimit(gate.userId, "testConnection"))) {
    return { ok: false, error: "Too many requests. Please wait before testing another connection." };
  }

  const { tenantId, spClientId, spClientSecret } = params;
  if (!tenantId || !spClientId || !spClientSecret) {
    return { ok: false, error: "Tenant ID, Client ID, and Client Secret are all required." };
  }

  try {
    const { ClientSecretCredential } = await import("@azure/identity");
    const credential = new ClientSecretCredential(tenantId, spClientId, spClientSecret);
    const tokenResponse = await credential.getToken(
      "https://management.azure.com/.default",
    );

    const res = await fetch(
      "https://management.azure.com/subscriptions?api-version=2022-12-01",
      { headers: { Authorization: `Bearer ${tokenResponse.token}` } },
    );

    if (!res.ok) {
      const body = await res.text();
      console.error(`[testConnection] ARM API ${res.status}:`, body.slice(0, 500));
      return {
        ok: false,
        error:
          res.status === 401 || res.status === 403
            ? "Azure rejected the credentials. Verify the Tenant ID, SP Client ID, and SP Client Secret, and that the service principal has been granted access."
            : `Azure did not accept the request (HTTP ${res.status}). Please try again, or contact your administrator if it persists.`,
      };
    }

    const data = (await res.json()) as {
      value?: { subscriptionId: string; displayName: string }[];
    };
    const subscriptions = (data.value ?? []).map(
      (s) => `${s.displayName} (${s.subscriptionId})`,
    );

    return { ok: true, subscriptions };
  } catch (err: unknown) {
    console.error("[testConnection] error:", err);
    return {
      ok: false,
      error:
        "Could not validate the credentials against Azure. Verify the Tenant ID, SP Client ID, and SP Client Secret, then try again.",
    };
  }
}

// ─── AWS: shared helpers ─────────────────────────────────────────────────────

// Same rate-limit bucket as every other connection probe.
const TEST_CONNECTION_RATE_LIMIT_KEY = "testConnection";
const RATE_LIMITED_ERROR = "Too many requests. Please wait before testing another connection.";
// An AWS region code (e.g. us-east-1, us-gov-west-1). Bounded and ASCII only.
const AWS_REGION_RE = /^[a-z]{2}(-[a-z]+)+-[0-9]{1,2}$/;
const APPLIANCE_IDENTITY_ONLY_ON_AWS_ERROR =
  "Appliance identity is only available on an AWS-hosted appliance. Use an access key instead.";

/**
 * Why an AWS connection test failed, as a fixed category. Stored in the audit
 * trail instead of AWS's or the API's own text, which can carry account ids,
 * ARNs or request details (security review F8).
 */
export type AwsTestErrorCategory =
  | "invalid_request"
  | "trust_refused"
  | "refused"
  | "aws_or_api_error"
  | "unreachable"
  | "not_configured";

function categoryForStatus(status: number): AwsTestErrorCategory {
  if (status === 422) return "invalid_request";
  if (status === 409) return "trust_refused";
  if (status >= 400 && status < 500) return "refused";
  return "aws_or_api_error";
}

function parseRegions(raw: string[]): { ok: true; regions: string[] } | { ok: false; error: string } {
  const regions = raw.map((r) => r.trim()).filter(Boolean);
  if (regions.some((r) => !AWS_REGION_RE.test(r))) {
    return { ok: false, error: "Regions must be AWS region codes such as us-east-1, separated by commas." };
  }
  return { ok: true, regions };
}

type AwsProbeResult =
  | { ok: true; callerAccount?: string; assumedRoleArn?: string }
  | { ok: false; error: string; category: AwsTestErrorCategory };

// One call to the API's test endpoint. The external ID and any key travel to
// the internal API only; nothing here logs or returns them.
async function probeAwsRole(body: {
  roleArn: string;
  externalId: string | null;
  mode: AwsAuthModeValue;
  accessKeyId: string | null;
  secretAccessKey: string | null;
}): Promise<AwsProbeResult> {
  const apiUrl = process.env.CNA_API_INTERNAL_URL;
  if (!apiUrl) return { ok: false, error: "Discovery API is not configured.", category: "not_configured" };
  const usesKey = body.mode === "ACCESS_KEY";
  try {
    const res = await fetch(`${apiUrl}/discovery/test-connection-aws`, {
      method: "POST",
      headers: apiHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({
        role_arn: body.roleArn,
        external_id: body.externalId,
        auth_mode: body.mode,
        access_key_id: usesKey ? body.accessKeyId : null,
        secret_access_key: usesKey ? body.secretAccessKey : null,
      }),
    });
    if (!res.ok) {
      const detail = (await res.json().catch(() => null)) as { detail?: string } | null;
      return {
        ok: false,
        category: categoryForStatus(res.status),
        error: sanitizeBackendDetail(
          detail?.detail,
          usesKey
            ? "AWS rejected the credentials. Verify the access key, secret, role ARN, and external ID."
            : "AWS refused the appliance identity. Verify the role ARN, and that the role's trust policy names this appliance's task role and requires the generated external ID.",
          "aws",
        ),
      };
    }
    const data = (await res.json()) as { caller_account?: string; assumed_role_arn?: string };
    return { ok: true, callerAccount: data.caller_account, assumedRoleArn: data.assumed_role_arn };
  } catch (err: unknown) {
    // The error object, not the request: the request carries the secret.
    console.error("[testAwsConnection] discovery API unreachable:", err instanceof Error ? err.name : "error");
    return {
      ok: false,
      category: "unreachable",
      error: "Could not reach the discovery service to validate the AWS credentials. Please try again.",
    };
  }
}

// The appliance-identity row for a label, or null. Scoped by engagement.
async function findApplianceCredential(engagementId: string, label: string) {
  return prisma.cloudCredential.findFirst({
    where: { engagementId, label, platform: "AWS", awsAuthMode: "APPLIANCE_IDENTITY" },
    select: { id: true, awsApplianceExternalId: true },
  });
}

// PR #307 review: shown when a conditional write finds the label taken by
// another mode or platform, or changed by a concurrent request. Names no
// stored value.
const CREDENTIAL_LABEL_CONFLICT_ERROR =
  "A credential with this label already exists in another mode, or was changed while saving. Reload the page, then delete it or choose another label.";

// Match Prisma errors by code so the check does
// not depend on the client's runtime error classes.
function isPrismaErrorCode(err: unknown, code: string): boolean {
  return typeof err === "object" && err !== null && "code" in err && err.code === code;
}

function isUniqueViolation(err: unknown): boolean {
  return isPrismaErrorCode(err, "P2002");
}

// ─── Add AWS credential (access key) ─────────────────────────────────────────
// Board CORE #193: this action saves ACCESS_KEY credentials only. An
// appliance-identity credential is created by prepareAwsApplianceCredential
// (which generates its external ID) and saved by verifyAwsApplianceCredential
// (which saves only after a successful test).

export async function addAwsCredential(
  _prev: { error?: string; success?: boolean } | null,
  formData: FormData,
): Promise<{ error?: string; success?: boolean }> {
  const engagementId = formData.get("engagementId") as string | null;
  const label = (formData.get("label") as string | null)?.trim() ?? "";
  const awsRoleArn = (formData.get("awsRoleArn") as string | null)?.trim() ?? "";
  const awsExternalId = (formData.get("awsExternalId") as string | null)?.trim() ?? "";
  const awsRegionsRaw = (formData.get("awsRegions") as string | null)?.trim() ?? "";
  const awsAccessKeyId = (formData.get("awsAccessKeyId") as string | null)?.trim() ?? "";
  const awsSecretAccessKey = (formData.get("awsSecretAccessKey") as string | null)?.trim() ?? "";
  const awsAuthModeRaw = (formData.get("awsAuthMode") as string | null)?.trim() ?? "";

  if (!engagementId) return { error: "Label and read-only Role ARN are required." };

  const gate = await authorizeEngagement(engagementId, "credential:manage");
  if (!gate.ok) {
    await recordRefusedGate(gate, {
      action: "credential.save",
      engagementId,
      targetType: "CloudCredential",
    });
    return { error: denialMessage(gate) };
  }

  if (!label || !awsRoleArn) {
    return { error: "Label and read-only Role ARN are required." };
  }
  if (!parseAwsRoleArn(awsRoleArn)) return { error: AWS_ROLE_ARN_FORMAT_ERROR };
  // Board CORE #193: the server decides the mode from this appliance's cloud;
  // a key sent with the keyless mode is refused, never silently dropped.
  const decision = resolveAwsAuthMode({
    requested: awsAuthModeRaw,
    applianceCloud: serverApplianceCloud(),
    accessKeyId: awsAccessKeyId,
    secretAccessKey: awsSecretAccessKey,
    externalId: awsExternalId,
  });
  if (!decision.ok) return { error: decision.error };
  if (decision.mode !== "ACCESS_KEY") {
    return {
      error:
        "Appliance identity is saved with Generate external ID, then Test and save — never directly.",
    };
  }
  if (awsExternalId && !isValidExternalId(awsExternalId)) return { error: AWS_EXTERNAL_ID_FORMAT_ERROR };

  const parsedRegions = parseRegions(awsRegionsRaw ? awsRegionsRaw.split(",") : []);
  if (!parsedRegions.ok) return { error: parsedRegions.error };
  const awsRegions = parsedRegions.regions;

  // An appliance-identity row is never turned into a key row in place: its
  // generated external ID is bound to it for life. This early check only gives
  // the clear message; the conditional write below is what enforces it.
  if (await findApplianceCredential(engagementId, label)) {
    return {
      error:
        "A credential with this label uses appliance identity. Delete it first, or choose another label.",
    };
  }

  const awsSecretEnc = encrypt(awsSecretAccessKey);
  const keyFields = {
    awsRoleArn,
    awsExternalId: awsExternalId || null,
    awsRegions,
    awsAccessKeyId,
    awsSecretEnc,
  };

  // PR #307 review: no check-then-upsert. The update matches only an AWS
  // access-key row, in one statement, so a row that a concurrent request made
  // appliance identity (or any other platform's row) is never rewritten with
  // a key. With no such row, the insert relies on the (engagementId, label)
  // unique index: losing that race is a conflict, never an overwrite.
  const { count } = await prisma.cloudCredential.updateMany({
    where: { engagementId, label, platform: "AWS", awsAuthMode: "ACCESS_KEY" },
    data: keyFields,
  });
  if (count === 0) {
    try {
      await prisma.cloudCredential.create({
        data: { engagementId, platform: "AWS", label, awsAuthMode: "ACCESS_KEY", ...keyFields },
      });
    } catch (err: unknown) {
      if (!isUniqueViolation(err)) throw err;
      return { error: CREDENTIAL_LABEL_CONFLICT_ERROR };
    }
  }

  await recordAuditEvent({
    action: "credential.save",
    actorId: gate.userId,
    actorEmail: gate.email,
    actorRole: gate.role,
    engagementId,
    targetType: "CloudCredential",
    targetLabel: label,
    metadata: { platform: "AWS", awsRoleArn, awsAuthMode: "ACCESS_KEY", regionCount: awsRegions.length },
  });

  revalidatePath(`/engagements/${engagementId}`);
  return { success: true };
}

// ─── Appliance identity: generate the external ID ────────────────────────────
// Security review F1: in this mode the external ID is generated here, once,
// and never typed or edited by a user. Calling again for the same label
// returns the same value, so the client's trust policy stays valid.

export async function prepareAwsApplianceCredential(params: {
  engagementId: string;
  label: string;
}): Promise<{ ok: boolean; externalId?: string; error?: string }> {
  const engagementId = params.engagementId;
  const label = params.label?.trim() ?? "";
  if (!engagementId) return { ok: false, error: "Missing parameters." };

  const gate = await authorizeEngagement(engagementId, "credential:manage");
  if (!gate.ok) {
    await recordRefusedGate(gate, {
      action: "credential.save",
      engagementId,
      targetType: "CloudCredential",
    });
    return { ok: false, error: denialMessage(gate) };
  }
  if (serverApplianceCloud() !== APPLIANCE_IDENTITY_CLOUD) {
    return { ok: false, error: APPLIANCE_IDENTITY_ONLY_ON_AWS_ERROR };
  }
  if (!label) return { ok: false, error: "Label is required." };

  const existing = await prisma.cloudCredential.findFirst({
    where: { engagementId, label },
    select: { id: true, platform: true, awsAuthMode: true, awsApplianceExternalId: true },
  });
  if (existing) {
    if (
      existing.platform === "AWS" &&
      existing.awsAuthMode === "APPLIANCE_IDENTITY" &&
      existing.awsApplianceExternalId
    ) {
      return { ok: true, externalId: existing.awsApplianceExternalId };
    }
    return {
      ok: false,
      error: "A credential with this label already exists in another mode. Delete it first, or choose another label.",
    };
  }

  const externalId = generateApplianceExternalId(engagementId);
  try {
    await prisma.cloudCredential.create({
      data: {
        engagementId,
        platform: "AWS",
        label,
        awsAuthMode: "APPLIANCE_IDENTITY",
        awsApplianceExternalId: externalId,
        awsRegions: [],
      },
    });
  } catch (err: unknown) {
    // A concurrent create of the same label, or (vanishingly unlikely) the
    // same random value: the unique indexes refused it. Nothing was saved, and
    // create never converts an existing row, so a key row saved meanwhile
    // stays a key row. Re-read to answer for what won the race.
    if (!isUniqueViolation(err)) {
      return { ok: false, error: "Could not generate the external ID. Please try again." };
    }
    const winner = await prisma.cloudCredential.findFirst({
      where: { engagementId, label },
      select: { platform: true, awsAuthMode: true, awsApplianceExternalId: true },
    });
    if (
      winner?.platform === "AWS" &&
      winner.awsAuthMode === "APPLIANCE_IDENTITY" &&
      winner.awsApplianceExternalId
    ) {
      // A concurrent generation for the same label: same answer as a repeat.
      return { ok: true, externalId: winner.awsApplianceExternalId };
    }
    if (winner) return { ok: false, error: CREDENTIAL_LABEL_CONFLICT_ERROR };
    return { ok: false, error: "Could not generate the external ID. Please try again." };
  }

  await recordAuditEvent({
    action: "credential.save",
    actorId: gate.userId,
    actorEmail: gate.email,
    actorRole: gate.role,
    engagementId,
    targetType: "CloudCredential",
    targetLabel: label,
    // Never the external ID itself.
    metadata: { platform: "AWS", awsAuthMode: "APPLIANCE_IDENTITY", stage: "external-id-generated" },
  });

  revalidatePath(`/engagements/${engagementId}`);
  return { ok: true, externalId };
}

// ─── Appliance identity: test, then save ─────────────────────────────────────
// Security review F2: the role is saved only after the API has confirmed it
// can be assumed WITH the generated external ID, refuses WITHOUT it, and is
// not in the appliance's own account. A failed test changes nothing.

export async function verifyAwsApplianceCredential(params: {
  engagementId: string;
  label: string;
  roleArn: string;
  regions: string[];
}): Promise<{ ok: boolean; callerAccount?: string; error?: string }> {
  const engagementId = params.engagementId;
  const label = params.label?.trim() ?? "";
  const roleArn = params.roleArn?.trim() ?? "";
  if (!engagementId) return { ok: false, error: "Missing parameters." };

  const gate = await authorizeEngagement(engagementId, "credential:manage");
  if (!gate.ok) {
    await recordRefusedGate(gate, {
      action: "credential.save",
      engagementId,
      targetType: "CloudCredential",
    });
    return { ok: false, error: denialMessage(gate) };
  }
  if (!(await checkRateLimit(gate.userId, TEST_CONNECTION_RATE_LIMIT_KEY))) {
    return { ok: false, error: RATE_LIMITED_ERROR };
  }
  if (serverApplianceCloud() !== APPLIANCE_IDENTITY_CLOUD) {
    return { ok: false, error: APPLIANCE_IDENTITY_ONLY_ON_AWS_ERROR };
  }
  if (!label) return { ok: false, error: "Label is required." };
  if (!parseAwsRoleArn(roleArn)) return { ok: false, error: AWS_ROLE_ARN_FORMAT_ERROR };
  const parsedRegions = parseRegions(params.regions ?? []);
  if (!parsedRegions.ok) return { ok: false, error: parsedRegions.error };

  const cred = await findApplianceCredential(engagementId, label);
  if (!cred?.awsApplianceExternalId || !isApplianceExternalId(cred.awsApplianceExternalId)) {
    return { ok: false, error: "Generate the external ID for this label first." };
  }

  const result = await probeAwsRole({
    roleArn,
    externalId: cred.awsApplianceExternalId,
    mode: "APPLIANCE_IDENTITY",
    accessKeyId: null,
    secretAccessKey: null,
  });

  await recordAuditEvent({
    action: "credential.test",
    actorId: gate.userId,
    actorEmail: gate.email,
    actorRole: gate.role,
    engagementId,
    targetType: "CloudCredential",
    targetId: cred.id,
    targetLabel: label,
    outcome: result.ok ? "success" : "failure",
    metadata: {
      platform: "AWS",
      awsAuthMode: "APPLIANCE_IDENTITY",
      awsRoleArn: roleArn,
      errorCategory: result.ok ? null : result.category,
    },
  });
  if (!result.ok) return { ok: false, error: result.error };

  // Save only onto the row that was tested: still appliance identity, with the
  // same external ID. If it was deleted or replaced during the probe, the
  // result belongs to nothing and is not saved.
  const saved = await prisma.cloudCredential.updateMany({
    where: {
      id: cred.id,
      platform: "AWS",
      awsAuthMode: "APPLIANCE_IDENTITY",
      awsApplianceExternalId: cred.awsApplianceExternalId,
    },
    data: { awsRoleArn: roleArn, awsRegions: parsedRegions.regions, awsVerifiedAt: new Date() },
  });
  if (saved.count === 0) return { ok: false, error: CREDENTIAL_LABEL_CONFLICT_ERROR };
  await recordAuditEvent({
    action: "credential.save",
    actorId: gate.userId,
    actorEmail: gate.email,
    actorRole: gate.role,
    engagementId,
    targetType: "CloudCredential",
    targetId: cred.id,
    targetLabel: label,
    metadata: {
      platform: "AWS",
      awsRoleArn: roleArn,
      awsAuthMode: "APPLIANCE_IDENTITY",
      regionCount: parsedRegions.regions.length,
    },
  });

  revalidatePath(`/engagements/${engagementId}`);
  // Security review F3: the appliance's own account is shown to admins only.
  return { ok: true, callerAccount: gate.role === "ADMIN" ? result.callerAccount : undefined };
}

// ─── Test AWS connection ─────────────────────────────────────────────────────
// Validated by the CNA API (which has boto3) rather than in the web layer.
// Security review F3: engagement-scoped and audited. In appliance mode the
// external ID is never taken from the caller; it is the one stored for the
// label in this engagement.

export async function testAwsConnection(params: {
  engagementId: string;
  roleArn: string;
  // ACCESS_KEY only: the user-chosen external ID, if any.
  externalId?: string;
  // APPLIANCE_IDENTITY only: whose generated external ID to use.
  label?: string;
  // Absent means ACCESS_KEY (a caller that predates CORE #193).
  authMode?: string;
  accessKeyId?: string;
  secretAccessKey?: string;
}): Promise<{ ok: boolean; callerAccount?: string; assumedRoleArn?: string; error?: string }> {
  const engagementId = params.engagementId;
  if (!engagementId) return { ok: false, error: "Missing parameters." };
  const gate = await authorizeEngagement(engagementId, "credential:manage");
  if (!gate.ok) {
    await recordRefusedGate(gate, {
      action: "credential.test",
      engagementId,
      targetType: "CloudCredential",
    });
    return { ok: false, error: denialMessage(gate) };
  }
  if (!(await checkRateLimit(gate.userId, TEST_CONNECTION_RATE_LIMIT_KEY))) {
    return { ok: false, error: RATE_LIMITED_ERROR };
  }

  const roleArn = params.roleArn?.trim() ?? "";
  const externalIdInput = params.externalId?.trim() ?? "";
  const accessKeyId = params.accessKeyId ?? "";
  const secretAccessKey = params.secretAccessKey ?? "";
  if (!roleArn) return { ok: false, error: "Role ARN is required." };
  if (!parseAwsRoleArn(roleArn)) return { ok: false, error: AWS_ROLE_ARN_FORMAT_ERROR };
  const decision = resolveAwsAuthMode({
    requested: params.authMode,
    applianceCloud: serverApplianceCloud(),
    accessKeyId,
    secretAccessKey,
    externalId: externalIdInput,
  });
  if (!decision.ok) return { ok: false, error: decision.error };
  const usesKey = decision.mode === "ACCESS_KEY";

  let externalId: string | null;
  let targetId: string | undefined;
  if (usesKey) {
    if (externalIdInput && !isValidExternalId(externalIdInput)) {
      return { ok: false, error: AWS_EXTERNAL_ID_FORMAT_ERROR };
    }
    externalId = externalIdInput || null;
  } else {
    const label = params.label?.trim() ?? "";
    const cred = label ? await findApplianceCredential(engagementId, label) : null;
    if (!cred?.awsApplianceExternalId || !isApplianceExternalId(cred.awsApplianceExternalId)) {
      return { ok: false, error: "Generate the external ID for this label first." };
    }
    externalId = cred.awsApplianceExternalId;
    targetId = cred.id;
  }

  const result = await probeAwsRole({
    roleArn,
    externalId,
    mode: decision.mode,
    accessKeyId: usesKey ? accessKeyId : null,
    secretAccessKey: usesKey ? secretAccessKey : null,
  });

  // Never the external ID, the key, or AWS's own error text.
  await recordAuditEvent({
    action: "credential.test",
    actorId: gate.userId,
    actorEmail: gate.email,
    actorRole: gate.role,
    engagementId,
    targetType: "CloudCredential",
    targetId,
    outcome: result.ok ? "success" : "failure",
    metadata: {
      platform: "AWS",
      awsAuthMode: decision.mode,
      awsRoleArn: roleArn,
      errorCategory: result.ok ? null : result.category,
    },
  });

  if (!result.ok) return { ok: false, error: result.error };
  // Security review F3: in appliance mode the caller account is the
  // appliance's own AWS account — shown to admins only. With a key it is the
  // key owner's account, which the user supplied.
  const showCaller = usesKey || gate.role === "ADMIN";
  return {
    ok: true,
    callerAccount: showCaller ? result.callerAccount : undefined,
    assumedRoleArn: result.assumedRoleArn,
  };
}
