import { createHash } from "node:crypto";

import type { Prisma, PrismaClient } from "@prisma/client";

/**
 * Credential re-encryption job (CORE #165, DATA-006).
 *
 * Rotates stored credentials under the current key of their own domain.
 * The cutover command (CORE #346) selects only BYO rows and opens pre-cutover
 * ciphertext with the cloud keyring. Which values count is decided by
 * lib/crypto.ts: in Phase 1 of the two-phase rollout
 * (CIPHERTEXT_WRITE_FORMAT = "legacy") it moves values from a previous key to
 * the current key and leaves current-key values untouched, so it never writes
 * a format a rollback image cannot read. Runner: scripts/reencrypt-credentials.mjs,
 * shipped in the web image (see the Dockerfile runner stage and .env.example).
 *
 * - Dry run by default: counts what would change and proves every nonempty
 *   value decrypts with the configured keyring, current-key values included
 *   (a corrupted value is counted as failed, never as current). `apply: true`
 *   writes.
 * - Idempotent: a value already under the current key is left alone.
 * - Keyset pagination (`> last key seen`, ascending): a row deleted between
 *   batches cannot end the scan early, as a cursor on that row would.
 * - Optimistic: each write is `updateMany` guarded by the value AND the
 *   `updatedAt` that were read, so any concurrent save to the row (including
 *   one that changed only the other secret or a non-secret field) wins and is
 *   counted as a conflict, never clobbered. `updatedAt` is kept, because the
 *   secret itself did not change; the timestamp guard is what stops that from
 *   restoring an older `updatedAt` over a newer save.
 * - Keeps a valid BYO data-egress acknowledgement valid (CORE #179). The ack
 *   is bound to a SHA-256 of the stored BYO key blobs, and a rewrite changes
 *   the blob but not the key. So in the same transaction as each BYO key
 *   rewrite, an ack whose binding matched the blobs before the rewrite is
 *   rebound to the blobs after it, guarded by the ack's value and `updatedAt`.
 *   A stale ack stays stale; an ack changed concurrently rolls the rewrite
 *   back and counts as a conflict. The shared epoch advisory lock serializes
 *   BYO rewrites with each other and with config/key/ack writers before any
 *   row lock or consent read.
 * - Reports counts only. Plaintext and ciphertext are never returned or
 *   logged; failures are aggregated by error message, which the crypto module
 *   guarantees contains neither (at most a non-secret key id).
 *
 * Runs under Node's type stripping as well as under tsc/vitest: erasable
 * syntax only, and only type imports apart from Node built-ins.
 */

/** The cipher operations the job needs; lib/crypto.ts provides them. */
export type CredentialCipher = {
  currentKeyId(): string;
  decrypt(ciphertext: string): string;
  encrypt(plaintext: string): string;
  needsReencryption(ciphertext: string): boolean;
};

export type ReencryptDb = Pick<PrismaClient, "cloudCredential" | "appSetting" | "$transaction">;

// Shared by web BYO writers, the epoch observer and BYO rotation. Python uses
// the same PostgreSQL lock tuple and local timeouts (routers/chat.py).
export const BYO_CONFIG_EPOCH_KEY = "ai.byo.configEpoch";
export const BYO_CONFIG_LOCK_NAMESPACE = "cna.app-setting";
export const BYO_ACK_LOCK_TIMEOUT_MS = 5_000;
export const BYO_ACK_STATEMENT_TIMEOUT_MS = 5_000;
export const BYO_ACK_TRANSACTION_TIMEOUT_MS = 10_000;

export function runByoCredentialTransaction<T>(
  db: Pick<ReencryptDb, "$transaction">,
  fn: (tx: Prisma.TransactionClient) => Promise<T>,
): Promise<T> {
  return db.$transaction(
    async (tx) => {
      // SET LOCAL, bounded even if the epoch lock is already held.
      await tx.$queryRaw`SELECT set_config('lock_timeout', ${`${BYO_ACK_LOCK_TIMEOUT_MS}ms`}, true), set_config('statement_timeout', ${`${BYO_ACK_STATEMENT_TIMEOUT_MS}ms`}, true)`;
      await tx.$executeRaw`SELECT pg_advisory_xact_lock(hashtext(${BYO_CONFIG_LOCK_NAMESPACE}), hashtext(${BYO_CONFIG_EPOCH_KEY}))`;
      return fn(tx);
    },
    // Read the committed state after acquiring the lock, not the snapshot
    // from when this transaction began waiting for the previous writer.
    { timeout: BYO_ACK_TRANSACTION_TIMEOUT_MS, isolationLevel: "ReadCommitted" },
  );
}

type StoredValue = { ref: string; value: string | null; updatedAt: Date };

