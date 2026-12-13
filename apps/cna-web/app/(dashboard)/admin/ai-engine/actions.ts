"use server";

import { revalidatePath } from "next/cache";

import { type AuditAction, recordAuditEvent, recordRefusedAttempt } from "@/lib/audit";
import {
  ByoKeyRejectedError,
  clearByoApiKey,
  setByoApiKey,
} from "@/lib/ai-byo-credentials";
import { normalizeAiEngine, setActiveAiEngine } from "@/lib/ai-engine";
import { isByoProvider } from "@/lib/ai-engine-rules";
import { auth } from "@/lib/auth";

export type ByoKeyActionState = { error?: string; success?: string } | null;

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

export async function setByoApiKeyAction(
  _prev: ByoKeyActionState,
  formData: FormData,
): Promise<ByoKeyActionState> {
  const session = await requireAdmin("manage AI provider keys", "ai.byo-key.save");

  const provider = formData.get("provider")?.toString() ?? "";
  if (!isByoProvider(provider)) return { error: "Invalid provider." };

  const apiKey = formData.get("apiKey")?.toString().trim() ?? "";
  if (!apiKey) return { error: "Paste an API key first." };

  try {
    await setByoApiKey(provider, apiKey, session.user.id);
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
  revalidatePath("/admin/ai-engine");
  return { success: "Key saved and verified." };
}

export async function clearByoApiKeyAction(
  _prev: ByoKeyActionState,
  formData: FormData,
): Promise<ByoKeyActionState> {
  const session = await requireAdmin("manage AI provider keys", "ai.byo-key.clear");

  const provider = formData.get("provider")?.toString() ?? "";
  if (!isByoProvider(provider)) return { error: "Invalid provider." };

  await clearByoApiKey(provider);
  await recordAuditEvent({
    action: "ai.byo-key.clear",
    actorId: session.user.id,
    actorEmail: session.user.email ?? null,
    actorRole: session.user.role,
    targetType: "AppSetting",
    targetId: `ai.byo.${provider}.apiKey`,
    metadata: { provider },
  });
  revalidatePath("/admin/ai-engine");
  return { success: "Key removed." };
}
