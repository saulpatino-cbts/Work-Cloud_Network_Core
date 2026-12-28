/**
 * CORE #324 item 3 — the one-off scrub of legacy provider error text in stored
 * rows. The scrub must remove the raw text while every page reads as it does
 * today (the one exception is pinned below), never touch a live job or a concurrently changed row, refuse
 * what it cannot rewrite safely, and print no stored value.
 */
import { spawnSync } from "node:child_process";
import * as nodeModule from "node:module";
import { existsSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it, vi } from "vitest";

import type { ApplianceCloud } from "./ai-engine-rules";
import { applianceCloudIsAws } from "./aws-auth-mode";
import { blockedBannerAdvice, displaySafeFindingDescription, isCurrentBlockedFindingDescription } from "./discovery-block";
import { JOB_ERROR_SEE_LOGS, displaySafeDiscoveryJob } from "./discovery-job-display";
import {
  LEGACY_AWS_ACCESS_DENIED_BLOCK_REASON,
  LEGACY_AZURE_ACCESS_DENIED_BLOCK_REASON,
  formatReport,
  parseArgs,
  reportExitCode,
  resolveScrubCloud,
  scrubLegacyProviderText,
  scrubbedFindingDescription,
  type ScrubDb,
} from "./legacy-provider-text-scrub";
import {
  AWS_BLOCK_REMEDIATION,
  AWS_SANITIZED_DOWNSTREAM_ERROR,
  AZURE_BLOCK_REMEDIATION,
  blockReasonCategory,
  summarizeBlockReason,
} from "./summarize-error";

const LEAK = "RequestId: 5e1f-SENTINEL-324 arn:aws:iam::999988887777:role/Leak324";
const SENTINEL = "SENTINEL-324";
const T0 = new Date("2026-01-01T00:00:00Z");
const SUB = "11111111-2222-3333-4444-555555555555";
// Beyond 2^53, so JSON.parse cannot keep it exact, in integer, decimal and
// exponent form; and one that overflows to Infinity.
const INEXACT_INTEGER = "9".repeat(21);
const INEXACT_NUMBERS = [INEXACT_INTEGER, `${INEXACT_INTEGER}.0`, "1e400"];
const BLOCKED_TITLE = "Discovery blocked for subscription 'Prod'";

type JobRow = {
  id: string;
  status: string;
  errorMessage: string | null;
  progressLog: string | null;
  topologyJson: string | null;
  updatedAt: Date;
};
type FindingRow = { id: string; title: string; description: string; updatedAt: Date };

function sameValue(a: unknown, b: unknown): boolean {
  return a instanceof Date && b instanceof Date ? a.getTime() === b.getTime() : a === b;
}

/** Just enough of Prisma for the job: keyset `gt`, `startsWith`, `notIn` and equality guards. */
function fakeDb(jobs: JobRow[], findings: FindingRow[], hooks: { beforeWrite?: () => void } = {}) {
  const page = <T extends { id: string }>(rows: T[], gt: string | undefined, take: number) =>
    rows
      .filter((r) => gt === undefined || r.id > gt)
      .sort((a, b) => (a.id < b.id ? -1 : 1))
      .slice(0, take)
      .map((r) => ({ ...r }));
  const update = <T extends { id: string }>(rows: T[], where: Record<string, unknown>, data: Partial<T>) => {
    hooks.beforeWrite?.();
    const row = rows.find((r) =>
      Object.entries(where).every(([k, v]) => {
        const actual = r[k as keyof T];
        if (v !== null && typeof v === "object" && "notIn" in v) return !(v.notIn as unknown[]).includes(actual);
        return sameValue(actual, v);
      }),
    );
    if (!row) return { count: 0 };
    Object.assign(row, data);
    return { count: 1 };
  };
  const db = {
    discoveryJob: {
      findMany: vi.fn(async (args: { where: { id?: { gt: string } }; take: number }) => page(jobs, args.where.id?.gt, args.take)),
      updateMany: vi.fn(async (args: { where: Record<string, unknown>; data: Partial<JobRow> }) => update(jobs, args.where, args.data)),
    },
    finding: {
      findMany: vi.fn(async (args: { where: { title: { startsWith: string }; id?: { gt: string } }; take: number }) =>
        page(findings.filter((f) => f.title.startsWith(args.where.title.startsWith)), args.where.id?.gt, args.take),
      ),
      updateMany: vi.fn(async (args: { where: Record<string, unknown>; data: Partial<FindingRow> }) => update(findings, args.where, args.data)),
    },
  };
  return db as typeof db & ScrubDb;
}

