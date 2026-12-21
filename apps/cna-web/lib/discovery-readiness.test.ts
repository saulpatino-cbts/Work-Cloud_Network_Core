import { describe, expect, it } from "vitest";
import {
  bulkDiscoveryReadiness,
  isRunnableCredential,
  type RunnableCredentialFields,
} from "./discovery-readiness";

const verifiedAppliance: RunnableCredentialFields = {
  platform: "AWS",
  awsAuthMode: "APPLIANCE_IDENTITY",
  awsVerifiedAt: new Date(0),
  awsRoleArn: "arn:aws:iam::123456789012:role/CNA-ReadOnly",
  awsApplianceExternalId: "cna-clengagement01-" + "0".repeat(32),
};

describe("isRunnableCredential", () => {
  it("runs a verified appliance-identity credential", () => {
    expect(isRunnableCredential(verifiedAppliance)).toBe(true);
  });

  it.each(["awsVerifiedAt", "awsRoleArn", "awsApplianceExternalId"] as const)(
    "does not run an appliance-identity credential without %s",
    (field) => {
      expect(isRunnableCredential({ ...verifiedAppliance, [field]: null })).toBe(false);
    },
  );

  it("runs access-key AWS and Azure credentials as stored", () => {
    const unverified = { ...verifiedAppliance, awsVerifiedAt: null, awsApplianceExternalId: null };
    expect(isRunnableCredential({ ...unverified, awsAuthMode: "ACCESS_KEY" })).toBe(true);
    expect(isRunnableCredential({ ...unverified, platform: "AZURE" })).toBe(true);
  });
});

describe("bulkDiscoveryReadiness", () => {
  const ran = new Set<string | null>(["verified"]);

  it("lets a verified connection re-sync while a draft connection waits (PR #307 review)", () => {
    const readiness = bulkDiscoveryReadiness(
      [
        { id: "verified", runnable: true },
        { id: "draft", runnable: false },
      ],
      ran,
    );
    expect(readiness).toEqual({ allHaveRun: true, noneHaveRun: false });
  });

  it("offers Discover all when no runnable connection has run, ignoring drafts", () => {
    expect(
      bulkDiscoveryReadiness(
        [
          { id: "new", runnable: true },
          { id: "draft", runnable: false },
        ],
        ran,
      ),
    ).toEqual({ allHaveRun: false, noneHaveRun: true });
  });

  it("stays disabled for a mix of run and not-yet-run runnable connections", () => {
    expect(
      bulkDiscoveryReadiness(
        [
          { id: "verified", runnable: true },
          { id: "new", runnable: true },
        ],
        ran,
      ),
    ).toEqual({ allHaveRun: false, noneHaveRun: false });
  });

  it("offers nothing when only drafts exist", () => {
    expect(bulkDiscoveryReadiness([{ id: "draft", runnable: false }], new Set())).toEqual({
      allHaveRun: false,
      noneHaveRun: false,
    });
    expect(bulkDiscoveryReadiness([], new Set())).toEqual({ allHaveRun: false, noneHaveRun: false });
  });
});
