import { prisma } from "@/lib/prisma";
import { deleteBlob } from "@/lib/blob";
import { completeAndPublishReplacing, finishDeliverable } from "@/lib/job-lease";
import { FATAL_STEP_ID } from "@/lib/deliverable-failure";
import { safeErrorFields } from "@/lib/safe-error-log";
import type { ProgressUpdate } from "@/lib/report-orchestrator";

const INTERACTIVE_TYPE = "INTERACTIVE_ASSESSMENT" as const;

/**
 * CORE #310: make a completed replacement the published assessment, then
 * remove the replaced rows' blobs (after the commit; storage is not
 * transactional). A lost lease publishes nothing and discards only the new blob.
 */
export async function publishReplacement(
  deliverableId: string,
  engagementId: string,
  publishedBy: string,
  data: { content: string; blobPath: string | null; progressLog: string },
): Promise<void> {
  const { blobPath } = data;
  const finished = await completeAndPublishReplacing(
    deliverableId, data, { engagementId, type: INTERACTIVE_TYPE, publishedBy },
  );
  if (!finished.ok) {
    // Lease lost (row replaced by a newer generation, deleted or reaped).
    console.warn("[runInteractiveAssessmentInBackground][lease-lost]", deliverableId);
    if (blobPath) await deleteBlob(blobPath, engagementId).catch(() => {});
    return;
  }
  const stale = finished.replacedBlobPaths.filter((path) => path !== blobPath);
  await Promise.all(
    stale.map((path) =>
      deleteBlob(path, engagementId).catch((err: unknown) => {
        console.error(`[publishReplacement] blob delete failed for ${path} (orphaned blob):`, safeErrorFields(err));
      }),
    ),
  );
}

/**
 * CORE #310: the orchestrator turns a failed section (a provider outage among
 * them) into a placeholder rather than rejecting. Such a report must not
 * displace a healthy published assessment: when one exists, fail the
 * replacement instead and keep it. Returns true when the row was failed.
 */
export async function keptPublishedOverIncompleteReplacement(
  deliverableId: string,
  engagementId: string,
  steps: ProgressUpdate[],
): Promise<boolean> {
  const failed = steps.filter((s) => s.status === "failed").length;
  if (failed === 0) return false;
  const published = await prisma.deliverable.findFirst({
    where: {
      engagementId,
      type: INTERACTIVE_TYPE,
      status: "COMPLETED",
      publishedAt: { not: null },
      id: { not: deliverableId },
    },
    select: { id: true },
  });
  if (!published) return false;
  const label =
    `Regeneration incomplete: ${failed} section(s) failed, so the published assessment was kept. ` +
    "Regenerate to try again.";
  await finishDeliverable(deliverableId, "FAILED", {
    progressLog: JSON.stringify([...steps, { stepId: FATAL_STEP_ID, label, status: "failed" }]),
  }).catch(() => false);
  return true;
}

