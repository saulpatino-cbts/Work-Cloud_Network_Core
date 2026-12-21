// Board CORE #193: which stored credentials discovery will run, shared by the
// server action that starts discovery and the Connections panel that offers
// it, so both count the same credentials.
import type { CloudCredential } from "@prisma/client";

export type RunnableCredentialFields = Pick<
  CloudCredential,
  "platform" | "awsAuthMode" | "awsVerifiedAt" | "awsRoleArn" | "awsApplianceExternalId"
>;

// An appliance-identity AWS credential runs only once it has passed Test and
// save (security review F1/F2); every other credential is runnable as stored.
export function isRunnableCredential(cred: RunnableCredentialFields): boolean {
  if (cred.platform !== "AWS" || cred.awsAuthMode !== "APPLIANCE_IDENTITY") return true;
  return Boolean(cred.awsVerifiedAt && cred.awsRoleArn && cred.awsApplianceExternalId);
}

export type BulkDiscoveryReadiness = { allHaveRun: boolean; noneHaveRun: boolean };

// "Discover all" / "Re-sync all" eligibility over the credentials discovery
// would actually run. A draft (unverified) connection is left out, exactly as
// startAllDiscovery leaves it out, so it can never block bulk discovery for the
// verified ones (PR #307 review).
export function bulkDiscoveryReadiness(
  credentials: readonly { id: string; runnable: boolean }[],
  credentialIdsWithJobs: ReadonlySet<string | null>,
): BulkDiscoveryReadiness {
  const runnable = credentials.filter((c) => c.runnable);
  if (runnable.length === 0) return { allHaveRun: false, noneHaveRun: false };
  return {
    allHaveRun: runnable.every((c) => credentialIdsWithJobs.has(c.id)),
    noneHaveRun: runnable.every((c) => !credentialIdsWithJobs.has(c.id)),
  };
}
