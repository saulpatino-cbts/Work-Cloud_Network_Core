import { createCipheriv, randomBytes } from "crypto";
import { spawnSync } from "node:child_process";
import { readdirSync, readFileSync, statSync } from "fs";
import { join, relative } from "path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { BYO_DATA_EGRESS_ACK_KEY, byoCredentialVersion } from "./ai-byo-credentials";
import { BYO_ENGINES, type ByoProvider } from "./ai-engine-rules";
import {
  ackCredentialVersion,
  BYO_CREDENTIAL_SETTING_PREFIX,
  BYO_DATA_EGRESS_ACK_SETTING_KEY,
  BYO_CREDENTIAL_SETTING_SUFFIX,
  ENCRYPTED_FIELDS,
  formatReport,
  parseArgs,
  reencryptStoredCredentials,
  reportExitCode,
  type ReencryptDb,
} from "./credential-reencrypt";
import * as crypto from "./crypto";

vi.mock("./prisma", () => ({ prisma: {} }));

const OLD_KEY = Buffer.alloc(32, 0x21).toString("base64"); // synthetic test key
const NEW_KEY = Buffer.alloc(32, 0x42).toString("base64"); // synthetic test key
const STRANGER_KEY = Buffer.alloc(32, 0x63).toString("base64"); // synthetic test key

const cipher = {
  currentKeyId: crypto.currentKeyId,
  decrypt: crypto.decrypt,
  encrypt: crypto.encrypt,
  needsReencryption: crypto.needsReencryption,
};

type CredRow = { id: string; spSecretEnc: string | null; awsSecretEnc: string | null; updatedAt: Date };
type SettingRow = { key: string; value: string; updatedAt: Date };

type KeysetArgs = { take: number; orderBy: Record<string, "asc">; cursor?: unknown; skip?: number };

/**
 * Just enough of Prisma's findMany/updateMany semantics for the job's queries:
 * `where` equality (Dates by instant) / `not: null` / `startsWith` / `endsWith` / `gt`, ascending
 * order, `take`. `cursor`/`skip` are refused: the job must page by keyset.
 * `beforeFind` runs before each findMany (call number from 1), so a test can
 * mutate the table between batches.
 */
/** Prisma `where` equality: a Date matches by instant, everything else by value. */
function sameValue(a: unknown, b: unknown): boolean {
  return a instanceof Date && b instanceof Date ? a.getTime() === b.getTime() : a === b;
}

function fakeDb(
  creds: CredRow[],
  settings: SettingRow[],
  hooks: { onWrite?: () => void; beforeFind?: (call: number) => void } = {},
) {
  let finds = 0;
  // Undo log of the open transaction: only its own writes roll back.
  let txUndo: Array<() => void> | null = null;
  const pageOf = <T,>(rows: T[], keyOf: (r: T) => string, gt: string | undefined, args: KeysetArgs) => {
    if (args.cursor !== undefined || args.skip !== undefined) throw new Error("cursor/skip paging is not allowed");
    const cmp = (a: string, b: string) => (a < b ? -1 : a > b ? 1 : 0);
    return rows
      .filter((r) => gt === undefined || cmp(keyOf(r), gt) > 0)
      .sort((a, b) => cmp(keyOf(a), keyOf(b)))
      .slice(0, args.take);
  };
  const db = {
    cloudCredential: {
      findMany: vi.fn(async (args: KeysetArgs & { where: Record<string, unknown> & { id?: { gt: string } } }) => {
        hooks.beforeFind?.(++finds);
        const column = Object.keys(args.where).find((k) => k !== "id") as "spSecretEnc" | "awsSecretEnc";
        const live = creds.filter((r) => r[column] !== null);
        return pageOf(live, (r) => r.id, args.where.id?.gt, args).map((r) => ({ ...r }));
      }),
      updateMany: vi.fn(async (args: { where: Record<string, unknown>; data: Record<string, unknown> }) => {
        hooks.onWrite?.();
        const { id, ...guard } = args.where;
        const row = creds.find(
          (r) => r.id === id && Object.entries(guard).every(([k, v]) => sameValue(r[k as keyof CredRow], v)),
        );
        if (!row) return { count: 0 };
        Object.assign(row, args.data);
        return { count: 1 };
      }),
    },
    appSetting: {
      findMany: vi.fn(async (args: KeysetArgs & { where: { key: { startsWith: string; endsWith: string; gt?: string; in?: string[] } } }) => {
        // Point reads by key (the ack rebind) are not pages: no hook, no paging.
        if (args.where.key.in) return settings.filter((r) => args.where.key.in!.includes(r.key)).map((r) => ({ ...r }));
        hooks.beforeFind?.(++finds);
        const { startsWith, endsWith, gt } = args.where.key;
        const live = settings.filter((r) => r.key.startsWith(startsWith) && r.key.endsWith(endsWith));
        return pageOf(live, (r) => r.key, gt, args).map((r) => ({ ...r }));
      }),
      updateMany: vi.fn(async (args: { where: Partial<SettingRow> & { key: string }; data: Partial<SettingRow> }) => {
        hooks.onWrite?.();
        const { key, ...guard } = args.where;
        const row = settings.find(
          (r) => r.key === key && Object.entries(guard).every(([k, v]) => sameValue(r[k as keyof SettingRow], v)),
        );
        if (!row) return { count: 0 };
        const prior = { ...row };
        txUndo?.push(() => Object.assign(row, prior));
        Object.assign(row, args.data);
        return { count: 1 };
      }),
    },
    $queryRaw: vi.fn(async () => []),
    $executeRaw: vi.fn<(sql: TemplateStringsArray, ...values: unknown[]) => Promise<number>>(async () => 0),
    // Interactive transaction: the callback gets this db; a throw undoes the
    // settings writes it made (the only table written inside one).
    $transaction: vi.fn(async (fn: (tx: unknown) => Promise<unknown>) => {
      const undo: Array<() => void> = [];
      txUndo = undo;
      try {
        return await fn(db);
      } catch (error) {
        undo.reverse().forEach((revert) => revert());
        throw error;
      } finally {
        txUndo = null;
      }
    }),
  };
  return db;
}