const azureTopology = JSON.stringify({
  tenant_id: "t-1",
  subscriptions: [
    { subscription_id: "sub-1", discovery_blocked: true, block_reason: `AuthorizationFailed: ${LEAK}` },
    { subscription_id: "sub-2", discovery_blocked: true, block_reason: `throttled: ${LEAK}` },
    { subscription_id: "sub-3", discovery_blocked: true, block_reason: `Something odd ${LEAK}` },
    { subscription_id: "sub-4", discovery_blocked: true, block_reason: `access_denied: ${AZURE_BLOCK_REMEDIATION.access_denied}` },
    { subscription_id: "sub-5", discovery_blocked: false, block_reason: null },
  ],
});

function azureSeed() {
  const jobs: JobRow[] = [
    {
      id: "j1",
      status: "FAILED",
      errorMessage: `(AuthorizationFailed) The client does not have authorization. ${LEAK}`,
      progressLog: JSON.stringify([
        `[10:00:00 UTC] [sub-1] BGP data skipped: ${LEAK}`,
        `[10:00:01 UTC] [sub-1] WARNING — vnets: HTTP 403 — ${LEAK}`,
        `[10:00:02 UTC]   sub-1: BLOCKED — ${LEAK}`,
        "[10:00:03 UTC] Discovery complete",
      ]),
      topologyJson: azureTopology,
      updatedAt: T0,
    },
    {
      id: "j2",
      status: "FAILED",
      errorMessage: `Traceback (most recent call last):\n  ${LEAK}`,
      progressLog: `[10:00:00 UTC] Pre-check: subscription ${SUB} NOT accessible — ${LEAK}\n  continuation ${LEAK}`,
      topologyJson: null,
      updatedAt: T0,
    },
    {
      id: "j3",
      status: "COMPLETED",
      errorMessage: null,
      progressLog: JSON.stringify(["[10:00:00 UTC] [sub-1] BGP data skipped (throttled)"]),
      topologyJson: JSON.stringify({ subscriptions: [{ block_reason: `throttled: ${AZURE_BLOCK_REMEDIATION.throttled}` }] }),
      updatedAt: T0,
    },
    { id: "j4", status: "RUNNING", errorMessage: null, progressLog: JSON.stringify([`skipped: ${LEAK}`]), topologyJson: null, updatedAt: T0 },
  ];
  const findings: FindingRow[] = [
    {
      id: "f1",
      title: BLOCKED_TITLE,
      description: `The service principal lacks permissions to discover subscription ${SUB}. Reason: ${LEAK}. Network topology is unknown for this subscription.`,
      updatedAt: T0,
    },
    {
      id: "f2",
      title: BLOCKED_TITLE,
      description: `The service principal lacks permissions to discover subscription ${SUB}. Reason: access_denied: Grant ${LEAK}. Network topology is unknown for this subscription.`,
      updatedAt: T0,
    },
    {
      id: "f3",
      title: BLOCKED_TITLE,
      description: `Discovery could not read subscription ${SUB}. Reason category: throttled. Azure Resource Manager throttled discovery. Network topology is unknown for this subscription.`,
      updatedAt: T0,
    },
  ];
  return { jobs, findings };
}

/** Everything a page renders from a job's stored columns. */
function rendered(job: JobRow, cloud: ApplianceCloud) {
  const shown = displaySafeDiscoveryJob(job, cloud);
  const topology = job.topologyJson ? (JSON.parse(job.topologyJson) as Record<string, Array<{ block_reason?: string | null }>>) : {};
  const reasons = [...(topology.subscriptions ?? []), ...(topology.regions ?? [])].map((s) => s.block_reason);
  return {
    errorMessage: shown.errorMessage,
    progressLog: shown.progressLog,
    reasons: reasons.map((r) => (r ? summarizeBlockReason(r, cloud) : r)),
    categories: reasons.map(blockReasonCategory),
    banner: blockedBannerAdvice(reasons),
  };
}

