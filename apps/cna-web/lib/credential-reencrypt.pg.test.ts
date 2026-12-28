import { spawnSync } from "node:child_process";
import { randomBytes, randomUUID } from "node:crypto";
import { join } from "node:path";

import type { PrismaClient } from "@prisma/client";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it } from "vitest";

import type * as CryptoModule from "./crypto";
import type * as ReencryptModule from "./credential-reencrypt";
import { pgIntegrationTargetProblem } from "./pg-integration-target";

/**
 * CORE #309: the credential re-encrypt job (CORE #165) against a REAL
 * PostgreSQL.
 *
 * credential-reencrypt.test.ts drives the job against an in-memory fake, so
 * its Prisma filters, the `updatedAt` compare-and-swap guard and the explicit
 * `updatedAt` preservation (which overrides Prisma's `@updatedAt`) had never
 * run against Postgres. This file seeds real rows under an OLD key, runs the
 * job with the real lib/crypto.ts keyring, and asserts database state.
 *
 * Opt-in and guarded exactly like ai-byo-credentials.pg.test.ts: runs only with
 * CNA_PG_INTEGRATION=1 and a disposable loopback DATABASE_URL
 * (lib/pg-integration-target.ts). The `migrations` job of 300-test-codebase
 * runs it after `prisma/migrate.sh`. It deletes the engagement it creates and
 * every `ai.byo.*` AppSetting row, and it refuses to run if any other
 * CloudCredential row exists, because the job scans every row and a foreign
 * one would make the counts meaningless. Keys are random per test and never
 * stored.
 */

const PG_FLAG = process.env.CNA_PG_INTEGRATION === "1";
const PG_TARGET_PROBLEM = PG_FLAG ? pgIntegrationTargetProblem(process.env.DATABASE_URL) : null;
const PG_ENABLED = PG_FLAG && PG_TARGET_PROBLEM === null;

const ENV_KEYS = [
  "CREDENTIAL_ENCRYPTION_KEY",
  "CREDENTIAL_ENCRYPTION_KEYS_PREVIOUS",
  "CNA_BYO_KEY_ENCRYPTION_KEY",
  "CNA_BYO_KEY_ENCRYPTION_KEYS_PREVIOUS",
  "CNA_AI_MODE",
  "CNA_BYO_AI_PROVIDERS",
  "CNA_AI_CONFIG_EPOCH",
] as const;
const BYO_KEY = "ai.byo.anthropic.apiKey";
const SECOND_BYO_KEY = "ai.byo.openai.apiKey";
const LONG = 120_000;

type Row = Record<string, unknown>;

/**
 * Wraps `base` so the first `model.findMany` result holding a row `owns`
 * selects runs `save` before the caller sees it: a concurrent save landing
 * between the job's read and its guarded write.
 */
function saveOnFirstRead(
  base: PrismaClient,
  model: "cloudCredential" | "appSetting",
  owns: (row: Row) => boolean,
  save: () => Promise<unknown>,
): { db: PrismaClient; injected: () => boolean } {
  let injected = false;
  const db = new Proxy(base, {
    get(target, prop, receiver) {
      const value = Reflect.get(target, prop, receiver);
      if (prop !== model) return value;
      const delegate = value as { findMany: (args: unknown) => Promise<Row[]> };
      return new Proxy(delegate, {
        get: (m, p, r) =>
          p !== "findMany"
            ? Reflect.get(m, p, r)
            : async (args: unknown) => {
                const rows = await delegate.findMany(args);
                if (!injected && rows.some(owns)) {
                  injected = true;
                  await save();
                }
                return rows;
              },
      });
    },
  }) as PrismaClient;
  return { db, injected: () => injected };
}

describe.runIf(PG_FLAG && !PG_ENABLED)("credential re-encrypt (PostgreSQL) prerequisites", () => {
  it("CNA_PG_INTEGRATION=1 requires a disposable loopback DATABASE_URL", () => {
    expect.fail(`Refusing to run the destructive PostgreSQL tests: ${PG_TARGET_PROBLEM}`);
  });
});

