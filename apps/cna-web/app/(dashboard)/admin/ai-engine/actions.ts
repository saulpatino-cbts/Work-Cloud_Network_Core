"use server";

import { revalidatePath } from "next/cache";

import { type AuditAction, recordAuditEvent, recordRefusedAttempt } from "@/lib/audit";
import {
  BYO_ACK_STALE_MESSAGE,
  ByoAckStaleError,
  ByoKeyRejectedError,
  clearByoApiKey,
  clearByoDataEgressAck,
  setByoApiKey,
  setByoDataEgressAck,
} from "@/lib/ai-byo-credentials";
import { normalizeAiEngine, setActiveAiEngine } from "@/lib/ai-engine";
import { isByoProvider } from "@/lib/ai-engine-rules";
import { auth } from "@/lib/auth";
import { checkRateLimit } from "@/lib/rate-limit";

export type ByoKeyActionState = { error?: string; success?: string } | null;

/**
 * Save-time key probes reach the provider with an admin-pasted key, so they
 * are throttled per admin (CORE #179, F-05): a stolen admin session cannot use
 * the appliance as a key-testing oracle. Not exported — a "use server" module
 * may only export async functions.
 */
const BYO_KEY_PROBE_RATE_LIMIT = { limit: 5, windowMs: 15 * 60_000 } as const;
const BYO_KEY_PROBE_RATE_LIMITED_MESSAGE =
  "Too many key verification attempts. Wait a few minutes and try again.";
// Saving or clearing a key withdraws the data-egress acknowledgement
// (CORE #179, M-2) — say so, so the admin knows AI stays blocked until re-ack.
const KEY_SAVED_MESSAGE =
  "Key saved and verified. Record the data-egress acknowledgement again before AI runs. If this replaced a key, revoke the old one at the provider.";
// Audit reason when a key save or clear withdraws the acknowledgement (R-2).
const ACK_WITHDRAWN_BY_KEY_CHANGE = "key-change";
const KEY_REMOVED_MESSAGE =
  "Key removed and the data-egress acknowledgement withdrawn. Revoke the key at the provider too.";

/**
 * The `AppSetting` id a refused attempt names, per action.
 *
 * Board CORE #261: a refusal row is written for a caller who failed the
 * authorization check, so nothing it carries may come from the submitted form.
 * The BYO-key actions build their success-path `targetId` from the submitted
 * `provider`, and that submission has not been validated at the point the
 * refusal is recorded — so the refusal names the setting FAMILY, chosen here,
 * and never the string the caller sent. The action id already says whether the
 * attempt was a save or a clear.
 */
const REFUSAL_TARGET_IDS = {
  "ai.engine.change": "ai.engine.active",
  "ai.byo-key.save": "ai.byo",
  "ai.byo-key.clear": "ai.byo",
  "ai.byo-egress-ack.set": "ai.byo.dataEgressAck",
  "ai.byo-egress-ack.clear": "ai.byo.dataEgressAck",
} as const satisfies Partial<Record<AuditAction, string>>;

type AdminAuditAction = keyof typeof REFUSAL_TARGET_IDS;

/**
 * Platform-ADMIN gate for the admin AI-engine actions.
 *
 * The audit write happens BEFORE the throw, deliberately, matching what
 * `deleteEngagement` has always done (board CORE #261). Moving it after the
 * throw — or dropping `auditAction` so a call site gates without recording —
 * is the defect this exists to close; `audit-wiring.test.ts` watches for it.
 *
 * `recordRefusedAttempt` cannot reject, so the `throw` below is reached
 * whatever the audit write does. An unauthenticated caller is refused without
 * a row: there is no actor to attribute one to.
 */
