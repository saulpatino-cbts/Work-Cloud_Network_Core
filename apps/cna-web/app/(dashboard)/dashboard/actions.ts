"use server";

import { recordAuditEvent } from "@/lib/audit";
import { auth } from "@/lib/auth";
import { effectiveEngagementRole, roleCan } from "@/lib/authz";
import { prisma } from "@/lib/prisma";
import { deleteBlob, deleteContainer } from "@/lib/blob";
import { isBlobStorageAvailable } from "@/lib/storage";
import { revalidatePath } from "next/cache";
import { redirect } from "next/navigation";

export async function createEngagement(formData: FormData) {
  const session = await auth();
  if (!session?.user?.id) {
    redirect("/auth/signin");
  }

  // Platform-level: the caller is not a member of anything yet, and
  // createEngagement grants its creator an ADMIN membership below.
  if (!roleCan(session.user.role, "engagement:create")) {
    throw new Error("Your role cannot create engagements.");
  }

  const name = (formData.get("name") as string | null)?.trim() ?? "";
  const clientOrg = (formData.get("clientOrg") as string | null)?.trim() ?? "";

  if (!name || !clientOrg) {
    throw new Error("Engagement name and client organization are required.");
  }

  const engagement = await prisma.engagement.create({
    data: {
      name,
      clientOrg,
      members: {
        create: {
          userId: session.user.id,
          role: "ADMIN",
        },
      },
    },
  });

  revalidatePath("/dashboard");
  redirect(`/engagements/${engagement.id}`);
}

export async function deleteEngagement(formData: FormData) {
  const session = await auth();
  if (!session?.user?.id) {
    redirect("/auth/signin");
  }

  const engagementId = (formData.get("engagementId") as string | null)?.trim();
  if (!engagementId) return;

  // SEC-007 / C5: deleting a whole engagement (and every credential, finding,
  // deliverable and document in it) is destructive — restrict it to an
  // engagement ADMIN or a platform ADMIN. The engagement creator is granted an
  // ADMIN membership at creation time (see createEngagement), so this also
  // covers the owner without a dedicated createdById column. A plain member
  // (ANALYST / REVIEWER / CLIENT) cannot delete the engagement.
  const member = await prisma.engagementMember.findUnique({
    where: {
      engagementId_userId: { engagementId, userId: session.user.id },
    },
  });
  // CORE ARCH-04: the required role lives in lib/authz, not here. A platform
  // ADMIN may still tear down an engagement they are not a member of, which is
  // the one place membership is not required.
  const role = effectiveEngagementRole(session.user.role, member?.role);
  if (!roleCan(role, "engagement:delete")) {
    // DATA-009: a refused teardown is worth recording. Silently returning is
    // what the UI needs; it is not what an operator reading the trail needs.
    //
    // Awaited, not fire-and-forget: the action returns nothing the caller is
    // waiting on, and an unawaited promise is only as durable as the container
    // happens to be. The row most worth having would be the one most often
    // lost. `recordAuditEvent` cannot reject, so this cannot throw here.
    await recordAuditEvent({
      action: "engagement.delete",
      outcome: "failure",
      actorId: session.user.id,
      actorEmail: session.user.email ?? null,
      actorRole: role ?? session.user.role ?? null,
      engagementId,
      targetType: "Engagement",
      targetId: engagementId,
      metadata: { reason: "forbidden" },
    });
    return;
  }

  // DATA-009: read the label before the cascade removes it. The audit row has
  // to still make sense once the engagement it names no longer exists.
  const doomed = await prisma.engagement.findUnique({
    where: { id: engagementId },
    select: { name: true, clientOrg: true },
  });

  // DATA-001 / C6: remove backing object storage before the DB row so customer
  // artifacts are not orphaned. Best-effort — log and continue on blob errors,
  // then delete the row regardless (an orphaned blob is preferable to a
  // half-deleted engagement).
  const [documents, deliverables] = await Promise.all([
    prisma.ingestedDocument.findMany({
      where: { engagementId },
      select: { blobPath: true },
    }),
    prisma.deliverable.findMany({
      where: { engagementId, blobPath: { not: null } },
      select: { blobPath: true },
    }),
  ]);

  const blobPaths = [
    ...documents.map((d) => d.blobPath),
    ...deliverables.map((d) => d.blobPath),
  ].filter((p): p is string => Boolean(p));

  // Both backends enforce the authorized engagement on every object/prefix.
  // Preserve best-effort DB teardown if storage configuration is unavailable.
  if (isBlobStorageAvailable()) {
    for (const blobPath of blobPaths) {
      try {
        await deleteBlob(blobPath, engagementId);
      } catch (err) {
        console.error(`[deleteEngagement] blob delete failed for ${blobPath} (orphaned):`, err);
      }
    }

    // The per-engagement client-portal container (see cna-api /publish).
    try {
      await deleteContainer(`portal-${engagementId}`, engagementId);
    } catch (err) {
      console.error(`[deleteEngagement] portal container delete failed for portal-${engagementId} (orphaned):`, err);
    }
  }

  await prisma.engagement.delete({ where: { id: engagementId } });

  await recordAuditEvent({
    action: "engagement.delete",
    actorId: session.user.id,
    actorEmail: session.user.email ?? null,
    actorRole: role,
    engagementId,
    targetType: "Engagement",
    targetId: engagementId,
    targetLabel: doomed?.name ?? null,
    metadata: {
      clientOrg: doomed?.clientOrg ?? null,
      // Counts, not paths: enough to see the blast radius without copying
      // customer artifact names into a second table.
      blobObjectsDeleted: blobPaths.length,
    },
  });

  revalidatePath("/dashboard");
  redirect("/dashboard");
}