type EncryptedField = {
  domain: "cloud" | "byo";
  label: string;
  list(db: ReencryptDb, after: string | undefined, take: number): Promise<StoredValue[]>;
  /** Write `next` only if the row still holds `row.value` AND `row.updatedAt`;
   *  true if it did. */
  write(db: ReencryptDb, row: StoredValue, next: string): Promise<boolean>;
};

/** Rows read per query; small enough to bound memory, large enough to be quick. */
export const REENCRYPT_BATCH_SIZE = 100;

/** AppSetting keys holding encrypted BYO AI keys: `ai.byo.<provider>.apiKey`
 *  (lib/ai-byo-credentials.ts byoSettingKey). Matched by pattern, not by the
 *  configured provider list, so a key left over from a provider that is no
 *  longer allowed is still re-encrypted. */
export const BYO_CREDENTIAL_SETTING_PREFIX = "ai.byo.";
export const BYO_CREDENTIAL_SETTING_SUFFIX = ".apiKey";

/** The data-egress acknowledgement row. Must equal BYO_DATA_EGRESS_ACK_KEY in
 *  lib/ai-byo-credentials.ts (pinned by credential-reencrypt.test.ts). */
export const BYO_DATA_EGRESS_ACK_SETTING_KEY = "ai.byo.dataEgressAck";

function byoKeySetting(provider: string): string {
  return `${BYO_CREDENTIAL_SETTING_PREFIX}${provider}${BYO_CREDENTIAL_SETTING_SUFFIX}`;
}

/**
 * The ack's credential version over `blobs`: SHA-256 hex of
 * `<provider>:<trimmed blob>` lines for the unique sorted providers, missing
 * key = empty. Must equal lib/ai-byo-credentials.ts byoCredentialVersion()
 * (pinned by credential-reencrypt.test.ts); this module cannot import it.
 */
export function ackCredentialVersion(
  providers: readonly string[],
  blobs: ReadonlyMap<string, string | null | undefined>,
): string {
  const input = [...new Set(providers)]
    .sort()
    .map((provider) => `${provider}:${(blobs.get(byoKeySetting(provider)) ?? "").trim()}`)
    .join("\n");
  return createHash("sha256").update(input, "utf8").digest("hex");
}

/** Thrown inside the transaction to roll a BYO key rewrite back. */
class AckConflictError extends Error {}

/**
 * Runs inside the BYO key rewrite's transaction, after the key row is written.
 * Rebinds a valid ack to the rewritten blob; leaves an absent, unparsable,
 * unrelated or already-stale ack alone. False when the ack row changed since
 * it was read (the caller rolls back).
 */
async function rebindByoAck(
  tx: Prisma.TransactionClient,
  row: StoredValue & { value: string },
  next: string,
): Promise<boolean> {
  const [ack] = await tx.appSetting.findMany({
    where: { key: { in: [BYO_DATA_EGRESS_ACK_SETTING_KEY] } },
    select: { key: true, value: true, updatedAt: true },
  });
  if (!ack?.value) return true;
  let parsed: Record<string, unknown>;
  try {
    const json: unknown = JSON.parse(ack.value);
    if (json === null || typeof json !== "object" || Array.isArray(json)) return true;
    parsed = json as Record<string, unknown>;
  } catch {
    return true;
  }
  const providers = parsed.providers;
  if (!Array.isArray(providers) || !providers.every((p) => typeof p === "string")) return true;
  if (!providers.some((provider) => byoKeySetting(provider) === row.ref)) return true;

  const rows = await tx.appSetting.findMany({
    where: { key: { in: providers.map(byoKeySetting) } },
    select: { key: true, value: true },
  });
  const before = new Map(rows.map((r) => [r.key, r.value]));
  before.set(row.ref, row.value);
  if (parsed.credentialVersion !== ackCredentialVersion(providers, before)) return true;
  const after = new Map(before).set(row.ref, next);

  const { count } = await tx.appSetting.updateMany({
    where: { key: BYO_DATA_EGRESS_ACK_SETTING_KEY, value: ack.value, updatedAt: ack.updatedAt },
    data: {
      value: JSON.stringify({ ...parsed, credentialVersion: ackCredentialVersion(providers, after) }),
      updatedAt: ack.updatedAt,
    },
  });
  return count === 1;
}

/** Keyset condition: strictly after the last key seen (none on the first page). */
function keysetAfter(after: string | undefined): { gt: string } | undefined {
  return after === undefined ? undefined : { gt: after };
}

/**
 * EVERY column or row that holds a lib/crypto.ts ciphertext. Found from
 * prisma/schema.prisma and every encrypt() caller:
 *   app/(dashboard)/engagements/[id]/cloud-credentials/actions.ts → spSecretEnc, awsSecretEnc
 *   lib/ai-byo-credentials.ts setByoApiKey()                       → AppSetting ai.byo.<p>.apiKey
 * A new encrypted field must be added here, or rotation will strand it.
 * lib/credential-reencrypt.test.ts pins this list against the schema.
 */
