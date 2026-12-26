// Legacy provider error text scrub (CORE #324, item 3) — one-off container command.
//
// Rewrites stored DiscoveryJob.errorMessage / progressLog / topology
// block_reason values and blocked-subscription Finding descriptions that runs
// before CORE #312 / #316 filled with raw provider exception text. Design and
// guarantees: lib/legacy-provider-text-scrub.ts. Runs in the WEB image with the
// web container's env (DATABASE_URL, CNA_APPLIANCE_CLOUD), like the credential
// re-encrypt job:
//
//   node provider-text-tools/scripts/scrub-legacy-provider-text.mjs            # dry run
//   node provider-text-tools/scripts/scrub-legacy-provider-text.mjs --apply    # write
//
// (paths relative to the image's WORKDIR /app). A write to production rows: run
// it only in an owner-scheduled window, after a database backup, and read the
// dry run's counts first. Prints counts only; exit 0 = clean, 1 = refused values
// or conflicts, 2 = refused (bad arguments or CNA_APPLIANCE_CLOUD) or aborted
// (database error; it is safe to re-run).
import { registerHooks } from "node:module";

// The lib modules import each other extensionless (the app's bundler style);
// Node's type stripping needs the .ts file, so resolve those specifiers to it.
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (/^\.\.?\//.test(specifier) && !/\.[cm]?[jt]sx?$/.test(specifier) && context.parentURL?.endsWith(".ts")) {
      return nextResolve(`${specifier}.ts`, context);
    }
    return nextResolve(specifier, context);
  },
});

const { USAGE, formatReport, parseArgs, reportExitCode, resolveScrubCloud, scrubLegacyProviderText } =
  await import("../lib/legacy-provider-text-scrub.ts");

const parsed = parseArgs(process.argv.slice(2));
if ("help" in parsed) {
  console.log(USAGE);
  process.exit(0);
}
if ("error" in parsed) {
  console.error(`[scrub-legacy-provider-text] ${parsed.error}\n${USAGE}`);
  process.exit(2);
}

const cloud = resolveScrubCloud(process.env.CNA_APPLIANCE_CLOUD);
if (cloud === null) {
  console.error("[scrub-legacy-provider-text] refused: CNA_APPLIANCE_CLOUD must be azure or aws");
  process.exit(2);
}

const { PrismaClient } = (await import("@prisma/client")).default;
let prisma;
try {
  prisma = new PrismaClient();
  const report = await scrubLegacyProviderText(prisma, cloud, { apply: parsed.apply });
  console.log(formatReport(report));
  process.exitCode = reportExitCode(report);
} catch (error) {
  // A database error. Prisma messages can echo query arguments (the stored
  // text this job removes), so only the error class and Prisma code are printed.
  const name = error instanceof Error ? error.name : "UnknownError";
  const code = typeof error?.code === "string" ? ` ${error.code}` : "";
  console.error(`[scrub-legacy-provider-text] aborted: database error ${name}${code}; re-run`);
  process.exitCode = 2;
} finally {
  await prisma?.$disconnect().catch(() => undefined);
}