describe("legacy provider text scrub (CORE #324)", () => {
  it("dry run counts what would change and writes nothing", async () => {
    const { jobs, findings } = azureSeed();
    const before = structuredClone({ jobs, findings });
    const db = fakeDb(jobs, findings);
    const report = await scrubLegacyProviderText(db, "azure", { apply: false });
    expect(report.jobs).toMatchObject({ scanned: 4, live: 1, clean: 1, rewritten: 0, failed: 0 });
    expect(report.jobs.dirty).toEqual({ errorMessage: 2, progressLog: 2, topologyJson: 1 });
    expect(report.findings).toMatchObject({ scanned: 3, clean: 1, dirty: 2, rewritten: 0 });
    expect(db.discoveryJob.updateMany).not.toHaveBeenCalled();
    expect(db.finding.updateMany).not.toHaveBeenCalled();
    expect({ jobs, findings }).toEqual(before);
    expect(formatReport(report)).toContain("dry run: nothing written");
  });

  it("removes the raw text, keeps every page's rendering, and is idempotent", async () => {
    const { jobs, findings } = azureSeed();
    const shownBefore = jobs.map((j) => rendered(j, "azure"));
    const db = fakeDb(jobs, findings);

    const report = await scrubLegacyProviderText(db, "azure", { apply: true });
    expect(report.jobs).toMatchObject({ rewritten: 2, conflicts: 0, failed: 0 });
    expect(report.findings).toMatchObject({ rewritten: 2, conflicts: 0, failed: 0 });
    expect(reportExitCode(report)).toBe(0);
    expect(formatReport(report)).not.toContain(SENTINEL);

    // The running job is never touched; every finished row is clean.
    expect(jobs.find((j) => j.id === "j4")?.progressLog).toContain(SENTINEL);
    const finished = jobs.filter((j) => j.id !== "j4");
    expect(JSON.stringify([finished, findings])).not.toContain(SENTINEL);
    expect(jobs.every((j) => j.updatedAt === T0)).toBe(true);

    expect(jobs.map((j) => rendered(j, "azure"))).toEqual(shownBefore);
    expect(jobs[1].errorMessage).toBe(JOB_ERROR_SEE_LOGS);
    const stored = JSON.parse(jobs[0].topologyJson!).subscriptions.map((s: { block_reason: string | null }) => s.block_reason);
    expect(stored).toEqual([
      LEGACY_AZURE_ACCESS_DENIED_BLOCK_REASON,
      `throttled: ${AZURE_BLOCK_REMEDIATION.throttled}`,
      "Discovery was blocked; see the discovery logs.",
      `access_denied: ${AZURE_BLOCK_REMEDIATION.access_denied}`,
      null,
    ]);

    // Findings become what apps/cna-api writes today, keeping id and category.
    expect(findings[0].description).toBe(
      `The service principal lacks permissions to discover subscription ${SUB}. Reason: see the discovery logs. Network topology is unknown for this subscription.`,
    );
    expect(findings[1].description).toBe(
      `Discovery could not read subscription ${SUB}. Reason category: access_denied. The discovery identity lacks permission to read the subscription. Network topology is unknown for this subscription.`,
    );
    for (const f of findings) expect(displaySafeFindingDescription(f.title, f.description)).toBe(f.description);

    const again = await scrubLegacyProviderText(db, "azure", { apply: true });
    expect(again.jobs).toMatchObject({ clean: 3, rewritten: 0, failed: 0 });
    expect(again.findings).toMatchObject({ clean: 3, rewritten: 0 });
  });

  it("keeps the AWS appliance's rendering of legacy region reasons and errors", async () => {
    const topology = JSON.stringify({
      engagement_id: "e1",
      regions: [
        { region: "eu-west-1", discovery_blocked: true, block_reason: `An error occurred (AccessDenied) when calling DescribeVpcs: ${LEAK}` },
        { region: "eu-west-2", discovery_blocked: true, block_reason: `A downstream AWS service request failed. See the API logs for details.\n${LEAK}` },
        { region: "eu-west-3", discovery_blocked: true, block_reason: `opt_in_required: ${LEAK}` },
        { region: "us-east-1", discovery_blocked: true, block_reason: `access_denied: ${AWS_BLOCK_REMEDIATION.access_denied}` },
      ],
    });
    const jobs: JobRow[] = [
      { id: "a1", status: "FAILED", errorMessage: `User is not authorized to perform: sts:AssumeRole ${LEAK}`, progressLog: null, topologyJson: topology, updatedAt: T0 },
    ];
    const shownBefore = rendered(jobs[0], "aws");
    const report = await scrubLegacyProviderText(fakeDb(jobs, []), "aws", { apply: true });
    expect(report.jobs).toMatchObject({ rewritten: 1, failed: 0 });
    expect(JSON.stringify(jobs)).not.toContain(SENTINEL);
    expect(rendered(jobs[0], "aws")).toEqual(shownBefore);
    expect(JSON.parse(jobs[0].topologyJson!).regions[0].block_reason).toBe(LEGACY_AWS_ACCESS_DENIED_BLOCK_REASON);
  });

  it("keeps each reason's category, so the inventory banner keeps its advice", async () => {
    // A free-text AuthorizationFailed reason carries no category; a canonical
    // access_denied one would outrank throttled and replace the banner advice.
    const topology = JSON.stringify({
      subscriptions: [
        { subscription_id: "sub-1", discovery_blocked: true, block_reason: `AuthorizationFailed: ${LEAK}` },
        { subscription_id: "sub-2", discovery_blocked: true, block_reason: `throttled: ${AZURE_BLOCK_REMEDIATION.throttled}` },
      ],
    });
    const jobs: JobRow[] = [{ id: "c1", status: "COMPLETED", errorMessage: null, progressLog: null, topologyJson: topology, updatedAt: T0 }];
    const before = rendered(jobs[0], "azure");
    expect(before.banner).toBe(blockedBannerAdvice([`throttled: ${AZURE_BLOCK_REMEDIATION.throttled}`]));
    await scrubLegacyProviderText(fakeDb(jobs, []), "azure", { apply: true });
    expect(JSON.stringify(jobs)).not.toContain(SENTINEL);
    expect(rendered(jobs[0], "azure")).toEqual(before);
  });

  it("stores the sanitized AWS message itself, since its displayed form is not shown unchanged", async () => {
    const jobs: JobRow[] = [
      { id: "d1", status: "FAILED", errorMessage: `${AWS_SANITIZED_DOWNSTREAM_ERROR}\n${LEAK}`, progressLog: null, topologyJson: null, updatedAt: T0 },
    ];
    const report = await scrubLegacyProviderText(fakeDb(jobs, []), "aws", { apply: true });
    expect(report.jobs).toMatchObject({ rewritten: 1, failed: 0 });
    // What today's API writes; the page shows it without the AWS service health advice.
    expect(jobs[0].errorMessage).toBe(AWS_SANITIZED_DOWNSTREAM_ERROR);
    expect(displaySafeDiscoveryJob(jobs[0], "aws").errorMessage).toBe(AWS_SANITIZED_DOWNSTREAM_ERROR);
    const again = await scrubLegacyProviderText(fakeDb(jobs, []), "aws", { apply: true });
    expect(again.jobs).toMatchObject({ clean: 1, rewritten: 0 });
  });

  it("does not overwrite a row changed after it was read", async () => {
    const { jobs, findings } = azureSeed();
    const later = new Date("2026-02-01T00:00:00Z");
    let first = true;
    const db = fakeDb(jobs, findings, {
      beforeWrite: () => {
        if (first) jobs[0].updatedAt = later;
        first = false;
      },
    });
    const report = await scrubLegacyProviderText(db, "azure", { apply: true });
    expect(report.jobs).toMatchObject({ rewritten: 1, conflicts: 1 });
    expect(reportExitCode(report)).toBe(1);
    expect(jobs[0].errorMessage).toContain(SENTINEL);
  });

  it("refuses an unreadable topology without echoing it, and still scrubs the row's other columns", async () => {
    const jobs: JobRow[] = [
      { id: "b1", status: "FAILED", errorMessage: `boom ${LEAK}`, progressLog: null, topologyJson: `{not json ${LEAK}`, updatedAt: T0 },
      ...INEXACT_NUMBERS.map((n, i) => ({
        id: `b${i + 2}`,
        status: "COMPLETED",
        errorMessage: null,
        progressLog: null,
        topologyJson: `{"subscriptions":[{"block_reason":"x ${SENTINEL}"}],"asn":${n}}`,
        updatedAt: T0,
      })),
    ];
    const report = await scrubLegacyProviderText(fakeDb(jobs, []), "azure", { apply: true });
    expect(report.jobs).toMatchObject({ failed: 4, rewritten: 1, clean: 0 });
    expect(reportExitCode(report)).toBe(1);
    expect(report.failures).toEqual({
      "topologyJson holds a number JSON.parse cannot keep exact": 3,
      "topologyJson is not valid JSON": 1,
    });
    expect(formatReport(report)).not.toContain(SENTINEL);
    expect(jobs[0].errorMessage).toBe(JOB_ERROR_SEE_LOGS);
    expect(jobs[0].topologyJson).toContain(SENTINEL);
    INEXACT_NUMBERS.forEach((n, i) => expect(jobs[i + 1].topologyJson).toContain(n));
  });

  it("rebuilds a blocked finding with an unreadable subscription id the way the writer does", () => {
    const next = scrubbedFindingDescription(BLOCKED_TITLE, `Discovery could not read subscription ${SUB}\n${LEAK}. Reason category: other.`);
    expect(next).toBe(
      "Discovery could not read subscription unknown. Reason category: other. An unexpected Azure API error occurred; see the discovery logs. Network topology is unknown for this subscription.",
    );
    expect(isCurrentBlockedFindingDescription(next)).toBe(true);
    expect(scrubbedFindingDescription("Open NSG rule", `raw ${LEAK}`)).toBe(`raw ${LEAK}`);
  });

  it("refuses to guess the appliance cloud and never echoes an unknown argument", () => {
    // The pages' rule (serverApplianceCloud): exactly `aws` after trim, case-sensitive.
    expect([" aws ", "aws", " AWS ", "Aws"].map(applianceCloudIsAws)).toEqual([true, true, false, false]);
    expect(resolveScrubCloud(" aws ")).toBe("aws");
    expect(resolveScrubCloud(" AWS ")).toBeNull();
    expect(resolveScrubCloud("Aws")).toBeNull();
    expect(resolveScrubCloud("azure")).toBe("azure");
    expect(resolveScrubCloud("Azure")).toBeNull();
    expect(resolveScrubCloud(undefined)).toBeNull();
    expect(resolveScrubCloud("gcp")).toBeNull();
    expect(parseArgs([])).toEqual({ apply: false });
    expect(parseArgs(["--apply"])).toEqual({ apply: true });
    expect(JSON.stringify(parseArgs([`--token=${SENTINEL}`]))).not.toContain(SENTINEL);
  });
});