export const ENCRYPTED_FIELDS: readonly EncryptedField[] = [
  {
    domain: "cloud",
    label: "CloudCredential.spSecretEnc",
    async list(db, after, take) {
      const rows = await db.cloudCredential.findMany({
        where: { spSecretEnc: { not: null }, id: keysetAfter(after) },
        select: { id: true, spSecretEnc: true, updatedAt: true },
        orderBy: { id: "asc" },
        take,
      });
      return rows.map((r) => ({ ref: r.id, value: r.spSecretEnc, updatedAt: r.updatedAt }));
    },
    async write(db, row, next) {
      const { count } = await db.cloudCredential.updateMany({
        where: { id: row.ref, spSecretEnc: row.value, updatedAt: row.updatedAt },
        data: { spSecretEnc: next, updatedAt: row.updatedAt },
      });
      return count === 1;
    },
  },
  {
    domain: "cloud",
    label: "CloudCredential.awsSecretEnc",
    async list(db, after, take) {
      const rows = await db.cloudCredential.findMany({
        where: { awsSecretEnc: { not: null }, id: keysetAfter(after) },
        select: { id: true, awsSecretEnc: true, updatedAt: true },
        orderBy: { id: "asc" },
        take,
      });
      return rows.map((r) => ({ ref: r.id, value: r.awsSecretEnc, updatedAt: r.updatedAt }));
    },
    async write(db, row, next) {
      const { count } = await db.cloudCredential.updateMany({
        where: { id: row.ref, awsSecretEnc: row.value, updatedAt: row.updatedAt },
        data: { awsSecretEnc: next, updatedAt: row.updatedAt },
      });
      return count === 1;
    },
  },
  {
    domain: "byo",
    label: `AppSetting ${BYO_CREDENTIAL_SETTING_PREFIX}<provider>${BYO_CREDENTIAL_SETTING_SUFFIX}`,
    async list(db, after, take) {
      const rows = await db.appSetting.findMany({
        where: {
          key: {
            startsWith: BYO_CREDENTIAL_SETTING_PREFIX,
            endsWith: BYO_CREDENTIAL_SETTING_SUFFIX,
            ...keysetAfter(after),
          },
        },
        select: { key: true, value: true, updatedAt: true },
        orderBy: { key: "asc" },
        take,
      });
      return rows.map((r) => ({ ref: r.key, value: r.value, updatedAt: r.updatedAt }));
    },
    async write(db, row, next) {
      const value = row.value;
      if (value === null) return false;
      try {
        return await runByoCredentialTransaction(db, async (tx) => {
          const { count } = await tx.appSetting.updateMany({
            where: { key: row.ref, value, updatedAt: row.updatedAt },
            data: { value: next, updatedAt: row.updatedAt },
          });
          if (count !== 1) return false;
          if (!(await rebindByoAck(tx, { ...row, value }, next))) throw new AckConflictError();
          return true;
        });
      } catch (error) {
        if (error instanceof AckConflictError) return false;
        throw error;
      }
    },
  },
];

export type FieldReport = {
  label: string;
  scanned: number;
  empty: number;
  current: number;
  stale: number; // decryptable, but not held by the current key (see needsReencryption)
  rewritten: number;
  conflicts: number;
  failed: number;
};

export type ReencryptReport = {
  mode: "dry-run" | "apply" | "verify";
  currentKeyId: string;
  fields: FieldReport[];
  /** Failure count by error message (no plaintext, no ciphertext). */
  failures: Record<string, number>;
};

function messageOf(error: unknown): string {
  return error instanceof Error ? error.message : "Unknown error";
}