function setKeys(current: string, previous = ""): void {
  vi.stubEnv("CREDENTIAL_ENCRYPTION_KEY", current);
  vi.stubEnv("CREDENTIAL_ENCRYPTION_KEYS_PREVIOUS", previous);
}

const T0 = new Date("2026-01-01T00:00:00Z");

/** Builds a store: two credentials under the OLD key (one v2, one legacy), one BYO key, unrelated settings. */
function seed() {
  setKeys(OLD_KEY);
  const v2Old = crypto.encryptAs("v2", "azure-sp-secret-fixture");
  // A legacy (pre-keyring) value: iv:tag:ct with no AAD, built like the old lib/crypto.ts did.
  const legacy = legacyEncrypt(OLD_KEY, "aws-secret-fixture");
  // A pre-cutover BYO value under the cloud keyring, in the legacy form Phase 1 wrote.
  const byo = crypto.encryptAs("legacy", "sk-byo-fixture");
  const creds: CredRow[] = [
    { id: "c1", spSecretEnc: v2Old, awsSecretEnc: null, updatedAt: T0 },
    { id: "c2", spSecretEnc: null, awsSecretEnc: legacy, updatedAt: T0 },
    { id: "c3", spSecretEnc: null, awsSecretEnc: null, updatedAt: T0 },
  ];
  const settings: SettingRow[] = [
    { key: "ai.byo.anthropic.apiKey", value: byo, updatedAt: T0 },
    { key: "ai.byo.anthropic.keyHint", value: "ture", updatedAt: T0 },
    { key: "ai.activeEngine", value: "anthropic", updatedAt: T0 },
    { key: "ai.byo.openai.apiKey", value: "", updatedAt: T0 },
  ];
  return { creds, settings };
}

function legacyEncrypt(keyB64: string, plaintext: string): string {
  const iv = randomBytes(12);
  const c = createCipheriv("aes-256-gcm", Buffer.from(keyB64, "base64"), iv);
  const ct = Buffer.concat([c.update(plaintext, "utf8"), c.final()]);
  return [iv, c.getAuthTag(), ct].map((b) => b.toString("base64")).join(":");
}

