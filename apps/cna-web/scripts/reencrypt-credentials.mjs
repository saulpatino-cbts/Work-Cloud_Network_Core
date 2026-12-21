// Credential re-encryption job (CORE #165, DATA-006) — one-off container command.
//
// Runs in the WEB image, which already holds everything it needs and nothing
// more: DATABASE_URL with write access to the two tables, the keyring
// (CREDENTIAL_ENCRYPTION_KEY + CREDENTIAL_ENCRYPTION_KEYS_PREVIOUS) and the
// generated Prisma client. The migrator image is deliberately NOT used: it holds
// the database-owner credential and has never needed the encryption key.
//
//   node credential-tools/scripts/reencrypt-credentials.mjs            # dry run
//   node credential-tools/scripts/reencrypt-credentials.mjs --apply    # write
//
// (paths relative to the image's WORKDIR /app). The .ts modules below are
// executed by Node's built-in type stripping, so the job runs the exact
// lib/crypto.ts the web tier encrypts with — no second implementation.
// Prints counts only; exit 0 = clean, 1 = failures or conflicts, 2 = refused
// (bad arguments or keyring) or aborted (database error; it is safe to re-run).
import prismaClientPackage from "@prisma/client";

import { currentKeyId, decrypt, encrypt, needsReencryption } from "../lib/crypto.ts";
import {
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

const { PrismaClient } = prismaClientPackage;

// Keyring first, before any database connection: its messages are fixed strings
// from lib/crypto.ts and never contain a key.
try {
  currentKeyId();
} catch (error) {
  console.error(
    `[reencrypt-credentials] refused: ${error instanceof Error ? error.message : "invalid keyring"}`,
  );
  process.exit(2);
}

const prisma = new PrismaClient();
try {
  const report = await reencryptStoredCredentials(
    prisma,
    { currentKeyId, decrypt, encrypt, needsReencryption },
    { apply: parsed.apply },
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
