import type { PrismaClient } from "@prisma/client";

import type { ApplianceCloud } from "./ai-engine-rules";
import { DISCOVERY_BLOCKED_TITLE_PREFIX } from "./discovery-block";
import { ScrubRefusal, scrubbedFindingDescription, scrubbedJobColumn, type JobColumn } from "./legacy-provider-text-values";

export {
  LEGACY_AWS_ACCESS_DENIED_BLOCK_REASON,
  LEGACY_AZURE_ACCESS_DENIED_BLOCK_REASON,
  scrubbedFindingDescription,
} from "./legacy-provider-text-values";

/**
 * One-off scrub of legacy provider error text in stored rows (CORE #324, item 3).
 *
 * Runs before CORE #312 / #316 stored raw provider exception text (account
 * ids, ARNs, request ids, resource paths) in DiscoveryJob.errorMessage,
 * DiscoveryJob.progressLog, the block_reason of DiscoveryJob.topologyJson's
 * subscriptions[] (Azure) and regions[] (AWS), and the description of
 * blocked-subscription findings. Since CORE #319 every page and API redacts
 * them at display time; this job rewrites the stored values so the raw text is
 * gone from the database too, with the rewrites in
 * lib/legacy-provider-text-values.ts (the pages read the same afterwards, but
 * for the AWS service health advice on a legacy sanitized AWS error).
 *
 * Same shape as the credential re-encrypt job (lib/credential-reencrypt.ts):
 * dry run unless `apply`; idempotent; keyset pagination; each write guarded by
 * the values and `updatedAt` that were read (a concurrent write wins and is
 * counted as a conflict), keeping `updatedAt`; QUEUED and RUNNING jobs are
 * skipped, because their rows are still being written and hold only current
 * text. The report holds counts and fixed messages only, never a stored value.
 * Runner: scripts/scrub-legacy-provider-text.mjs, shipped in the web image.
 *
 * Runs under Node's type stripping as well as under tsc/vitest: erasable
 * syntax only, relative imports, and only type imports from packages.
 */

export type ScrubDb = Pick<PrismaClient, "discoveryJob" | "finding">;

/** Rows read per query. Jobs carry whole topologies, so their pages are small. */
export const JOB_BATCH_SIZE = 25;
export const FINDING_BATCH_SIZE = 200;

/** Their rows are still being written, and only by current code. */
export const LIVE_JOB_STATUSES = ["QUEUED", "RUNNING"] as const;
const LIVE: readonly string[] = LIVE_JOB_STATUSES;

const JOB_COLUMNS: readonly JobColumn[] = ["errorMessage", "progressLog", "topologyJson"];

const UNEXPECTED_ERROR = "unexpected error while scrubbing a value";

type WriteCounts = { rewritten: number; conflicts: number };

export type JobScrubReport = WriteCounts & {
  scanned: number;
  live: number; // QUEUED or RUNNING, skipped
  clean: number; // nothing to change and nothing refused
  dirty: Record<JobColumn, number>;
  failed: number; // values refused (each counted once)
};

export type FindingScrubReport = WriteCounts & { scanned: number; clean: number; dirty: number; failed: number };

export type ScrubReport = {
  mode: "dry-run" | "apply";
  cloud: ApplianceCloud;
  jobs: JobScrubReport;
  findings: FindingScrubReport;
  /** Refusal count by fixed message. */
  failures: Record<string, number>;
};

type ScrubOptions = { apply: boolean; jobBatchSize?: number; findingBatchSize?: number };

type JobRow = { id: string; status: string; updatedAt: Date } & Record<JobColumn, string | null>;

/** Visits every row, a keyset page at a time (`id > last id seen`, ascending). */
async function forEachRow<T extends { id: string }>(
  readPage: (after: { gt: string } | undefined, take: number) => Promise<T[]>,
  take: number,
  visit: (row: T) => Promise<void>,
): Promise<void> {
  let after: { gt: string } | undefined;
  for (;;) {
    const rows = await readPage(after, take);
    for (const row of rows) await visit(row);
    if (rows.length < take) return;
    after = { gt: rows[rows.length - 1].id };
  }
}

function countWrite(report: WriteCounts, count: number): void {
  if (count === 1) report.rewritten += 1;
  else report.conflicts += 1;
}

/** `compute()`, or undefined after recording its refusal by fixed message. */
function attempt(compute: () => string, failures: Record<string, number>): string | undefined {
  try {
    return compute();
  } catch (error) {
    const message = error instanceof ScrubRefusal ? error.message : UNEXPECTED_ERROR;
    failures[message] = (failures[message] ?? 0) + 1;
    return undefined;
  }
}

/** The row's changed columns. A refused column is counted and left alone. */
function jobChanges(
  row: JobRow,
  cloud: ApplianceCloud,
  report: JobScrubReport,
  failures: Record<string, number>,
): Partial<Record<JobColumn, string>> {
  const changes: Partial<Record<JobColumn, string>> = {};
  for (const column of JOB_COLUMNS) {
    const value = row[column];
    if (typeof value !== "string") continue;
    const next = attempt(() => scrubbedJobColumn(column, value, cloud), failures);
    if (next === undefined) report.failed += 1;
    else if (next !== value) {
      changes[column] = next;
      report.dirty[column] += 1;
    }
  }
  return changes;
}

async function writeJob(db: ScrubDb, row: JobRow, changes: Partial<Record<JobColumn, string>>): Promise<number> {
  const guard = Object.fromEntries(Object.keys(changes).map((column) => [column, row[column as JobColumn]]));
  // A database error aborts the run: it is idempotent, so re-run it.
  const { count } = await db.discoveryJob.updateMany({
    where: { id: row.id, updatedAt: row.updatedAt, status: { notIn: [...LIVE_JOB_STATUSES] }, ...guard },
    data: { ...changes, updatedAt: row.updatedAt },
  });
  return count;
}

