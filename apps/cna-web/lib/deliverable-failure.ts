// CORE #164: why a deliverable generation failed, as recorded in its progress
// log. Client-safe (no server imports): the deliverables progress chip and the
// interactive-assessment button both render it.

/** Step the lease reaper appends when a run lost its owner (web restart, crash). */
export const INTERRUPTED_STEP_ID = "interrupted";
/** Step a runner appends when generation threw. */
export const FATAL_STEP_ID = "fatal";

interface FailureStep {
  stepId: string;
  label: string;
}

/**
 * The label to show for a FAILED generation: the reaper's "interrupted" reason
 * first (it is the most recent cause when present), then the runner's "fatal"
 * reason, else `fallback`.
 */
export function generationFailureMessage(steps: readonly FailureStep[], fallback: string): string {
  const byId = (id: string) => steps.find((s) => s.stepId === id)?.label;
  return byId(INTERRUPTED_STEP_ID) ?? byId(FATAL_STEP_ID) ?? fallback;
}
