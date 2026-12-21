import { assertAiEngineReady } from "@/lib/ai-engine";
import { AiEngineConfigurationError, AiEngineUnavailableError } from "@/lib/ai-engine-rules";
import { requireSession } from "@/lib/engagement-authz";
import { safeErrorFields } from "@/lib/safe-error-log";

/**
 * Engine preflight for AI generation actions (CORE #179, R-1). Deliverable and
 * interactive-assessment actions create or replace rows before generation runs
 * in the background, and the report orchestrator turns failed sections into
 * placeholders — so a BYO engine without its data-egress acknowledgement or key
 * would otherwise replace a published report with an all-placeholder one.
 * Callers run this before any delete or row creation.
 *
 * Engine configuration detail is shown to platform admins only (the same
 * contract as analysis and the copilot chat route).
 */

const AI_GENERATION_LABEL = "AI generation";
const AI_GENERATION_PREFLIGHT_FAILED_MESSAGE =
  "AI generation could not start. Check that the active AI engine is configured, then try again — the error class and status have been logged.";

/** Generic failure for a completion that was not an engine refusal; the detail stays in the log. */
export const AI_GENERATION_FAILED_MESSAGE =
  "AI generation failed. Check that the active AI engine is reachable, then try again — the error class and status have been logged.";

/**
 * True for an engine refusal: a missing key or acknowledgement, an unreadable
 * stored key (`AiEngineUnavailableError`), or an invalid engine configuration
 * such as a bad CNA_BYO_AI_PROVIDERS (`AiEngineConfigurationError`). Both carry
 * operator-facing text with no secrets.
 */
export function isAiEngineRefusal(
  err: unknown,
): err is AiEngineUnavailableError | AiEngineConfigurationError {
  return err instanceof AiEngineUnavailableError || err instanceof AiEngineConfigurationError;
}

/**
 * The message for an engine refusal, wherever it was raised — preflight or
 * mid-completion (PR #305 review). The detail describes the appliance's AI
 * configuration, so only platform admins see it. Null when `err` is not a
 * refusal, so callers fall through to their own failure handling.
 */
export async function aiEngineRefusalMessage(
  err: unknown,
  label: string = AI_GENERATION_LABEL,
): Promise<string | null> {
  if (!isAiEngineRefusal(err)) return null;
  const caller = await requireSession();
  return caller?.platformRole === "ADMIN"
    ? `${label} is unavailable: ${err.message}`
    : `${label} is not available right now. Contact an administrator.`;
}

/** Null when the active engine can run a completion, else the error to return. */
export async function aiGenerationNotReadyMessage(scope: string): Promise<string | null> {
  try {
    await assertAiEngineReady();
    return null;
  } catch (err) {
    const refusal = await aiEngineRefusalMessage(err);
    if (refusal) return refusal;
    console.error(`[${scope}][preflight]`, safeErrorFields(err));
    return AI_GENERATION_PREFLIGHT_FAILED_MESSAGE;
  }
}
