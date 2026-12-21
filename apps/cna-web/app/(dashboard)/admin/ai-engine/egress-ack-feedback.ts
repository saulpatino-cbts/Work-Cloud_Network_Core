/**
 * Which feedback the data-egress acknowledgement form shows (CORE #179).
 * The form swaps between "record" and "withdraw" as soon as the page
 * revalidates, so the message must come from the action the admin last
 * submitted — not from the current acknowledged flag, which would hide the
 * success of the action that just flipped it.
 */
export type EgressAckIntent = "set" | "clear";

type Feedback = { success?: unknown; error?: unknown } | null | undefined;

/**
 * A success is shown only while it still describes the page: a key save or
 * clear revalidates the page with `acknowledged=false` without remounting the
 * form, so a "recorded" success would otherwise sit beside "Record
 * acknowledgement" (PR #305 review). Errors from the last action always show.
 */
export function egressAckFeedback<T extends Feedback>(
  lastIntent: EgressAckIntent | null,
  setState: T,
  clearState: T,
  acknowledged: boolean,
): T | null {
  const state = lastIntent === "set" ? setState : lastIntent === "clear" ? clearState : null;
  if (!state || state.error || !state.success) return state;
  const stillTrue = lastIntent === "set" ? acknowledged : !acknowledged;
  return stillTrue ? state : null;
}