export async function reencryptStoredCredentials(
  db: ReencryptDb,
  cipher: CredentialCipher,
  options: { apply: boolean; verify?: boolean; batchSize?: number; fields?: readonly EncryptedField[] },
): Promise<ReencryptReport> {
  if (options.verify && options.apply) throw new Error("Verification is read-only");
  // Fails closed on a malformed keyring before any row is touched.
  const currentKeyId = cipher.currentKeyId();
  const batchSize = options.batchSize ?? REENCRYPT_BATCH_SIZE;
  const failures: Record<string, number> = {};
  const fail = (report: FieldReport, error: unknown) => {
    report.failed += 1;
    const message = messageOf(error);
    failures[message] = (failures[message] ?? 0) + 1;
  };

  const fields: FieldReport[] = [];
  for (const field of options.fields ?? ENCRYPTED_FIELDS) {
    if (options.verify && field.domain !== "byo") continue;
    const report: FieldReport = {
      label: field.label,
      scanned: 0,
      empty: 0,
      current: 0,
      stale: 0,
      rewritten: 0,
      conflicts: 0,
      failed: 0,
    };
    let after: string | undefined;
    for (;;) {
      const rows = await field.list(db, after, batchSize);
      for (const row of rows) {
        report.scanned += 1;
        const value = row.value?.trim();
        if (!value) {
          report.empty += 1;
          continue;
        }
        let plaintext: string;
        try {
          // Decrypt first: needsReencryption() classifies a v2 value by its key
          // id alone, so a corrupted current-key value would otherwise count as
          // current and the completion check would read clean.
          plaintext = cipher.decrypt(value);
          if (!cipher.needsReencryption(value)) {
            report.current += 1;
            continue;
          }
        } catch (error) {
          fail(report, error);
          continue;
        }
        report.stale += 1;
        if (!options.apply) continue;

        let next: string;
        try {
          next = cipher.encrypt(plaintext);
          if (cipher.decrypt(next) !== plaintext) throw new Error("Re-encrypted value did not round-trip");
        } catch (error) {
          fail(report, error);
          continue;
        }
        // A database error aborts the run: it is idempotent, so re-run it.
        if (await field.write(db, row, next)) report.rewritten += 1;
        else report.conflicts += 1;
      }
      if (rows.length < batchSize) break;
      after = rows[rows.length - 1].ref;
    }
    fields.push(report);
  }
  return { mode: options.apply ? "apply" : options.verify ? "verify" : "dry-run", currentKeyId, fields, failures };
}

/** Verify also fails on stale values; plain dry runs keep their usual exit semantics. */
export function reportExitCode(report: ReencryptReport): number {
  return report.fields.some((f) => f.failed > 0 || f.conflicts > 0 || (report.mode === "verify" && f.stale > 0))
    ? 1
    : 0;
}

export function formatReport(report: ReencryptReport): string {
  const lines = [
    `[reencrypt-credentials] mode=${report.mode} current-key-id=${report.currentKeyId}`,
    ...report.fields.map(
      (f) =>
        `[reencrypt-credentials] ${f.label}: scanned=${f.scanned} empty=${f.empty} ` +
        `current=${f.current} stale=${f.stale} rewritten=${f.rewritten} ` +
        `conflicts=${f.conflicts} failed=${f.failed}`,
    ),
    ...Object.entries(report.failures).map(
      ([message, count]) => `[reencrypt-credentials] failure x${count}: ${message}`,
    ),
  ];
  if (report.mode === "dry-run")
    lines.push("[reencrypt-credentials] dry run: nothing written; re-run with --apply to rewrite stale values.");
  return lines.join("\n");
}

type Scope = "cloud" | "byo" | "migrate-byo" | "verify-byo" | "check-keyrings";
const EXPLICIT_SCOPES = new Map<string, Scope>([
  ["--byo", "byo"],
  ["--migrate-byo", "migrate-byo"],
  ["--verify", "verify-byo"],
  ["--check-keyrings", "check-keyrings"],
]);

export const USAGE =
  "Usage: reencrypt-credentials.mjs [--byo | --migrate-byo] [--apply] [--quiesced]\n" +
  "       reencrypt-credentials.mjs --verify         (read-only BYO completion check)\n" +
  "       reencrypt-credentials.mjs --check-keyrings (no database; both keyrings required)\n" +
  "Default: cloud only, dry run. --migrate-byo --apply requires --quiesced.";

/** Parses argv after the script path. Unknown arguments are refused. */
export function parseArgs(
  args: readonly string[],
): { apply: boolean; scope: Scope } | { help: true } | { error: string } {
  let apply = false;
  let scope: Scope = "cloud";
  let quiesced = false;
  for (const arg of args) {
    const requested = EXPLICIT_SCOPES.get(arg);
    if (arg === "--apply") apply = true;
    else if (arg === "--quiesced") quiesced = true;
    else if (requested) {
      if (scope !== "cloud") return { error: "Select only one mode" };
      scope = requested;
    } else if (arg === "--help" || arg === "-h") return { help: true };
    // The argument is not echoed: a mistyped invocation must not copy a pasted
    // secret into the container log.
    else return { error: "Unknown argument" };
  }
  if (apply && (scope === "verify-byo" || scope === "check-keyrings")) {
    return { error: "Cannot apply in a read-only mode" };
  }
  if (quiesced && scope !== "migrate-byo") return { error: "--quiesced is only for BYO cutover" };
  if (scope === "migrate-byo" && apply && !quiesced) {
    return { error: "Drain all BYO readers and writers before --apply, then pass --quiesced" };
  }
  return { apply, scope };
}