describe("credential re-encrypt job", () => {
  beforeEach(() => vi.unstubAllEnvs());
  afterEach(() => vi.unstubAllEnvs());

  it("dry run counts stale values, proves they decrypt, and writes nothing", async () => {
    const { creds, settings } = seed();
    const before = JSON.stringify({ creds, settings });
    setKeys(NEW_KEY, OLD_KEY);
    const db = fakeDb(creds, settings);
    const report = await reencryptStoredCredentials(db as unknown as ReencryptDb, cipher, { apply: false });
    expect(report.mode).toBe("dry-run");
    expect(report.fields.map((f) => [f.label, f.scanned, f.stale, f.rewritten, f.empty])).toEqual([
      ["CloudCredential.spSecretEnc", 1, 1, 0, 0],
      ["CloudCredential.awsSecretEnc", 1, 1, 0, 0],
      ["AppSetting ai.byo.<provider>.apiKey", 2, 1, 0, 1],
    ]);
    expect(db.cloudCredential.updateMany).not.toHaveBeenCalled();
    expect(db.appSetting.updateMany).not.toHaveBeenCalled();
    expect(JSON.stringify({ creds, settings })).toBe(before);
    expect(reportExitCode(report)).toBe(0);
  });

  it("apply rewrites under the current key, keeps updatedAt, and is idempotent", async () => {
    const { creds, settings } = seed();
    setKeys(NEW_KEY, OLD_KEY);
    const db = fakeDb(creds, settings);
    const report = await reencryptStoredCredentials(db as unknown as ReencryptDb, cipher, { apply: true });
    expect(report.fields.map((f) => f.rewritten)).toEqual([1, 1, 1]);
    expect(reportExitCode(report)).toBe(0);

    // Phase 2: every value is now v2 under the new key id, and the old key can be dropped.
    setKeys(NEW_KEY);
    for (const value of [creds[0].spSecretEnc!, creds[1].awsSecretEnc!, settings[0].value]) {
      expect(value.split(":").slice(0, 2)).toEqual(["v2", crypto.currentKeyId()]);
      expect(crypto.needsReencryption(value)).toBe(false);
    }
    expect(crypto.decrypt(creds[0].spSecretEnc!)).toBe("azure-sp-secret-fixture");
    expect(crypto.decrypt(creds[1].awsSecretEnc!)).toBe("aws-secret-fixture");
    expect(crypto.decrypt(settings[0].value)).toBe("sk-byo-fixture");
    expect(creds[0].updatedAt).toBe(T0);
    expect(settings.find((s) => s.key === "ai.byo.anthropic.keyHint")!.value).toBe("ture");

    const again = await reencryptStoredCredentials(db as unknown as ReencryptDb, cipher, { apply: true });
    expect(again.fields.map((f) => [f.current, f.stale, f.rewritten])).toEqual([[1, 0, 0], [1, 0, 0], [1, 0, 0]]);
  });

  it("does not clobber a concurrent write (optimistic guard → conflict)", async () => {
    const { creds, settings } = seed();
    setKeys(NEW_KEY, OLD_KEY);
    const concurrent = crypto.encrypt("rotated-by-admin");
    let first = true;
    const db = fakeDb(creds, settings, {
      onWrite: () => {
        // An admin saves a new secret between the job's read and its write.
        if (first) creds[0].spSecretEnc = concurrent;
        first = false;
      },
    });
    const report = await reencryptStoredCredentials(db as unknown as ReencryptDb, cipher, { apply: true });
    expect(report.fields[0].conflicts).toBe(1);
    expect(creds[0].spSecretEnc).toBe(concurrent);
    expect(reportExitCode(report)).toBe(1);
  });

  it("guards updatedAt: a concurrent save that leaves this ciphertext alone is still a conflict", async () => {
    const { creds, settings } = seed();
    setKeys(NEW_KEY, OLD_KEY);
    const T1 = new Date("2026-06-01T00:00:00Z");
    const otherSecret = crypto.encrypt("aws-secret-saved-by-admin");
    let writes = 0;
    const db = fakeDb(creds, settings, {
      onWrite: () => {
        writes += 1;
        // Between the job's read and its write of c1.spSecretEnc, an admin saves
        // the row's OTHER secret (the app bumps updatedAt); spSecretEnc is unchanged.
        if (writes === 1) Object.assign(creds[0], { awsSecretEnc: otherSecret, updatedAt: T1 });
        // Between the read and the write of the BYO key, its row is saved with the
        // same value (only updatedAt moves).
        if (writes === 3) settings[0].updatedAt = T1;
      },
    });
    const spBefore = creds[0].spSecretEnc;
    const byoBefore = settings[0].value;
    const report = await reencryptStoredCredentials(db as unknown as ReencryptDb, cipher, { apply: true });
    expect(report.fields.map((f) => [f.rewritten, f.conflicts])).toEqual([[0, 1], [1, 0], [0, 1]]);
    // Nothing was written over the newer save: its updatedAt and values stand.
    expect(creds[0]).toMatchObject({ spSecretEnc: spBefore, awsSecretEnc: otherSecret, updatedAt: T1 });
    expect(settings[0]).toMatchObject({ value: byoBefore, updatedAt: T1 });
    expect(db.cloudCredential.updateMany.mock.calls[0][0].where).toMatchObject({ updatedAt: T0 });
    // Every write (all three fields) guards on, and preserves, the updatedAt it read.
    const calls = [...db.cloudCredential.updateMany.mock.calls, ...db.appSetting.updateMany.mock.calls];
    expect(calls).toHaveLength(3);
    for (const [args] of calls) {
      expect(args.where.updatedAt).toBeInstanceOf(Date);
      expect(args.data.updatedAt).toEqual(args.where.updatedAt);
    }
    expect(reportExitCode(report)).toBe(1);

    // The documented response to a conflict — re-run — converges.
    const again = await reencryptStoredCredentials(db as unknown as ReencryptDb, cipher, { apply: true });
    expect(again.fields.map((f) => f.conflicts)).toEqual([0, 0, 0]);
    expect(creds[0].updatedAt).toBe(T1);
    expect(reportExitCode(again)).toBe(0);
  });

  it("decrypt-verifies current-key v2 values: a corrupted tag is failed, not current", async () => {
    setKeys(NEW_KEY);
    const good = crypto.encryptAs("v2", "current-v2-fixture");
    // v2:<kid>:<iv>:<tag>:<ct> — flip one bit of the tag; the kid still names the current key.
    const parts = good.split(":");
    const tag = Buffer.from(parts[3], "base64");
    tag[0] ^= 0x01;
    const corrupted = [...parts.slice(0, 3), tag.toString("base64"), parts[4]].join(":");
    expect(crypto.needsReencryption(corrupted)).toBe(false); // classified by kid alone
    const creds: CredRow[] = [
      { id: "a", spSecretEnc: good, awsSecretEnc: null, updatedAt: T0 },
      { id: "b", spSecretEnc: corrupted, awsSecretEnc: null, updatedAt: T0 },
    ];
    for (const apply of [false, true]) {
      const db = fakeDb(creds, []);
      const report = await reencryptStoredCredentials(db as unknown as ReencryptDb, cipher, { apply });
      expect(report.fields[0]).toMatchObject({ scanned: 2, current: 1, stale: 0, failed: 1, rewritten: 0 });
      expect(report.failures).toEqual({ "Ciphertext is tampered or the key is wrong": 1 });
      expect(reportExitCode(report)).toBe(1);
      expect(db.cloudCredential.updateMany).not.toHaveBeenCalled();
    }
    expect(creds[1].spSecretEnc).toBe(corrupted);
  });

  it("counts undecryptable values as failures without printing any value", async () => {
    const { creds, settings } = seed();
    setKeys(NEW_KEY); // OLD_KEY missing from the keyring
    const db = fakeDb(creds, settings);
    const report = await reencryptStoredCredentials(db as unknown as ReencryptDb, cipher, { apply: true });
    expect(report.fields.map((f) => f.failed)).toEqual([1, 1, 1]);
    expect(db.cloudCredential.updateMany).not.toHaveBeenCalled();
    expect(reportExitCode(report)).toBe(1);
    const text = formatReport(report);
    for (const secret of [creds[0].spSecretEnc!, creds[1].awsSecretEnc!, settings[0].value, "azure-sp-secret-fixture", OLD_KEY, NEW_KEY]) {
      expect(text).not.toContain(secret);
    }
    expect(text).toContain("is not in the keyring");
    expect(text).toContain("Ciphertext is tampered or the key is wrong");
  });

  it("refuses to start on a malformed keyring before reading any row", async () => {
    const { creds, settings } = seed();
    setKeys(NEW_KEY, `${OLD_KEY},`);
    const db = fakeDb(creds, settings);
    await expect(
      reencryptStoredCredentials(db as unknown as ReencryptDb, cipher, { apply: true }),
    ).rejects.toThrow("CREDENTIAL_ENCRYPTION_KEYS_PREVIOUS entry 2 is empty");
    expect(db.cloudCredential.findMany).not.toHaveBeenCalled();
  });

  it("Phase 2: converts current-key legacy values to v2 and leaves current-key v2 untouched", async () => {
    setKeys(NEW_KEY);
    const currentLegacy = crypto.encryptAs("legacy", "already-current");
    const currentV2 = crypto.encrypt("already-current-v2");
    setKeys(OLD_KEY);
    const previousLegacy = crypto.encryptAs("legacy", "under-previous-key");
    const creds: CredRow[] = [
      { id: "a", spSecretEnc: currentLegacy, awsSecretEnc: null, updatedAt: T0 },
      { id: "b", spSecretEnc: currentV2, awsSecretEnc: null, updatedAt: T0 },
      { id: "c", spSecretEnc: previousLegacy, awsSecretEnc: null, updatedAt: T0 },
    ];
    setKeys(NEW_KEY, OLD_KEY);
    const db = fakeDb(creds, []);
    const report = await reencryptStoredCredentials(db as unknown as ReencryptDb, cipher, { apply: true });
    expect(report.fields[0]).toMatchObject({ scanned: 3, current: 1, stale: 2, rewritten: 2 });
    expect(creds[1].spSecretEnc).toBe(currentV2);
    for (const [row, plaintext] of [[creds[0], "already-current"], [creds[2], "under-previous-key"]] as const) {
      expect(row.spSecretEnc!.split(":").slice(0, 2)).toEqual(["v2", crypto.currentKeyId()]);
      expect(crypto.decrypt(row.spSecretEnc!)).toBe(plaintext);
    }
    expect(db.cloudCredential.updateMany).toHaveBeenCalledTimes(2);
  });

  it("pages through rows by keyset", async () => {
    setKeys(OLD_KEY);
    const creds: CredRow[] = Array.from({ length: 5 }, (_, i) => ({
      id: `c${i}`, spSecretEnc: crypto.encrypt(`s${i}`), awsSecretEnc: null, updatedAt: T0,
    }));
    setKeys(NEW_KEY, OLD_KEY);
    const db = fakeDb(creds, []);
    const report = await reencryptStoredCredentials(db as unknown as ReencryptDb, cipher, { apply: true, batchSize: 2 });
    expect(report.fields[0]).toMatchObject({ scanned: 5, rewritten: 5 });
    setKeys(NEW_KEY);
    creds.forEach((c, i) => expect(crypto.decrypt(c.spSecretEnc!)).toBe(`s${i}`));
    // A key nobody configured cannot open what the job wrote.
    setKeys(STRANGER_KEY);
    expect(() => crypto.decrypt(creds[0].spSecretEnc!)).toThrow("is not in the keyring");
  });

  it("keeps scanning when the last row of a batch is deleted between batches", async () => {
    setKeys(OLD_KEY);
    const creds: CredRow[] = Array.from({ length: 5 }, (_, i) => ({
      id: `c${i}`, spSecretEnc: crypto.encrypt(`s${i}`), awsSecretEnc: null, updatedAt: T0,
    }));
    const original = creds.map((c) => c.spSecretEnc);
    setKeys(NEW_KEY, OLD_KEY);
    const db = fakeDb(creds, [], {
      // Batch 1 is c0,c1. Delete c1 (the last row read) before batch 2 is read.
      beforeFind: (call) => {
        if (call === 2) creds.splice(creds.findIndex((c) => c.id === "c1"), 1);
      },
    });
    const report = await reencryptStoredCredentials(db as unknown as ReencryptDb, cipher, { apply: true, batchSize: 2 });
    expect(report.fields[0]).toMatchObject({ scanned: 5, rewritten: 5, conflicts: 0 });
    for (const id of ["c2", "c3", "c4"]) {
      const row = creds.find((c) => c.id === id)!;
      expect(row.spSecretEnc).not.toBe(original[Number(id.slice(1))]);
      expect(crypto.needsReencryption(row.spSecretEnc!)).toBe(false);
    }
    expect(reportExitCode(report)).toBe(0);
  });

  it("keeps default rotation cloud-only and guards BYO cutover writes", () => {
    expect(parseArgs([])).toEqual({ scope: "cloud", apply: false });
    expect(parseArgs(["--apply"])).toEqual({ scope: "cloud", apply: true });
    expect(parseArgs(["--byo", "--apply"])).toEqual({ scope: "byo", apply: true });
    expect(parseArgs(["--migrate-byo"])).toEqual({ scope: "migrate-byo", apply: false });
    expect(parseArgs(["--migrate-byo", "--apply"])).toHaveProperty("error");
    expect(parseArgs(["--apply", "--quiesced"])).toHaveProperty("error");
    expect(parseArgs(["--byo", "--migrate-byo", "--quiesced"])).toHaveProperty("error");
    expect(parseArgs(["--migrate-byo", "--quiesced", "--apply"]))
      .toEqual({ scope: "migrate-byo", apply: true });
    expect(parseArgs(["--verify"])).toEqual({ scope: "verify-byo", apply: false });
    expect(parseArgs(["--check-keyrings"])).toEqual({ scope: "check-keyrings", apply: false });
    for (const flags of [["--verify", "--apply"], ["--verify", "--migrate-byo"], ["--check-keyrings", "--apply"]]) {
      expect(parseArgs(flags)).toHaveProperty("error");
    }
    expect(parseArgs(["--help"])).toEqual({ help: true });
    const refused = parseArgs(["--key=s3cr3t-pasted"]);
    expect("error" in refused && refused.error).not.toContain("s3cr3t");
  });

  it("checks cross-ring overlap without a database and prints no key material", () => {
    const script = join(__dirname, "../scripts/reencrypt-credentials.mjs");
    const env = { ...process.env };
    delete env.DATABASE_URL;
    const check = (prev: string) => spawnSync(process.execPath, [script, "--check-keyrings"], {
      encoding: "utf8",
      env: {
        ...env,
        CREDENTIAL_ENCRYPTION_KEY: OLD_KEY,
        CREDENTIAL_ENCRYPTION_KEYS_PREVIOUS: NEW_KEY,
        CNA_BYO_KEY_ENCRYPTION_KEY: STRANGER_KEY,
        CNA_BYO_KEY_ENCRYPTION_KEYS_PREVIOUS: prev,
      },
    });
    const clean = check("");
    expect(clean.status).toBe(0);
    expect(clean.stdout).toContain("keyrings are valid and disjoint");
    const overlap = check(NEW_KEY);
    expect(overlap.status).toBe(2);
    expect(overlap.stderr).toContain("must not overlap");
    for (const key of [OLD_KEY, NEW_KEY, STRANGER_KEY]) {
      expect(clean.stdout + clean.stderr + overlap.stdout + overlap.stderr).not.toContain(key);
    }
  });
});

