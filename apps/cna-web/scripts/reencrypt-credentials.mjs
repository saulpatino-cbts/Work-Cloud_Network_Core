// Credential re-encryption job (CORE #165, DATA-006) — one-off container command.
//
// Runs in the WEB image. Database modes use DATABASE_URL and the generated
// Prisma client; only --apply needs table write access. Only the explicit BYO
// cutover and no-DB keyring preflight read both rings. The migrator image is
// deliberately NOT used: it holds the owner credential and needs neither ring.
//
//   node credential-tools/scripts/reencrypt-credentials.mjs            # dry run
//   node credential-tools/scripts/reencrypt-credentials.mjs --apply    # write
//   node credential-tools/scripts/reencrypt-credentials.mjs --byo      # BYO rotation
//   node credential-tools/scripts/reencrypt-credentials.mjs --migrate-byo
//   node credential-tools/scripts/reencrypt-credentials.mjs --migrate-byo --apply --quiesced
//   node credential-tools/scripts/reencrypt-credentials.mjs --verify   # read-only BYO completion
//   node credential-tools/scripts/reencrypt-credentials.mjs --check-keyrings  # no DB
//
// (paths relative to the image's WORKDIR /app). The .ts modules below are
// executed by Node's built-in type stripping, so the job runs the exact
// lib/crypto.ts the web tier encrypts with — no second implementation.
// Exit 0 = clean, 1 = failures/conflicts (or stale rows with --verify), 2 = refused
// (bad arguments or keyring) or aborted (database error; it is safe to re-run).
import {
  byoCipher,
  createByoMigrationCipher,
  currentKeyId,
  decrypt,
  encrypt,
  needsReencryption,
  validateSeparateKeyrings,
} from "../lib/crypto.ts";
import {
  ENCRYPTED_FIELDS,
  USAGE,
  formatReport,
  parseArgs,
  reencryptStoredCredentials,
  reportExitCode,
} from "../lib/credential-reencrypt.ts";

const parsed = parseArgs(process.argv.slice(2));
if ("help" in parsed) {
  console.log(USAGE);
  process.exit(0);
}
if ("error" in parsed) {
  console.error(`[reencrypt-credentials] ${parsed.error}\n${USAGE}`);
  process.exit(2);
}

// Keyring first, before any database connection: its messages are fixed strings
// from lib/crypto.ts and never contain a key.
let cipher;
try {
  if (parsed.scope === "check-keyrings") {
    validateSeparateKeyrings();
    console.log("[reencrypt-credentials] cloud and BYO keyrings are valid and disjoint");
    process.exit(0);
  }
  cipher = parsed.scope === "cloud"
    ? { currentKeyId, decrypt, encrypt, needsReencryption }
    : parsed.scope === "migrate-byo" ? createByoMigrationCipher() : byoCipher;
  cipher.currentKeyId();
} catch (error) {
  console.error(
    `[reencrypt-credentials] refused: ${error instanceof Error ? error.message : "invalid keyring"}`,
  );
  process.exit(2);
}

const { default: { PrismaClient } } = await import("@prisma/client");
const prisma = new PrismaClient();
try {
  const report = await reencryptStoredCredentials(
    prisma,
    cipher,
    {
      apply: parsed.apply,
      verify: parsed.scope === "verify-byo",
      fields: ENCRYPTED_FIELDS.filter((field) => field.domain === (parsed.scope === "cloud" ? "cloud" : "byo")),
    },
  );
  console.log(formatReport(report));
  process.exitCode = reportExitCode(report);
} catch (error) {
  // A database error. Prisma messages can echo query arguments (stored
  // ciphertext), so only the error class and Prisma code are printed. The job is
  // idempotent: fix the cause and re-run.
  const name = error instanceof Error ? error.name : "UnknownError";
  const code = typeof error?.code === "string" ? ` ${error.code}` : "";
  console.error(`[reencrypt-credentials] aborted: database error ${name}${code}; re-run`);
  process.exitCode = 2;
} finally {
  await prisma.$disconnect().catch(() => undefined);
}