describe("legacy provider text scrub: shipped runner (CORE #324)", () => {
  const webRoot = join(dirname(fileURLToPath(import.meta.url)), "..");
  const script = join(webRoot, "scripts", "scrub-legacy-provider-text.mjs");

  // The scrub module's runtime import closure: what the image must ship.
  function runtimeClosure(entry: string, seen = new Set<string>()): Set<string> {
    seen.add(entry);
    const source = readFileSync(join(webRoot, "lib", entry), "utf8");
    for (const match of source.matchAll(/^import (?!type )[^;]*? from "\.\/([\w-]+)";/gm)) {
      const file = `${match[1]}.ts`;
      if (!seen.has(file)) runtimeClosure(file, seen);
    }
    for (const match of source.matchAll(/^export \{[^}]*\} from "\.\/([\w-]+)";/gm)) {
      const file = `${match[1]}.ts`;
      if (!seen.has(file)) runtimeClosure(file, seen);
    }
    return seen;
  }

  it("ships every module the scrub loads at runtime in the web image", () => {
    const closure = runtimeClosure("legacy-provider-text-scrub.ts");
    expect(closure.size).toBeGreaterThan(4);
    const dockerfile = readFileSync(join(webRoot, "Dockerfile"), "utf8");
    const copy = dockerfile.split("\n").find((line) => line.includes("./provider-text-tools/lib/")) ?? "";
    for (const file of closure) {
      expect(existsSync(join(webRoot, "lib", file))).toBe(true);
      expect(copy, `${file} missing from the Dockerfile COPY`).toContain(`/app/lib/${file} `);
    }
    expect(dockerfile).toContain("COPY --from=builder /app/scripts/scrub-legacy-provider-text.mjs ./provider-text-tools/scripts/");
  });

  const features = (process as { features?: { typescript?: unknown } }).features;
  const canStripTypes =
    typeof (nodeModule as { registerHooks?: unknown }).registerHooks === "function" && Boolean(features?.typescript);

  it.skipIf(!canStripTypes)("loads under Node type stripping and refuses without an appliance cloud", () => {
    const env = { ...process.env, CNA_APPLIANCE_CLOUD: "" };
    const help = spawnSync(process.execPath, [script, "--help"], { encoding: "utf8", env });
    expect(help.status, help.stderr).toBe(0);
    expect(help.stdout).toContain("Usage: scrub-legacy-provider-text.mjs");
    const refused = spawnSync(process.execPath, [script], { encoding: "utf8", env });
    expect(refused.status).toBe(2);
    expect(refused.stderr).toContain("CNA_APPLIANCE_CLOUD must be azure or aws");
  });
});
