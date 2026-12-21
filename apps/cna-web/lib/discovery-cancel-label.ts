// CORE #164: label of the discovery Cancel button. Client-safe (no server imports).
//
// The button stays clickable after a cancel was requested: if the runner died
// before honouring it, the user must be able to ask again rather than stare at
// a static "Cancelling…".

export const CANCEL_LABEL = "Cancel";
export const CANCEL_PENDING_LABEL = "Cancelling…";
export const CANCEL_RETRY_LABEL = "Cancelling… (retry)";

export function cancelButtonLabel(cancelRequested: boolean, isPending: boolean): string {
  if (isPending) return CANCEL_PENDING_LABEL;
  return cancelRequested ? CANCEL_RETRY_LABEL : CANCEL_LABEL;
}
