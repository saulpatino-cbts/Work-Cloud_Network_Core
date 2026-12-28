import Link from "next/link";
import { CreateInteractiveAssessmentButton } from "../presentation/_components/create-assessment-button";

/** An interactive-assessment row that is not (yet) the published one. */
export interface UnpublishedAssessment {
  id: string;
  status: string;
}

function emptyHeading(row: UnpublishedAssessment | undefined): string {
  if (row?.status === "RUNNING" || row?.status === "QUEUED") return "Interactive assessment generating";
  if (row?.status === "FAILED") return "Interactive assessment generation failed";
  return "No interactive assessment created";
}

function emptyDetail(storageAvailable: boolean, row: UnpublishedAssessment | undefined): string {
  if (!storageAvailable) {
    return "Not available on this appliance — the interactive assessment needs file storage, which is not configured for this deployment yet.";
  }
  if (row) return "Open the presentation site to follow progress or try again.";
  return "Generate one to enable the presentation site and share it with clients.";
}

/**
 * No published assessment yet (CORE #310): a first generation stays unpublished
 * until it completes, so say when one is running or has failed.
 */
export function InteractiveAssessmentEmptyState({
  engagementId,
  storageAvailable,
  unpublished,
}: {
  engagementId: string;
  storageAvailable: boolean;
  unpublished?: UnpublishedAssessment;
}) {
  return (
    <div className="glass flex items-center justify-between gap-4 p-5">
      <div>
        <p className="font-medium text-navy-400 dark:text-navy-300">{emptyHeading(unpublished)}</p>
        <p className="mt-0.5 text-sm text-navy-500">{emptyDetail(storageAvailable, unpublished)}</p>
      </div>
      {storageAvailable && (
        <Link
          href={`/engagements/${engagementId}/presentation`}
          className="flex shrink-0 items-center gap-1.5 rounded-lg border border-teal-700/50 px-4 py-2 text-sm font-semibold text-teal-700 dark:text-teal-400 transition-colors hover:bg-teal-50 dark:hover:bg-teal-900/20"
        >
          {unpublished ? "Open →" : "Create →"}
        </Link>
      )}
    </div>
  );
}

/**
 * CORE #310: regenerating keeps the published assessment live until the
 * replacement completes, so it is offered here instead of delete-then-create.
 * Keyed on the published row so a completed swap remounts the control.
 */
export function RegenerateInteractiveAssessment({
  engagementId,
  publishedId,
  unpublished,
}: {
  engagementId: string;
  publishedId: string;
  unpublished?: UnpublishedAssessment;
}) {
  return (
    <div className="glass flex flex-col gap-2 p-4">
      <p className="text-xs text-navy-500">
        Regenerating keeps the published assessment live until the new one finishes; a failed
        generation leaves it unchanged.
      </p>
      {unpublished?.status === "FAILED" && (
        <p role="alert" className="text-xs text-red-600 dark:text-red-400">
          The last regeneration failed; the published assessment above is unchanged. Regenerate
          to try again.
        </p>
      )}
      <CreateInteractiveAssessmentButton
        key={publishedId}
        engagementId={engagementId}
        existing={unpublished ? { id: unpublished.id, status: unpublished.status } : null}
        label="Regenerate interactive assessment"
      />
    </div>
  );
}