async function scrubJobs(
  db: ScrubDb,
  cloud: ApplianceCloud,
  options: ScrubOptions,
  failures: Record<string, number>,
): Promise<JobScrubReport> {
  const report: JobScrubReport = {
    scanned: 0,
    live: 0,
    clean: 0,
    dirty: { errorMessage: 0, progressLog: 0, topologyJson: 0 },
    rewritten: 0,
    conflicts: 0,
    failed: 0,
  };
  const readPage = (id: { gt: string } | undefined, take: number): Promise<JobRow[]> =>
    db.discoveryJob.findMany({
      where: { id },
      select: { id: true, status: true, errorMessage: true, progressLog: true, topologyJson: true, updatedAt: true },
      orderBy: { id: "asc" },
      take,
    });
  await forEachRow(readPage, options.jobBatchSize ?? JOB_BATCH_SIZE, async (row) => {
    report.scanned += 1;
    if (LIVE.includes(row.status)) {
      report.live += 1;
      return;
    }
    const failedBefore = report.failed;
    const changes = jobChanges(row, cloud, report, failures);
    if (Object.keys(changes).length === 0) {
      if (report.failed === failedBefore) report.clean += 1;
    } else if (options.apply) {
      countWrite(report, await writeJob(db, row, changes));
    }
  });
  return report;
}

async function scrubFindings(
  db: ScrubDb,
  options: ScrubOptions,
  failures: Record<string, number>,
): Promise<FindingScrubReport> {
  const report: FindingScrubReport = { scanned: 0, clean: 0, dirty: 0, rewritten: 0, conflicts: 0, failed: 0 };
  const readPage = (id: { gt: string } | undefined, take: number) =>
    db.finding.findMany({
      where: { title: { startsWith: DISCOVERY_BLOCKED_TITLE_PREFIX }, id },
      select: { id: true, title: true, description: true, updatedAt: true },
      orderBy: { id: "asc" },
      take,
    });
  await forEachRow(readPage, options.findingBatchSize ?? FINDING_BATCH_SIZE, async (row) => {
    report.scanned += 1;
    const next = attempt(() => scrubbedFindingDescription(row.title, row.description), failures);
    if (next === undefined) {
      report.failed += 1;
      return;
    }
    if (next === row.description) {
      report.clean += 1;
      return;
    }
    report.dirty += 1;
    if (!options.apply) return;
    const { count } = await db.finding.updateMany({
      where: { id: row.id, description: row.description, updatedAt: row.updatedAt },
      data: { description: next, updatedAt: row.updatedAt },
    });
    countWrite(report, count);
  });
  return report;
}

export async function scrubLegacyProviderText(
  db: ScrubDb,
  cloud: ApplianceCloud,
  options: ScrubOptions,
): Promise<ScrubReport> {
  const failures: Record<string, number> = {};
  const jobs = await scrubJobs(db, cloud, options, failures);
  const findings = await scrubFindings(db, options, failures);
  return { mode: options.apply ? "apply" : "dry-run", cloud, jobs, findings, failures };
}

/** Non-zero when anything needs attention: a refused value, or a conflict to re-run. */
export function reportExitCode(report: ScrubReport): number {
  const { jobs, findings } = report;
  return jobs.failed + jobs.conflicts + findings.failed + findings.conflicts > 0 ? 1 : 0;
}

const TAG = "[scrub-legacy-provider-text]";

export function formatReport(report: ScrubReport): string {
  const { jobs, findings } = report;
  const lines = [
    `${TAG} mode=${report.mode} cloud=${report.cloud}`,
    `${TAG} DiscoveryJob: scanned=${jobs.scanned} live-skipped=${jobs.live} clean=${jobs.clean} ` +
      `dirty-errorMessage=${jobs.dirty.errorMessage} dirty-progressLog=${jobs.dirty.progressLog} ` +
      `dirty-topologyJson=${jobs.dirty.topologyJson} rewritten=${jobs.rewritten} ` +
      `conflicts=${jobs.conflicts} failed=${jobs.failed}`,
    `${TAG} Finding (blocked subscription): scanned=${findings.scanned} clean=${findings.clean} ` +
      `dirty=${findings.dirty} rewritten=${findings.rewritten} conflicts=${findings.conflicts} failed=${findings.failed}`,
    ...Object.entries(report.failures).map(([message, count]) => `${TAG} failure x${count}: ${message}`),
  ];
  if (report.mode === "dry-run") lines.push(`${TAG} dry run: nothing written; re-run with --apply to rewrite.`);
  return lines.join("\n");
}

export const USAGE = "Usage: scrub-legacy-provider-text.mjs [--apply]  (dry run unless --apply)";

/** Parses argv after the script path. Unknown arguments are refused, not echoed. */
export function parseArgs(args: readonly string[]): { apply: boolean } | { help: true } | { error: string } {
  if (args.some((arg) => arg === "--help" || arg === "-h")) return { help: true };
  if (args.some((arg) => arg !== "--apply")) return { error: "Unknown argument; only --apply and --help are accepted" };
  return { apply: args.length > 0 };
}

/**
 * CNA_APPLIANCE_CLOUD by the rule the pages use (serverApplianceCloud: exactly
 * `aws` after trim, case-sensitive), but strict: the pages treat anything else
 * as Azure for display, while a rewrite is permanent, so the job accepts only
 * `aws` or `azure` and refuses to guess otherwise.
 */
export function resolveScrubCloud(value: string | undefined): ApplianceCloud | null {
  const clean = (value ?? "").trim();
  return clean === "aws" || clean === "azure" ? clean : null;
}