describe("re-encryption keeps a valid BYO data-egress acknowledgement (CORE #179, PR #305 review)", () => {
  beforeEach(() => vi.unstubAllEnvs());
  afterEach(() => vi.unstubAllEnvs());

  const PROVIDERS: ByoProvider[] = ["anthropic", "openai"];
  const blobsOf = (settings: SettingRow[]) => new Map(settings.map((r) => [r.key, r.value]));
  const ackRow = (settings: SettingRow[], credentialVersion: string): SettingRow => ({
    key: BYO_DATA_EGRESS_ACK_KEY,
    value: JSON.stringify({
      actorId: "admin-1",
      actorEmail: "admin@example.test",
      acknowledgedAt: "2026-02-01T00:00:00.000Z",
      providers: PROVIDERS,
      credentialVersion,
    }),
    updatedAt: T0,
  });
  const ackOf = (settings: SettingRow[]) =>
    JSON.parse(settings.find((r) => r.key === BYO_DATA_EGRESS_ACK_KEY)!.value) as Record<string, unknown>;

  it("cuts over only BYO rows, preserves epoch and consent, and reruns cleanly", async () => {
    const { creds, settings } = seed();
    const legacy = settings[0].value;
    const v2 = crypto.encryptAs("v2", "second-byo-fixture");
    settings.find((r) => r.key === "ai.byo.openai.apiKey")!.value = v2;
    const ack = ackRow(settings, byoCredentialVersion(PROVIDERS, blobsOf(settings)));
    ack.value = JSON.stringify({ ...JSON.parse(ack.value), configEpoch: "epoch-fixture" });
    const epoch = { key: "ai.byo.configEpoch", value: '{"epoch":"epoch-fixture"}', updatedAt: T0 };
    settings.push(ack, epoch);
    const db = fakeDb(creds, settings);
    vi.stubEnv("CNA_BYO_KEY_ENCRYPTION_KEY", STRANGER_KEY);
    vi.stubEnv("CNA_BYO_KEY_ENCRYPTION_KEYS_PREVIOUS", "");
    setKeys(NEW_KEY, OLD_KEY);
    const fields = ENCRYPTED_FIELDS.filter((field) => field.domain === "byo");
    const run = (apply: boolean, selected = crypto.createByoMigrationCipher()) =>
      reencryptStoredCredentials(db as unknown as ReencryptDb, selected, { apply, fields });

    // Neither runtime nor ordinary BYO rotation falls back, even when both
    // cloud keys are present. Only the cutover can open both old formats.
    expect((await run(false, crypto.byoCipher)).fields[0]).toMatchObject({ failed: 2 });
    expect((await run(false)).fields[0]).toMatchObject({ stale: 2, failed: 0, rewritten: 0 });
    expect(settings[0].value).toBe(legacy);
    expect((await run(true)).fields[0]).toMatchObject({ rewritten: 2, failed: 0, conflicts: 0 });
    expect(db.$executeRaw.mock.calls[0]?.[0].join("?")).toContain("pg_advisory_xact_lock");
    expect(db.$executeRaw.mock.calls[0]?.slice(1)).toEqual(["cna.app-setting", "ai.byo.configEpoch"]);
    expect(db.$executeRaw.mock.invocationCallOrder[0]).toBeLessThan(db.appSetting.updateMany.mock.invocationCallOrder[0]);
    expect((await run(true)).fields[0]).toMatchObject({ current: 2, stale: 0, rewritten: 0 });
    expect(db.cloudCredential.findMany).not.toHaveBeenCalled();
    expect(db.cloudCredential.updateMany).not.toHaveBeenCalled();
    expect(() => crypto.decrypt(settings[0].value)).toThrow();
    expect(epoch).toEqual({ key: "ai.byo.configEpoch", value: '{"epoch":"epoch-fixture"}', updatedAt: T0 });
    expect(ackOf(settings)).toMatchObject({
      credentialVersion: byoCredentialVersion(PROVIDERS, blobsOf(settings)),
      configEpoch: "epoch-fixture",
    });
    vi.stubEnv("CREDENTIAL_ENCRYPTION_KEY", undefined);
    vi.stubEnv("CREDENTIAL_ENCRYPTION_KEYS_PREVIOUS", undefined);
    expect((await run(false, crypto.byoCipher)).fields[0]).toMatchObject({ current: 2, stale: 0, failed: 0 });
    expect(crypto.byoCipher.decrypt(settings[0].value)).toBe("sk-byo-fixture");
    expect(crypto.byoCipher.decrypt(settings.find((r) => r.key === "ai.byo.openai.apiKey")!.value))
      .toBe("second-byo-fixture");
  });

  it("rejects any source/destination overlap, including decrypt-only keys", () => {
    setKeys(NEW_KEY, OLD_KEY);
    vi.stubEnv("CNA_BYO_KEY_ENCRYPTION_KEY", STRANGER_KEY);
    vi.stubEnv("CNA_BYO_KEY_ENCRYPTION_KEYS_PREVIOUS", OLD_KEY);
    expect(() => crypto.createByoMigrationCipher()).toThrow("Cloud and BYO keyrings must not overlap");
  });

  it("verification refuses stale or unreadable BYO rows without writing", async () => {
    vi.stubEnv("CNA_BYO_KEY_ENCRYPTION_KEY", OLD_KEY);
    vi.stubEnv("CNA_BYO_KEY_ENCRYPTION_KEYS_PREVIOUS", "");
    const { creds, settings } = seed();
    settings[0].value = crypto.byoCipher.encrypt("verify-fixture");
    const fields = ENCRYPTED_FIELDS.filter((field) => field.domain === "byo");
    const db = fakeDb(creds, settings);
    const verify = () => reencryptStoredCredentials(db as unknown as ReencryptDb, crypto.byoCipher, {
      apply: false, verify: true, fields,
    });
    const clean = await verify();
    expect(clean.mode).toBe("verify");
    expect(reportExitCode(clean)).toBe(0);
    expect(reportExitCode({ ...clean, fields: [{ ...clean.fields[0], conflicts: 1 }] })).toBe(1);
    vi.stubEnv("CNA_BYO_KEY_ENCRYPTION_KEY", NEW_KEY);
    vi.stubEnv("CNA_BYO_KEY_ENCRYPTION_KEYS_PREVIOUS", OLD_KEY);
    const stale = await verify();
    expect(stale.fields[0]).toMatchObject({ stale: 1, failed: 0 });
    expect(reportExitCode(stale)).toBe(1);
    vi.stubEnv("CNA_BYO_KEY_ENCRYPTION_KEYS_PREVIOUS", "");
    const unreadable = await verify();
    expect(unreadable.fields[0]).toMatchObject({ failed: 1 });
    expect(reportExitCode(unreadable)).toBe(1);
    expect(db.$transaction).not.toHaveBeenCalled();
    expect(db.cloudCredential.findMany).not.toHaveBeenCalled();
  });

  it("uses the same ack key and credential version as the web tier", () => {
    expect(BYO_DATA_EGRESS_ACK_SETTING_KEY).toBe(BYO_DATA_EGRESS_ACK_KEY);
    const blobs = new Map([
      ["ai.byo.openai.apiKey", " openai-ciphertext "],
      ["ai.byo.anthropic.apiKey", "anthropic-ciphertext"],
    ]);
    for (const providers of [["anthropic"], ["openai", "anthropic"], ["anthropic", "openai", "anthropic"]] as ByoProvider[][]) {
      expect(ackCredentialVersion(providers, blobs)).toBe(byoCredentialVersion(providers, blobs));
    }
    expect(ackCredentialVersion(PROVIDERS, new Map())).toBe(byoCredentialVersion(PROVIDERS, new Map()));
  });

  it("rebinds a valid ack to the rewritten key blob in the same transaction", async () => {
    const { creds, settings } = seed();
    settings.push(ackRow(settings, byoCredentialVersion(PROVIDERS, blobsOf(settings))));
    const ackBefore = ackOf(settings);
    setKeys(NEW_KEY, OLD_KEY);
    const db = fakeDb(creds, settings);

    const report = await reencryptStoredCredentials(db as unknown as ReencryptDb, cipher, { apply: true });

    expect(report.fields[2]).toMatchObject({ rewritten: 1, conflicts: 0 });
    expect(reportExitCode(report)).toBe(0);
    const ackAfter = ackOf(settings);
    // Valid for the rewritten blobs, so every reader still accepts it…
    expect(ackAfter.credentialVersion).toBe(byoCredentialVersion(PROVIDERS, blobsOf(settings)));
    expect(ackAfter.credentialVersion).not.toBe(ackBefore.credentialVersion);
    // …and nothing else about the consent changed.
    expect({ ...ackAfter, credentialVersion: null }).toEqual({ ...ackBefore, credentialVersion: null });
    expect(settings.find((r) => r.key === BYO_DATA_EGRESS_ACK_KEY)!.updatedAt).toBe(T0);
    expect(db.$transaction).toHaveBeenCalledTimes(1);
  });

  it("rebinds without touching the ack's configuration epoch (CORE #318)", async () => {
    const { creds, settings } = seed();
    const ack = ackRow(settings, byoCredentialVersion(PROVIDERS, blobsOf(settings)));
    ack.value = JSON.stringify({ ...JSON.parse(ack.value), configEpoch: "epoch-token-1" });
    settings.push(ack);
    const ackBefore = ackOf(settings);
    setKeys(NEW_KEY, OLD_KEY);
    const db = fakeDb(creds, settings);

    const report = await reencryptStoredCredentials(db as unknown as ReencryptDb, cipher, { apply: true });

    expect(report.fields[2]).toMatchObject({ rewritten: 1, conflicts: 0 });
    const ackAfter = ackOf(settings);
    expect(ackAfter.credentialVersion).not.toBe(ackBefore.credentialVersion);
    expect(ackAfter.configEpoch).toBe("epoch-token-1");
    expect({ ...ackAfter, credentialVersion: null }).toEqual({ ...ackBefore, credentialVersion: null });
  });

  it("leaves a stale ack stale", async () => {
    const { creds, settings } = seed();
    settings.push(ackRow(settings, byoCredentialVersion(PROVIDERS, new Map([["ai.byo.anthropic.apiKey", "older-blob"]]))));
    const staleValue = settings.at(-1)!.value;
    setKeys(NEW_KEY, OLD_KEY);
    const db = fakeDb(creds, settings);

    const report = await reencryptStoredCredentials(db as unknown as ReencryptDb, cipher, { apply: true });

    expect(report.fields[2]).toMatchObject({ rewritten: 1, conflicts: 0 });
    expect(settings.find((r) => r.key === BYO_DATA_EGRESS_ACK_KEY)!.value).toBe(staleValue);
    expect(ackOf(settings).credentialVersion).not.toBe(byoCredentialVersion(PROVIDERS, blobsOf(settings)));
  });

  it("an ack changed during the rewrite rolls the key rewrite back as a conflict", async () => {
    const { creds, settings } = seed();
    settings.push(ackRow(settings, byoCredentialVersion(PROVIDERS, blobsOf(settings))));
    const keyBefore = settings[0].value;
    const T1 = new Date("2026-06-01T00:00:00Z");
    let writes = 0;
    const db = fakeDb(creds, settings, {
      onWrite: () => {
        writes += 1;
        // Writes 1-2 are the cloud credentials, 3 the BYO key, 4 the ack rebind:
        // an admin re-records the ack between the job's ack read and its write.
        if (writes === 4) settings.find((r) => r.key === BYO_DATA_EGRESS_ACK_KEY)!.updatedAt = T1;
      },
    });
    setKeys(NEW_KEY, OLD_KEY);

    const report = await reencryptStoredCredentials(db as unknown as ReencryptDb, cipher, { apply: true });

    expect(report.fields[2]).toMatchObject({ rewritten: 0, conflicts: 1 });
    expect(reportExitCode(report)).toBe(1);
    // Rolled back: the key keeps its old blob, so the admin's ack is untouched and still valid.
    expect(settings[0].value).toBe(keyBefore);
    expect(settings.find((r) => r.key === BYO_DATA_EGRESS_ACK_KEY)!.updatedAt).toBe(T1);
    expect(ackOf(settings).credentialVersion).toBe(byoCredentialVersion(PROVIDERS, blobsOf(settings)));

    // Re-running, as documented for a conflict, converges with the ack still valid.
    const again = await reencryptStoredCredentials(db as unknown as ReencryptDb, cipher, { apply: true });
    expect(again.fields[2]).toMatchObject({ rewritten: 1, conflicts: 0 });
    expect(ackOf(settings).credentialVersion).toBe(byoCredentialVersion(PROVIDERS, blobsOf(settings)));
  });

  it("keeps the ack valid when two BYO keys are rewritten in one run", async () => {
    const { creds, settings } = seed();
    settings.find((r) => r.key === "ai.byo.openai.apiKey")!.value = crypto.encrypt("sk-openai-fixture");
    settings.push(ackRow(settings, byoCredentialVersion(PROVIDERS, blobsOf(settings))));
    const ackBefore = ackOf(settings);
    setKeys(NEW_KEY, OLD_KEY);
    const db = fakeDb(creds, settings);

    const report = await reencryptStoredCredentials(db as unknown as ReencryptDb, cipher, { apply: true });

    expect(report.fields[2]).toMatchObject({ rewritten: 2, conflicts: 0 });
    expect(db.$transaction).toHaveBeenCalledTimes(2);
    // Bound to both rewritten blobs: the second rebind saw the first one's write.
    expect(ackOf(settings).credentialVersion).toBe(byoCredentialVersion(PROVIDERS, blobsOf(settings)));
    expect({ ...ackOf(settings), credentialVersion: null }).toEqual({ ...ackBefore, credentialVersion: null });
  });

  it("leaves an ack that does not cover the rewritten provider untouched", async () => {
    const { creds, settings } = seed();
    const openaiOnly: ByoProvider[] = ["openai"];
    const ack = ackRow(settings, byoCredentialVersion(openaiOnly, blobsOf(settings)));
    ack.value = JSON.stringify({ ...JSON.parse(ack.value), providers: openaiOnly });
    settings.push(ack);
    const ackValue = ack.value;
    setKeys(NEW_KEY, OLD_KEY);
    const db = fakeDb(creds, settings);

    const report = await reencryptStoredCredentials(db as unknown as ReencryptDb, cipher, { apply: true });

    expect(report.fields[2]).toMatchObject({ rewritten: 1, conflicts: 0 });
    expect(settings.find((r) => r.key === BYO_DATA_EGRESS_ACK_KEY)!.value).toBe(ackValue);
    // Still valid: the openai blob it is bound to was not rewritten.
    expect(ackOf(settings).credentialVersion).toBe(byoCredentialVersion(openaiOnly, blobsOf(settings)));
  });

  it.each(["not json", "null", "[]", "42"])("leaves an invalid ack (%s) untouched and still rewrites the key", async (value) => {
    const { creds, settings } = seed();
    settings.push({ key: BYO_DATA_EGRESS_ACK_KEY, value, updatedAt: T0 });
    const keyBefore = settings[0].value;
    setKeys(NEW_KEY, OLD_KEY);
    const db = fakeDb(creds, settings);

    const report = await reencryptStoredCredentials(db as unknown as ReencryptDb, cipher, { apply: true });

    expect(report.fields[2]).toMatchObject({ rewritten: 1, conflicts: 0 });
    expect(settings[0].value).not.toBe(keyBefore);
    expect(settings.find((r) => r.key === BYO_DATA_EGRESS_ACK_KEY)).toEqual({
      key: BYO_DATA_EGRESS_ACK_KEY,
      value,
      updatedAt: T0,
    });
  });

  it("a dry run opens no transaction and leaves the ack alone", async () => {
    const { creds, settings } = seed();
    settings.push(ackRow(settings, byoCredentialVersion(PROVIDERS, blobsOf(settings))));
    const before = JSON.stringify(settings);
    setKeys(NEW_KEY, OLD_KEY);
    const db = fakeDb(creds, settings);

    const report = await reencryptStoredCredentials(db as unknown as ReencryptDb, cipher, { apply: false });

    expect(report.fields[2]).toMatchObject({ stale: 1, rewritten: 0 });
    expect(db.$transaction).not.toHaveBeenCalled();
    expect(db.appSetting.updateMany).not.toHaveBeenCalled();
    expect(JSON.stringify(settings)).toBe(before);
  });
});