async function requireAdmin(action: string, auditAction: AdminAuditAction) {
  const session = await auth();
  if (!session?.user) {
    throw new Error("Authentication required.");
  }
  if (session.user.role !== "ADMIN") {
    await recordRefusedAttempt({
      action: auditAction,
      actorId: session.user.id,
      actorEmail: session.user.email ?? null,
      actorRole: session.user.role ?? null,
      targetType: "AppSetting",
      targetId: REFUSAL_TARGET_IDS[auditAction],
      reason: "forbidden",
    });
    throw new Error(`Only admins can ${action}.`);
  }
  return session;
}

export async function setAiEngineAction(formData: FormData): Promise<void> {
  const session = await requireAdmin("switch the active AI engine", "ai.engine.change");

  const engine = normalizeAiEngine(formData.get("engine")?.toString());
  if (!engine) {
    throw new Error("Invalid AI engine.");
  }

  await setActiveAiEngine(engine, session.user.id);
  await recordAuditEvent({
    action: "ai.engine.change",
    actorId: session.user.id,
    actorEmail: session.user.email ?? null,
    actorRole: session.user.role,
    targetType: "AppSetting",
    targetId: "ai.engine.active",
    metadata: { engine },
  });
  revalidatePath("/admin/ai-engine");
}

/**
 * A key save or clear deletes the data-egress acknowledgement in the same
 * write (CORE #179, M-2). Record that withdrawal under the ack's own audit
 * action so the acknowledgement's history is complete (CORE #179, R-2).
 */
async function recordAckWithdrawnByKeyChange(
  session: Awaited<ReturnType<typeof requireAdmin>>,
  provider: string,
): Promise<void> {
  await recordAuditEvent({
    action: "ai.byo-egress-ack.clear",
    actorId: session.user.id,
    actorEmail: session.user.email ?? null,
    actorRole: session.user.role,
    targetType: "AppSetting",
    targetId: "ai.byo.dataEgressAck",
    metadata: { reason: ACK_WITHDRAWN_BY_KEY_CHANGE, provider },
  });
}

export async function setByoApiKeyAction(
  _prev: ByoKeyActionState,
  formData: FormData,
): Promise<ByoKeyActionState> {
  const session = await requireAdmin("manage AI provider keys", "ai.byo-key.save");

  const provider = formData.get("provider")?.toString() ?? "";
  if (!isByoProvider(provider)) return { error: "Invalid provider." };

  const apiKey = formData.get("apiKey")?.toString().trim() ?? "";
  if (!apiKey) return { error: "Paste an API key first." };

  const allowed = await checkRateLimit(
    session.user.id,
    "byoKeyProbe",
    BYO_KEY_PROBE_RATE_LIMIT.limit,
    BYO_KEY_PROBE_RATE_LIMIT.windowMs,
  );
  if (!allowed) return { error: BYO_KEY_PROBE_RATE_LIMITED_MESSAGE };

  let ackWithdrawn: boolean;
  try {
    ({ ackWithdrawn } = await setByoApiKey(provider, apiKey, session.user.id));
  } catch (error) {
    if (error instanceof ByoKeyRejectedError) {
      await recordAuditEvent({
        action: "ai.byo-key.save",
        outcome: "failure",
        actorId: session.user.id,
        actorEmail: session.user.email ?? null,
        actorRole: session.user.role,
        targetType: "AppSetting",
        targetId: `ai.byo.${provider}.apiKey`,
        // The provider rejected the key. Which provider and that it was
        // rejected is the whole record — no part of the key is written.
        metadata: { provider, reason: "rejected-by-provider" },
      });
      return { error: error.message };
    }
    throw error;
  }

  await recordAuditEvent({
    action: "ai.byo-key.save",
    actorId: session.user.id,
    actorEmail: session.user.email ?? null,
    actorRole: session.user.role,
    targetType: "AppSetting",
    targetId: `ai.byo.${provider}.apiKey`,
    metadata: { provider },
  });
  if (ackWithdrawn) await recordAckWithdrawnByKeyChange(session, provider);
  revalidatePath("/admin/ai-engine");
  return { success: KEY_SAVED_MESSAGE };
}

