"use client";

import { useActionState } from "react";

import {
  clearByoDataEgressAckAction,
  setByoDataEgressAckAction,
} from "@/app/(dashboard)/admin/ai-engine/actions";

const buttonClass =
  "rounded-lg px-4 py-2 text-sm font-semibold transition disabled:cursor-not-allowed disabled:bg-navy-200 disabled:text-navy-500 dark:disabled:bg-navy-700 dark:disabled:text-navy-400";

/**
 * Record or withdraw the BYO data-egress acknowledgement (CORE #179, F-01).
 * Disabled for non-admins; the server actions re-check the role regardless.
 */
export function EgressAckForm({
  acknowledged,
  isAdmin,
}: {
  acknowledged: boolean;
  isAdmin: boolean;
}) {
  const [setState, setAction, setting] = useActionState(setByoDataEgressAckAction, null);
  const [clearState, clearAction, clearing] = useActionState(clearByoDataEgressAckAction, null);
  const state = acknowledged ? clearState : setState;

  return (
    <div className="mt-5 space-y-3">
      {acknowledged ? (
        <form action={clearAction}>
          <button
            type="submit"
            disabled={!isAdmin || clearing}
            className={`${buttonClass} border border-navy-200 bg-white text-navy-700 hover:bg-navy-50 dark:border-navy-700 dark:bg-navy-900 dark:text-navy-100`}
          >
            {clearing ? "Withdrawing…" : "Withdraw acknowledgement"}
          </button>
        </form>
      ) : (
        <form action={setAction} className="space-y-3">
          <label className="flex items-start gap-3 text-sm text-navy-800 dark:text-navy-100">
            <input
              type="checkbox"
              name="confirm"
              value="yes"
              required
              disabled={!isAdmin || setting}
              className="mt-1"
            />
            <span>
              The customer has approved sending this assessment data to the provider named above,
              under the provider account whose key is entered on this page.
            </span>
          </label>
          <button
            type="submit"
            disabled={!isAdmin || setting}
            className={`${buttonClass} bg-navy-900 text-white hover:bg-navy-700 dark:bg-teal-500 dark:text-navy-950 dark:hover:bg-teal-400`}
          >
            {setting ? "Recording…" : "Record acknowledgement"}
          </button>
        </form>
      )}
      {state?.error && (
        <p className="rounded-xl border border-amber-200 bg-amber-50 p-3 text-sm text-amber-800">
          {state.error}
        </p>
      )}
      {state?.success && (
        <p className="rounded-xl border border-teal-200 bg-teal-50 p-3 text-sm text-teal-800">
          {state.success}
        </p>
      )}
    </div>
  );
}