describe("ENCRYPTED_FIELDS covers every encrypted store", () => {
  const webRoot = join(__dirname, "..");

  it("lists every *Enc column in prisma/schema.prisma", () => {
    const schema = readFileSync(join(webRoot, "prisma", "schema.prisma"), "utf8");
    const columns: string[] = [];
    let model = "";
    for (const line of schema.split("\n")) {
      const m = line.match(/^model\s+(\w+)/);
      if (m) model = m[1];
      const c = line.match(/^\s+(\w+Enc)\s/);
      if (c) columns.push(`${model}.${c[1]}`);
    }
    expect(columns.length).toBeGreaterThan(0);
    const labels = ENCRYPTED_FIELDS.map((f) => f.label);
    for (const column of columns) expect(labels).toContain(column);
  });

  it("matches the AppSetting key of every BYO provider", async () => {
    const { byoSettingKey } = await import("./ai-byo-credentials");
    for (const provider of BYO_ENGINES) {
      const key = byoSettingKey(provider, "apiKey");
      expect(key.startsWith(BYO_CREDENTIAL_SETTING_PREFIX) && key.endsWith(BYO_CREDENTIAL_SETTING_SUFFIX)).toBe(true);
      for (const other of ["keyHint", "model"] as const) {
        expect(byoSettingKey(provider, other).endsWith(BYO_CREDENTIAL_SETTING_SUFFIX)).toBe(false);
      }
    }
  });

  it("knows every module that can call encrypt()", () => {
    // A new encrypt() caller means a new encrypted store; add it to
    // ENCRYPTED_FIELDS and to this list together. Every importer is listed,
    // readers included, so any new import forces that review. Matched broadly on purpose:
    // any import/require/dynamic import of a specifier ending in /crypto or
    // /crypto.ts (named, aliased, namespace or default), in .ts/.tsx/.mjs/.js
    // sources, so a re-export or `import * as c` cannot hide a caller.
    const known = new Set([
      "app/(dashboard)/engagements/[id]/cloud-credentials/actions.ts",
      "lib/ai-byo-credentials.ts",
      // Reader only (decrypt): no store of its own.
      "app/(dashboard)/engagements/[id]/discovery/actions.ts",
      // Keyring validation only (currentKeyId): no store of its own.
      "lib/credential-keyring-check.ts",
      // Only re-encrypts the stores in ENCRYPTED_FIELDS.
      "scripts/reencrypt-credentials.mjs",
    ]);
    // The Node built-in ("crypto" / "node:crypto") has no path separator, so it
    // does not match; lib/crypto.ts itself is the definition, not a caller.
    const importsCredentialCrypto =
      /(?:\bfrom\s*|\bimport\s*\(\s*|\brequire\s*\(\s*|^\s*import\s+)["'][^"']*\/crypto(?:\.ts)?["']/m;
    for (const sample of [
      'import { encrypt as seal } from "@/lib/crypto";',
      'import * as c from "../../lib/crypto.ts";',
      "const m = await import('../lib/crypto.ts');",
      'const { encrypt } = require("./crypto");',
      'export { encrypt } from "./crypto";',
    ])
      expect(importsCredentialCrypto.test(sample)).toBe(true);
    for (const sample of ['import { randomBytes } from "crypto";', 'import c from "node:crypto";'])
      expect(importsCredentialCrypto.test(sample)).toBe(false);
    const callers: string[] = [];
    const walk = (dir: string) => {
      for (const name of readdirSync(dir)) {
        if (name === "node_modules" || name === ".next") continue;
        const path = join(dir, name);
        if (statSync(path).isDirectory()) walk(path);
        else if (/\.(ts|tsx|mts|js|mjs|cjs)$/.test(name) && !/\.test\.[cm]?[tj]sx?$/.test(name)) {
          const rel = relative(webRoot, path).split("\\").join("/");
          if (rel === "lib/crypto.ts") continue;
          if (importsCredentialCrypto.test(readFileSync(path, "utf8"))) callers.push(rel);
        }
      }
    };
    walk(webRoot);
    expect(new Set(callers)).toEqual(known);
  });
});