export async function clearByoApiKeyAction(
  _prev: ByoKeyActionState,
  formData: FormData,
): Promise<ByoKeyActionState> {
  const session = await requireAdmin("manage AI provider keys", "ai.byo-key.clear");

  const provider = formData.get("provider")?.toString() ?? "";
  if (!isByoProvider(provider)) return { error: "Invalid provider." };

  const { ackWithdrawn } = await clearByoApiKey(provider);
  await recordAuditEvent({
    action: "ai.byo-key.clear",
    actorId: session.user.id,
    actorEmail: session.user.email ?? null,
    actorRole: session.user.role,
    targetType: "AppSetting",
    targetId: `ai.byo.${provider}.apiKey`,
    metadata: { provider },
  });
  if (ackWithdrawn) await recordAckWithdrawnByKeyChange(session, provider);
  revalidatePath("/admin/ai-engine");
  return { success: KEY_REMOVED_MESSAGE };
}

/**
 * Records (or withdraws) the customer's acceptance that BYO AI sends
 * assessment data to a third-party provider (CORE #179, F-01). Admin-only,
 * re-checked here on the server, and audited either way.
 */
export async function setByoDataEgressAckAction(
  _prev: ByoKeyActionState,
  formData: FormData,
): Promise<ByoKeyActionState> {
  const session = await requireAdmin("acknowledge AI data egress", "ai.byo-egress-ack.set");

  if (formData.get("confirm")?.toString() !== "yes") {
    return { error: "Tick the confirmation box first." };
  }

  // Bind the ack to the providers, key version and configuration epoch the
  // page displayed (CORE #179, CORE #318): a configuration that changed, or a
  // withdrawal that happened, after load is not approved.
  const providers = (formData.get("providers")?.toString() ?? "")
    .split(",")
    .map((value) => value.trim())
    .filter(Boolean);
  const credentialVersion = formData.get("credentialVersion")?.toString() ?? "";
  const configEpoch = formData.get("configEpoch")?.toString() ?? "";
  if (!credentialVersion || !configEpoch || configEpoch.length > 128 || !providers.every(isByoProvider)) {
    return { error: BYO_ACK_STALE_MESSAGE };
  }

  let ack;
  try {
    ack = await setByoDataEgressAck(session.user.id, session.user.email ?? null, {
      providers: providers.filter(isByoProvider),
      credentialVersion,
      configEpoch,
    });
  } catch (error) {
    if (error instanceof ByoAckStaleError) return { error: error.message };
    throw error;
  }
  await recordAuditEvent({
    action: "ai.byo-egress-ack.set",
    actorId: session.user.id,
    actorEmail: session.user.email ?? null,
    actorRole: session.user.role,
    targetType: "AppSetting",
    targetId: "ai.byo.dataEgressAck",
    // `ackBinding` is the credential version: a SHA-256 over random-IV
    // ciphertext, safe to log. Named so the audit secret-key filter keeps it.
    metadata: {
      acknowledgedAt: ack.acknowledgedAt,
      providers: ack.providers.join(","),
      ackBinding: ack.credentialVersion,
    },
  });
  revalidatePath("/admin/ai-engine");
  return { success: "Data-egress acknowledgement recorded." };
}

export async function clearByoDataEgressAckAction(): Promise<ByoKeyActionState> {
  const session = await requireAdmin("acknowledge AI data egress", "ai.byo-egress-ack.clear");

  await clearByoDataEgressAck();
  await recordAuditEvent({
    action: "ai.byo-egress-ack.clear",
    actorId: session.user.id,
    actorEmail: session.user.email ?? null,
    actorRole: session.user.role,
    targetType: "AppSetting",
    targetId: "ai.byo.dataEgressAck",
  });
  revalidatePath("/admin/ai-engine");
  return { success: "Acknowledgement withdrawn. Bring-your-own AI is blocked until it is recorded again." };
}
