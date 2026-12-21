/**
 * Which feedback the data-egress acknowledgement form shows (CORE #179).
 * The form swaps between "record" and "withdraw" as soon as the page
 * revalidates, so the message must come from the action the admin last
 * submitted — not from the current acknowledged flag, which would hide the
 * success of the action that just flipped it.
 */
export type EgressAckIntent = "set" | "clear";

export function egressAckFeedback<T>(lastIntent: EgressAckIntent | null, setState: T, clearState: T): T | null {
  if (lastIntent === "set") return setState;
  if (lastIntent === "clear") return clearState;
  return null;
}
