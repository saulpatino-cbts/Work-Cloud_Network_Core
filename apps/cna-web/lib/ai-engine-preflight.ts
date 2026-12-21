import { assertAiEngineReady } from "@/lib/ai-engine";
import { AiEngineUnavailableError } from "@/lib/ai-engine-rules";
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

const AI_GENERATION_UNAVAILABLE_MESSAGE =
  "AI generation is not available right now. Contact an administrator.";
const AI_GENERATION_PREFLIGHT_FAILED_MESSAGE =
  "AI generation could not start. Check that the active AI engine is configured, then try again — the error class and status have been logged.";

/** Null when the active engine can run a completion, else the error to return. */
export async function aiGenerationNotReadyMessage(scope: string): Promise<string | null> {
  try {
    await assertAiEngineReady();
    return null;
  } catch (err) {
    if (err instanceof AiEngineUnavailableError) {
      const caller = await requireSession();
      return caller?.platformRole === "ADMIN"
        ? `AI generation is unavailable: ${err.message}`
        : AI_GENERATION_UNAVAILABLE_MESSAGE;
    }
    console.error(`[${scope}][preflight]`, safeErrorFields(err));
    return AI_GENERATION_PREFLIGHT_FAILED_MESSAGE;
  }
}
