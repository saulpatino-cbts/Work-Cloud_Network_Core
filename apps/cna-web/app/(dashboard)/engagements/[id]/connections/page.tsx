import { prisma } from "@/lib/prisma";
import { requireEngagement } from "@/lib/engagement-authz";
import { serverApplianceCloud } from "@/lib/aws-auth-mode";
import { notFound } from "next/navigation";
import { CredentialForm } from "../cloud-credentials/credential-form";
import { isRunnableCredential } from "@/lib/discovery-readiness";
import { displaySafeDiscoveryJob } from "@/lib/discovery-job-display";
import { ConnectionsPanel } from "./connections-panel";

interface PageProps {
  params: Promise<{ id: string }>;
}

export default async function ConnectionsPage({ params }: PageProps) {
  const { id } = await params;

  const engagement = await prisma.engagement.findUnique({
    where: { id },
    select: { id: true, members: true },
  });
  if (!engagement) notFound();
  await requireEngagement(id, "engagement:readInternal");
  // The same strict rule as the server actions: it decides whether the form
  // offers appliance identity (PR #307 review).
  const cloud = serverApplianceCloud();

  let credentials: Awaited<ReturnType<typeof prisma.cloudCredential.findMany>> = [];
  let jobs: Awaited<ReturnType<typeof prisma.discoveryJob.findMany>> = [];

  try {
    [credentials, jobs] = await Promise.all([
      prisma.cloudCredential.findMany({
        where: { engagementId: id },
        orderBy: { createdAt: "asc" },
      }),
      prisma.discoveryJob.findMany({
        where: { engagementId: id },
        orderBy: { createdAt: "desc" },
        take: 200,
      }),
    ]);
  } catch {
    // migration pending
  }

  // Job rows from runs before CORE #312 can hold raw provider error text in the
  // progress log and error message; they reach the page only redacted (CORE #319).
  const jobsForPanel = jobs.map((j) => displaySafeDiscoveryJob({
    id: j.id,
    status: j.status,
    startedAt: j.startedAt,
    completedAt: j.completedAt,
    findingsCount: j.findingsCount,
    errorMessage: j.errorMessage,
    progressLog: j.progressLog,
    credentialId: j.credentialId,
    cancelRequestedAt: j.cancelRequestedAt,
  }, cloud));

  return (
    <div className="space-y-6">
      {/* ── Add cloud connection ── */}
      <section className="glass p-6">
        <h2 className="mb-1 text-lg font-semibold text-navy-800 dark:text-navy-100">
          Add Cloud Connection
        </h2>
        <p className="mb-4 text-sm text-navy-400">
          Provide Azure service principal credentials — each subscription becomes its own
          sync group — or an AWS access key plus the read-only role for cross-account
          discovery. Auth credentials are encrypted at rest.
        </p>
        <CredentialForm engagementId={id} cloud={cloud} />
      </section>

      {/* ── Cloud connections ── */}
      <section className="glass p-6">
        <h2 className="mb-1 text-lg font-semibold text-navy-800 dark:text-navy-100">
          Cloud Connections
        </h2>
        <p className="mb-5 text-sm text-navy-400">
          Each subscription is a separate sync group. Sync pulls a full inventory snapshot;
          re-sync updates only that subscription&apos;s data. Removing a subscription also removes
          all its findings from the assessment.
        </p>

        <ConnectionsPanel
          engagementId={id}
          cloud={cloud}
          credentials={credentials.map((c) => ({
            id: c.id,
            label: c.label,
            platform: c.platform,
            tenantId: c.tenantId,
            subscriptionIds: c.subscriptionIds,
            awsRoleArn: c.awsRoleArn,
            awsRegions: c.awsRegions,
            // Only the verdict reaches the client, not the fields behind it.
            runnable: isRunnableCredential(c),
          }))}
          jobs={jobsForPanel}
        />
      </section>
    </div>
  );
}