describe.skipIf(!PG_ENABLED)("credential re-encrypt job against PostgreSQL (CORE #309)", () => {
  let cryptoLib: typeof CryptoModule;
  let reencrypt: typeof ReencryptModule;
  let prisma: PrismaClient;
  const savedEnv: Partial<Record<(typeof ENV_KEYS)[number], string | undefined>> = {};
  let engagementId: string;
  let oldKey: string;
  let newKey: string;

  // Plaintexts built at runtime: not real secrets and nothing for detect-secrets.
  const plain = {
    azure: `pg-test-azure-${randomUUID()}`,
    aws: `pg-test-aws-${randomUUID()}`,
    aws2: `pg-test-aws2-${randomUUID()}`,
    byo: `pg-test-byo-${randomUUID()}`,
  };

  function setKeyring(current: string, previous?: string): void {
    process.env.CREDENTIAL_ENCRYPTION_KEY = current;
    if (previous) process.env.CREDENTIAL_ENCRYPTION_KEYS_PREVIOUS = previous;
    else delete process.env.CREDENTIAL_ENCRYPTION_KEYS_PREVIOUS;
  }

  function realCipher(): ReencryptModule.CredentialCipher {
    return {
      currentKeyId: cryptoLib.currentKeyId,
      decrypt: cryptoLib.decrypt,
      encrypt: cryptoLib.encrypt,
      needsReencryption: cryptoLib.needsReencryption,
    };
  }

  async function cleanTables(): Promise<void> {
    if (engagementId) await prisma.engagement.deleteMany({ where: { id: engagementId } });
    await prisma.appSetting.deleteMany({ where: { key: { startsWith: "ai.byo." } } });
  }

  /** Seeds an Azure, an AWS and a second AWS credential plus a BYO key, all under the old key. */
  async function seedUnderOldKey() {
    setKeyring(oldKey);
    const azure = await prisma.cloudCredential.create({
      data: {
        engagementId,
        platform: "AZURE",
        label: "pg-azure",
        tenantId: "00000000-0000-0000-0000-000000000000",
        spClientId: "pg-client",
        spSecretEnc: cryptoLib.encrypt(plain.azure),
      },
      select: { id: true, updatedAt: true },
    });
    const aws = await prisma.cloudCredential.create({
      data: {
        engagementId,
        platform: "AWS",
        label: "pg-aws",
        awsAccessKeyId: "pg-access-key-id",
        awsSecretEnc: cryptoLib.encrypt(plain.aws),
      },
      select: { id: true, updatedAt: true },
    });
    const aws2 = await prisma.cloudCredential.create({
      data: {
        engagementId,
        platform: "AWS",
        label: "pg-aws-2",
        awsAccessKeyId: "pg-access-key-id-2",
        awsSecretEnc: cryptoLib.encrypt(plain.aws2),
      },
      select: { id: true, updatedAt: true },
    });
    const byo = await prisma.appSetting.create({
      data: { key: BYO_KEY, value: cryptoLib.encryptAs("legacy", plain.byo), updatedBy: "pg-test" },
      select: { updatedAt: true },
    });
    // Make the guard's timestamp distinguishable from any write made below.
    await new Promise((resolve) => setTimeout(resolve, 20));
    return { azure, aws, aws2, byo };
  }

  function field(report: ReencryptModule.ReencryptReport, label: string): ReencryptModule.FieldReport {
    const found = report.fields.find((f) => f.label.startsWith(label));
    expect(found, `report field ${label}`).toBeDefined();
    return found as ReencryptModule.FieldReport;
  }

  beforeAll(async () => {
    for (const key of ENV_KEYS) savedEnv[key] = process.env[key];
    cryptoLib = await import("./crypto");
    reencrypt = await import("./credential-reencrypt");
    prisma = (await import("./prisma")).prisma;
    await prisma.$connect();
  }, LONG);

  beforeEach(async () => {
    oldKey = randomBytes(32).toString("base64");
    newKey = randomBytes(32).toString("base64");
    await cleanTables();
    expect(
      await prisma.cloudCredential.count(),
      "the job scans every CloudCredential row; this test needs a database with none of its own",
    ).toBe(0);
    engagementId = (
      await prisma.engagement.create({
        data: { name: "pg-reencrypt", clientOrg: "pg-test" },
        select: { id: true },
      })
    ).id;
  });

  afterEach(async () => {
    await cleanTables();
    for (const key of ENV_KEYS) {
      if (savedEnv[key] === undefined) delete process.env[key];
      else process.env[key] = savedEnv[key];
    }
  });

  afterAll(async () => {
    if (!prisma) return;
    await prisma.$disconnect();
  }, LONG);

  it("serializes BYO cutover behind the epoch writer and verifies completion without the cloud ring", async () => {
    const { azure, byo } = await seedUnderOldKey();
    const providers = ["anthropic", "openai"];
    process.env.CNA_AI_MODE = "byo-api";
    process.env.CNA_BYO_AI_PROVIDERS = JSON.stringify(providers);
    delete process.env.CNA_AI_CONFIG_EPOCH;
    const { getByoDataEgressAck } = await import("./ai-byo-credentials");
    const ackKey = reencrypt.BYO_DATA_EGRESS_ACK_SETTING_KEY;
    const epochKey = reencrypt.BYO_CONFIG_EPOCH_KEY;
    const read = (key: string) => prisma.appSetting.findUniqueOrThrow({ where: { key } });
    const legacy = (await read(BYO_KEY)).value;
    const v2 = cryptoLib.encryptAs("v2", plain.byo);
    const epoch = randomUUID();
    const version = (first: string, second: string) =>
      reencrypt.ackCredentialVersion(providers, new Map([[BYO_KEY, first], [SECOND_BYO_KEY, second]]));
    const ack = {
      actorId: randomUUID(),
      actorEmail: null,
      acknowledgedAt: new Date().toISOString(),
      providers,
      credentialVersion: version(legacy, v2),
      configEpoch: epoch,
    };
    await prisma.appSetting.createMany({ data: [
      { key: SECOND_BYO_KEY, value: v2 },
      { key: epochKey, value: JSON.stringify({ epoch, providers, deployEpoch: null }) },
      { key: ackKey, value: JSON.stringify(ack) },
    ] });
    expect(await getByoDataEgressAck()).toEqual(ack);
    const cloudBefore = await prisma.cloudCredential.findUniqueOrThrow({ where: { id: azure.id } });
    const byoKey = randomBytes(32).toString("base64");
    process.env.CNA_BYO_KEY_ENCRYPTION_KEY = byoKey;
    delete process.env.CNA_BYO_KEY_ENCRYPTION_KEYS_PREVIOUS;
    setKeyring(newKey, oldKey);

    const verify = (current: string, previous = "") =>
      spawnSync(process.execPath, [join(__dirname, "../scripts/reencrypt-credentials.mjs"), "--verify"], {
        encoding: "utf8",
        timeout: 15_000,
        env: {
          ...process.env,
          CREDENTIAL_ENCRYPTION_KEY: "",
          CREDENTIAL_ENCRYPTION_KEYS_PREVIOUS: "",
          CNA_BYO_KEY_ENCRYPTION_KEY: current,
          CNA_BYO_KEY_ENCRYPTION_KEYS_PREVIOUS: previous,
        },
      });
    const before = verify(byoKey);
    expect(before.status, before.stderr).toBe(1);
    expect(before.stdout).toContain("failed=2");

    const epochWriterReady = Promise.withResolvers<void>();
    const nextEpoch = randomUUID();
    const fields = reencrypt.ENCRYPTED_FIELDS.filter((f) => f.domain === "byo");
    const run = () => reencrypt.reencryptStoredCredentials(
      prisma, cryptoLib.createByoMigrationCipher(), { fields, apply: true },
    );
    const [, applied] = await Promise.all([
      reencrypt.runByoCredentialTransaction(prisma, async (tx) => {
        const [{ pid }] = await tx.$queryRaw<Array<{ pid: number }>>`SELECT pg_backend_pid() AS pid`;
        epochWriterReady.resolve();
        // No row locks are held yet. The waiting cutover must be blocked on
        // the common advisory lock, not on a key or acknowledgement row.
        await expect.poll(async () => {
          const [{ waiting }] = await tx.$queryRaw<Array<{ waiting: boolean }>>`
            SELECT EXISTS (SELECT 1 FROM pg_locks
              WHERE locktype = 'advisory' AND NOT granted
                AND ${pid}::int = ANY(pg_blocking_pids(pid))) AS waiting`;
          return waiting;
        }, { timeout: 2_000 }).toBe(true);
        await tx.appSetting.update({ where: { key: epochKey }, data: {
          value: JSON.stringify({ epoch: nextEpoch, providers, deployEpoch: null }),
        } });
        await tx.appSetting.update({ where: { key: ackKey }, data: {
          value: JSON.stringify({ ...ack, configEpoch: nextEpoch }),
        } });
      }).catch((error: unknown) => {
        epochWriterReady.reject(error);
        throw error;
      }),
      epochWriterReady.promise.then(run),
    ]);

    expect(applied.fields[0]).toMatchObject({ rewritten: 2, failed: 0, conflicts: 0 });
    const [first, second, rebound, epochAfter] = await Promise.all(
      [BYO_KEY, SECOND_BYO_KEY, ackKey, epochKey].map(read),
    );
    expect(first.updatedAt).toEqual(byo.updatedAt);
    const expectedAck = {
      ...ack, credentialVersion: version(first.value, second.value), configEpoch: nextEpoch,
    };
    expect(JSON.parse(rebound.value)).toEqual(expectedAck);
    expect(await getByoDataEgressAck()).toEqual(expectedAck);
    expect(JSON.parse(epochAfter.value).epoch).toBe(nextEpoch);
    expect(await prisma.cloudCredential.findUniqueOrThrow({ where: { id: azure.id } })).toEqual(cloudBefore);
    expect((await run()).fields[0]).toMatchObject({ current: 2, stale: 0, rewritten: 0 });
    const complete = verify(byoKey);
    expect(complete.status, complete.stderr).toBe(0);
    expect(complete.stdout).toContain("current=2 stale=0");
    const stale = verify(randomBytes(32).toString("base64"), byoKey);
    expect(stale.status, stale.stderr).toBe(1);
    expect(stale.stdout).toContain("stale=2 rewritten=0");
    expect(await read(BYO_KEY)).toEqual(first);
  }, LONG);

  it(
    "--apply moves every value to the current key, keeps plaintext and updatedAt, and survives dropping the old key",
    async () => {
      const seeded = await seedUnderOldKey();
      const before = {
        azure: (await prisma.cloudCredential.findUniqueOrThrow({ where: { id: seeded.azure.id } })).spSecretEnc,
        aws: (await prisma.cloudCredential.findUniqueOrThrow({ where: { id: seeded.aws.id } })).awsSecretEnc,
      };

      setKeyring(newKey, oldKey);
      const dry = await reencrypt.reencryptStoredCredentials(prisma, realCipher(), { apply: false });
      expect(field(dry, "CloudCredential.spSecretEnc")).toMatchObject({ stale: 1, failed: 0, rewritten: 0 });
      expect(field(dry, "CloudCredential.awsSecretEnc")).toMatchObject({ stale: 2, failed: 0, rewritten: 0 });
      expect(field(dry, "AppSetting")).toMatchObject({ stale: 1, failed: 0, rewritten: 0 });
      // A dry run writes nothing.
      expect((await prisma.cloudCredential.findUniqueOrThrow({ where: { id: seeded.azure.id } })).spSecretEnc).toBe(
        before.azure,
      );

      // Batch size 1 exercises the keyset pagination over real rows.
      const applied = await reencrypt.reencryptStoredCredentials(prisma, realCipher(), { apply: true, batchSize: 1 });
      expect(reencrypt.reportExitCode(applied)).toBe(0);
      expect(field(applied, "CloudCredential.spSecretEnc")).toMatchObject({ rewritten: 1, conflicts: 0, failed: 0 });
      expect(field(applied, "CloudCredential.awsSecretEnc")).toMatchObject({ rewritten: 2, conflicts: 0, failed: 0 });
      expect(field(applied, "AppSetting")).toMatchObject({ rewritten: 1, conflicts: 0, failed: 0 });

      const azure = await prisma.cloudCredential.findUniqueOrThrow({ where: { id: seeded.azure.id } });
      const aws = await prisma.cloudCredential.findUniqueOrThrow({ where: { id: seeded.aws.id } });
      const aws2 = await prisma.cloudCredential.findUniqueOrThrow({ where: { id: seeded.aws2.id } });
      const byo = await prisma.appSetting.findUniqueOrThrow({ where: { key: BYO_KEY } });
      expect(azure.spSecretEnc).not.toBe(before.azure);
      expect(aws.awsSecretEnc).not.toBe(before.aws);
      // The secret did not change, so neither does the row's timestamp: the
      // explicit `updatedAt` must beat Prisma's @updatedAt on real Postgres.
      expect(azure.updatedAt.getTime()).toBe(seeded.azure.updatedAt.getTime());
      expect(aws.updatedAt.getTime()).toBe(seeded.aws.updatedAt.getTime());
      expect(aws2.updatedAt.getTime()).toBe(seeded.aws2.updatedAt.getTime());
      expect(byo.updatedAt.getTime()).toBe(seeded.byo.updatedAt.getTime());

      // Drop the old key: every value must still decrypt, to the same plaintext.
      setKeyring(newKey);
      expect(cryptoLib.decrypt(azure.spSecretEnc as string)).toBe(plain.azure);
      expect(cryptoLib.decrypt(aws.awsSecretEnc as string)).toBe(plain.aws);
      expect(cryptoLib.decrypt(aws2.awsSecretEnc as string)).toBe(plain.aws2);
      expect(cryptoLib.decrypt(byo.value)).toBe(plain.byo);

      // And the runbook's completion check reads clean with the old key gone.
      const after = await reencrypt.reencryptStoredCredentials(prisma, realCipher(), { apply: false });
      for (const f of after.fields) expect(f, f.label).toMatchObject({ stale: 0, failed: 0 });
      expect(reencrypt.reportExitCode(after)).toBe(0);
    },
    LONG,
  );

  it(
    "a save made between the job's read and its write wins and is reported as a conflict",
    async () => {
      const seeded = await seedUnderOldKey();
      setKeyring(newKey, oldKey);
      const operatorValue = `pg-test-operator-${randomUUID()}`;
      const cipher = realCipher();
      // The operator's save lands after the job's batch read returns and before
      // its guarded write: the window the compare-and-swap exists for. The
      // cipher is synchronous, so the save is injected on the read instead.
      // An operator re-saves the AWS secret under the current key.
      const hook = saveOnFirstRead(prisma, "cloudCredential", (row) => row.id === seeded.aws.id, () =>
        prisma.cloudCredential.update({
          where: { id: seeded.aws.id },
          data: { awsSecretEnc: cipher.encrypt(operatorValue) },
        }),
      );

      expect(plain.aws).not.toBe(operatorValue);
      const report = await reencrypt.reencryptStoredCredentials(hook.db, cipher, { apply: true });
      expect(hook.injected(), "the concurrent save was injected").toBe(true);
      expect(field(report, "CloudCredential.awsSecretEnc")).toMatchObject({ rewritten: 1, conflicts: 1, failed: 0 });
      expect(reencrypt.reportExitCode(report)).toBe(1);

      // The operator's save is intact, never clobbered by the job's rewrite.
      setKeyring(newKey);
      const aws = await prisma.cloudCredential.findUniqueOrThrow({ where: { id: seeded.aws.id } });
      expect(cryptoLib.decrypt(aws.awsSecretEnc as string)).toBe(operatorValue);
      expect(aws.updatedAt.getTime()).toBeGreaterThan(seeded.aws.updatedAt.getTime());

      // A re-run, as the runbook says, finishes the job.
      setKeyring(newKey, oldKey);
      const rerun = await reencrypt.reencryptStoredCredentials(prisma, realCipher(), { apply: true });
      expect(reencrypt.reportExitCode(rerun)).toBe(0);
      for (const f of rerun.fields) expect(f, f.label).toMatchObject({ stale: 0, failed: 0 });
    },
    LONG,
  );

  it(
    "a metadata-only save between read and write is caught by the updatedAt guard alone",
    async () => {
      const seeded = await seedUnderOldKey();
      setKeyring(newKey, oldKey);
      // Each save leaves the encrypted value as read, so only the `updatedAt`
      // half of the compare-and-swap can see it: without that guard the job's
      // rewrite would succeed and these expectations fail.
      const credHook = saveOnFirstRead(prisma, "cloudCredential", (row) => row.id === seeded.aws.id, () =>
        prisma.cloudCredential.update({ where: { id: seeded.aws.id }, data: { label: "pg-aws-renamed" } }),
      );
      const settingHook = saveOnFirstRead(credHook.db, "appSetting", (row) => row.key === BYO_KEY, () =>
        prisma.appSetting.update({ where: { key: BYO_KEY }, data: { updatedBy: "pg-test-operator" } }),
      );

      const report = await reencrypt.reencryptStoredCredentials(settingHook.db, realCipher(), { apply: true });
      expect([credHook.injected(), settingHook.injected()]).toEqual([true, true]);
      expect(field(report, "CloudCredential.awsSecretEnc")).toMatchObject({ rewritten: 1, conflicts: 1, failed: 0 });
      expect(field(report, "AppSetting")).toMatchObject({ rewritten: 0, conflicts: 1, failed: 0 });
      expect(reencrypt.reportExitCode(report)).toBe(1);

      // Both saves are intact: their timestamps moved and nothing rewrote them.
      const aws = await prisma.cloudCredential.findUniqueOrThrow({ where: { id: seeded.aws.id } });
      const byo = await prisma.appSetting.findUniqueOrThrow({ where: { key: BYO_KEY } });
      expect(aws.label).toBe("pg-aws-renamed");
      expect(byo.updatedBy).toBe("pg-test-operator");
      expect(aws.updatedAt.getTime()).toBeGreaterThan(seeded.aws.updatedAt.getTime());
      expect(byo.updatedAt.getTime()).toBeGreaterThan(seeded.byo.updatedAt.getTime());
      // The job left the encrypted values under the old key.
      setKeyring(oldKey);
      expect(cryptoLib.decrypt(aws.awsSecretEnc as string)).toBe(plain.aws);
      expect(cryptoLib.decrypt(byo.value)).toBe(plain.byo);

      // A re-run finishes the job and keeps the saved timestamps.
      setKeyring(newKey, oldKey);
      const rerun = await reencrypt.reencryptStoredCredentials(prisma, realCipher(), { apply: true });
      expect(reencrypt.reportExitCode(rerun)).toBe(0);
      const awsAfter = await prisma.cloudCredential.findUniqueOrThrow({ where: { id: seeded.aws.id } });
      const byoAfter = await prisma.appSetting.findUniqueOrThrow({ where: { key: BYO_KEY } });
      expect(awsAfter.updatedAt.getTime()).toBe(aws.updatedAt.getTime());
      expect(byoAfter.updatedAt.getTime()).toBe(byo.updatedAt.getTime());
    },
    LONG,
  );
});
