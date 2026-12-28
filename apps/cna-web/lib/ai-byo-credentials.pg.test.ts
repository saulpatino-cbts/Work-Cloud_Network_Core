import { randomBytes, randomUUID } from "node:crypto";

import type { PrismaClient } from "@prisma/client";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it } from "vitest";

import type * as ByoModule from "./ai-byo-credentials";
import type * as CryptoModule from "./crypto";
import type * as ReencryptModule from "./credential-reencrypt";
import { pgIntegrationTargetProblem } from "./pg-integration-target";

/**
 * CORE #318 item 1 (BYO configuration epoch) against a REAL PostgreSQL.
 *
 * ai-byo-credentials.test.ts drives the module against an in-memory fake that
 * matches raw SQL by text; it cannot show what Postgres does with
 * `ON CONFLICT DO NOTHING`, `FOR UPDATE` / `FOR SHARE` row locks, READ
 * COMMITTED re-checks or two sessions racing. This file runs the real Prisma
 * client against the migrated schema and asserts database state after each
 * step.
 *
 * Opt-in: runs only with CNA_PG_INTEGRATION=1, so the default `npx vitest
 * run` and the `web` job of 300-test-codebase skip it. The `migrations` job of
 * 300-test-codebase runs it against its disposable, job-scoped Postgres 16
 * (postgresql://postgres@127.0.0.1:5432/cna_migrations) after
 * `prisma/migrate.sh`. The test deletes every `ai.byo.*` AppSetting row and
 * every `ai.byo-egress-ack.clear` AuditEvent row before each test, so the
 * target is checked before Prisma is imported or anything connects (PR #332
 * review, F1): DATABASE_URL must be a postgres URL on a loopback host
 * (127.0.0.1, localhost or ::1) whose database is `cna_migrations` or ends in
 * `_test` (lib/pg-integration-target.ts). With the flag set and any other
 * target, the prerequisite test FAILS (naming the rule, never the URL) and
 * nothing else runs.
 *
 * Modules are imported inside beforeAll, so a skipped run never loads Prisma.
 * Only process.env changes between tests (CNA_AI_MODE, CNA_BYO_AI_PROVIDERS,
 * CNA_AI_CONFIG_EPOCH, CNA_BYO_KEY_ENCRYPTION_KEY — a random key generated
 * here, never stored anywhere).
 */

const PG_FLAG = process.env.CNA_PG_INTEGRATION === "1";
const PG_TARGET_PROBLEM = PG_FLAG ? pgIntegrationTargetProblem(process.env.DATABASE_URL) : null;
const PG_ENABLED = PG_FLAG && PG_TARGET_PROBLEM === null;

const ACK_KEY = "ai.byo.dataEgressAck";
const EPOCH_KEY = "ai.byo.configEpoch";
const CLEAR_ACTION = "ai.byo-egress-ack.clear";
const ENV_KEYS = [
  "CNA_AI_MODE",
  "CNA_BYO_AI_PROVIDERS",
  "CNA_AI_CONFIG_EPOCH",
  "CNA_BYO_KEY_ENCRYPTION_KEY",
  "CNA_BYO_KEY_ENCRYPTION_KEYS_PREVIOUS",
] as const;
const A = ["anthropic"] as const;
const AB = ["anthropic", "openai"] as const;
const LONG = 120_000;

type EpochRow = { epoch: string; providers: string[]; deployEpoch: string | null };
type AckJson = { configEpoch?: string; providers?: string[]; credentialVersion?: string };

// A guard against a silent no-op and against a destructive run on the wrong
// database: with the flag set, an unusable or non-disposable target must fail,
// not skip. The message names the rule, never the URL or credentials.
describe.runIf(PG_FLAG && !PG_ENABLED)("BYO configuration epoch (PostgreSQL) prerequisites", () => {
  it("CNA_PG_INTEGRATION=1 requires a disposable loopback DATABASE_URL", () => {
    expect.fail(`Refusing to run the destructive PostgreSQL tests: ${PG_TARGET_PROBLEM}`);
  });
});

describe.skipIf(!PG_ENABLED)("BYO configuration epoch against PostgreSQL (CORE #318 item 1)", () => {
  let byo: typeof ByoModule;
  let cryptoLib: typeof CryptoModule;
  let reencrypt: typeof ReencryptModule;
  let prisma: PrismaClient;
  const savedEnv: Partial<Record<(typeof ENV_KEYS)[number], string | undefined>> = {};

  function setConfig(config: { mode?: "byo-api" | "saas"; providers?: readonly string[]; deployEpoch?: string | null }) {
    process.env.CNA_AI_MODE = config.mode ?? "byo-api";
    process.env.CNA_BYO_AI_PROVIDERS = JSON.stringify(config.providers ?? A);
    if (config.deployEpoch) process.env.CNA_AI_CONFIG_EPOCH = config.deployEpoch;
    else delete process.env.CNA_AI_CONFIG_EPOCH;
  }

  async function cleanTables(): Promise<void> {
    await prisma.appSetting.deleteMany({ where: { key: { startsWith: "ai.byo." } } });
    await prisma.auditEvent.deleteMany({ where: { action: CLEAR_ACTION } });
  }

  async function rowValue(key: string): Promise<string | null> {
    const row = await prisma.appSetting.findUnique({ where: { key }, select: { value: true } });
    return row?.value ?? null;
  }

  async function epochRow(): Promise<EpochRow> {
    const value = await rowValue(EPOCH_KEY);
    expect(value, "epoch row present").not.toBeNull();
    return JSON.parse(value as string) as EpochRow;
  }

  async function ackRow(): Promise<AckJson | null> {
    const value = await rowValue(ACK_KEY);
    return value === null ? null : (JSON.parse(value) as AckJson);
  }

  async function clearAudits(): Promise<Array<Record<string, unknown>>> {
    const events = await prisma.auditEvent.findMany({
      where: { action: CLEAR_ACTION },
      orderBy: { createdAt: "asc" },
      select: { actorRole: true, targetId: true, metadata: true },
    });
    return events.map((event) => ({ ...(event.metadata as Record<string, unknown>), actorRole: event.actorRole, targetId: event.targetId }));
  }

  async function storeKey(provider: ByoModule.ByoDataEgressAck["providers"][number]): Promise<void> {
    // Plaintext built at runtime: not a real key and nothing for detect-secrets.
    await byo.setByoApiKey(provider, `pg-test-${provider}-${randomUUID()}`, "pg-test", { probe: false });
  }

  /** Loads the admin page state and confirms the binding it shows. */
  async function confirmAsShown(): Promise<ByoModule.ByoAckBinding> {
    const { binding } = await byo.getByoAdminState();
    await byo.setByoDataEgressAck("pg-admin", "admin@example.test", binding);
    return binding;
  }

  async function expectStale(binding: ByoModule.ByoAckBinding): Promise<void> {
    await expect(byo.setByoDataEgressAck("pg-admin", "admin@example.test", binding)).rejects.toBeInstanceOf(
      byo.ByoAckStaleError,
    );
  }

  /** Writes `value` back as the ack row, as if it had survived (e.g. a missed withdrawal). */
  async function replantAck(value: string): Promise<void> {
    await prisma.appSetting.upsert({
      where: { key: ACK_KEY },
      create: { key: ACK_KEY, value, updatedBy: "pg-test" },
      update: { value, updatedBy: "pg-test" },
    });
  }

  beforeAll(async () => {
    for (const key of ENV_KEYS) savedEnv[key] = process.env[key];
    byo = await import("./ai-byo-credentials");
    cryptoLib = await import("./crypto");
    reencrypt = await import("./credential-reencrypt");
    prisma = (await import("./prisma")).prisma;
    await prisma.$connect();
  }, LONG);

  beforeEach(async () => {
    process.env.CNA_BYO_KEY_ENCRYPTION_KEY = randomBytes(32).toString("base64");
    delete process.env.CNA_BYO_KEY_ENCRYPTION_KEYS_PREVIOUS;
    setConfig({});
    await cleanTables();
  });

  afterEach(() => {
    for (const key of ENV_KEYS) {
      if (savedEnv[key] === undefined) delete process.env[key];
      else process.env[key] = savedEnv[key];
    }
  });

  afterAll(async () => {
    if (!prisma) return;
    await cleanTables();
    await prisma.$disconnect();
  }, LONG);

  it("first run: inserts the epoch row and retires a legacy ack with one config-epoch-change audit", async () => {
    setConfig({ providers: A });
    const legacy = JSON.stringify({
      actorId: "legacy-admin",
      actorEmail: null,
      acknowledgedAt: "2026-01-01T00:00:00.000Z",
      providers: ["anthropic"],
      credentialVersion: "0".repeat(64),
    });
    await replantAck(legacy);
    expect(await rowValue(EPOCH_KEY)).toBeNull();

    const result = await byo.observeByoConfig();

    expect(result.changed).toBe(false);
    expect(result.deletedAckValue).toBe(legacy);
    const stored = await epochRow();
    expect(stored).toEqual({ epoch: result.epoch, providers: ["anthropic"], deployEpoch: null });
    expect(await ackRow()).toBeNull();
    const audits = await clearAudits();
    expect(audits).toHaveLength(1);
    expect(audits[0]).toMatchObject({
      reason: "config-epoch-change",
      previousProviders: "anthropic",
      currentProviders: "anthropic",
      actorRole: "system",
      targetId: ACK_KEY,
    });
    expect(await byo.getByoDataEgressAck()).toBeNull();

    // A second observation of the same configuration writes nothing.
    const again = await byo.observeByoConfig();
    expect(again).toEqual({ epoch: result.epoch, changed: false, deletedAckValue: null });
    expect(await clearAudits()).toHaveLength(1);
  });

  it("S1: A -> A+B withdraws the ack (provider-change); reverting to A never revives it", async () => {
    setConfig({ providers: A });
    await storeKey("anthropic");
    const bindingA = await confirmAsShown();
    const ackA = await rowValue(ACK_KEY);
    expect(ackA).not.toBeNull();
    const epochA = (await epochRow()).epoch;
    expect((await ackRow())?.configEpoch).toBe(epochA);
    expect((await byo.getByoDataEgressAck())?.configEpoch).toBe(epochA);

    setConfig({ providers: AB });
    const toAB = await byo.observeByoConfig();
    expect(toAB.changed).toBe(true);
    expect(toAB.deletedAckValue).toBe(ackA);
    const storedAB = await epochRow();
    expect(storedAB.providers).toEqual(["anthropic", "openai"]);
    expect(storedAB.epoch).toBe(toAB.epoch);
    expect(storedAB.epoch).not.toBe(epochA);
    expect(await ackRow()).toBeNull();
    expect(await clearAudits()).toEqual([
      expect.objectContaining({ reason: "provider-change", previousProviders: "anthropic", currentProviders: "anthropic,openai" }),
    ]);

    setConfig({ providers: A });
    const backToA = await byo.observeByoConfig();
    expect(backToA.changed).toBe(true);
    expect(backToA.deletedAckValue).toBeNull();
    const storedA = await epochRow();
    expect(storedA.providers).toEqual(["anthropic"]);
    expect([epochA, storedAB.epoch]).not.toContain(storedA.epoch);
    expect(await ackRow()).toBeNull();
    expect(await byo.getByoDataEgressAck()).toBeNull();
    await expectStale(bindingA);
    expect(await ackRow()).toBeNull();

    // The old A ack, even if it had survived, is bound to a superseded token.
    await replantAck(ackA as string);
    expect(await byo.getByoDataEgressAck()).toBeNull();
    const retire = await byo.observeByoConfig();
    expect(retire.deletedAckValue).toBe(ackA);
    expect(await ackRow()).toBeNull();
    expect((await clearAudits()).at(-1)).toMatchObject({ reason: "config-epoch-change" });
  });

  it("S1: deploy epoch d1 -> d2 -> d1 withdraws the ack (config-epoch-change); the d1 ack never validates again", async () => {
    setConfig({ providers: A, deployEpoch: "d1" });
    await storeKey("anthropic");
    const bindingD1 = await confirmAsShown();
    const ackD1 = await rowValue(ACK_KEY);
    const epochD1 = (await epochRow()).epoch;
    expect((await byo.getByoDataEgressAck())?.configEpoch).toBe(epochD1);

    // No explicit observation: the read itself sees a different configuration,
    // records it durably and refuses.
    setConfig({ providers: A, deployEpoch: "d2" });
    expect(await byo.getByoDataEgressAck()).toBeNull();
    const storedD2 = await epochRow();
    expect(storedD2).toMatchObject({ providers: ["anthropic"], deployEpoch: "d2" });
    expect(storedD2.epoch).not.toBe(epochD1);
    expect(await ackRow()).toBeNull();
    expect(await clearAudits()).toEqual([
      expect.objectContaining({ reason: "config-epoch-change", previousProviders: "anthropic", currentProviders: "anthropic" }),
    ]);

    setConfig({ providers: A, deployEpoch: "d1" });
    const back = await byo.observeByoConfig();
    expect(back.changed).toBe(true);
    const storedD1 = await epochRow();
    expect(storedD1.deployEpoch).toBe("d1");
    expect([epochD1, storedD2.epoch]).not.toContain(storedD1.epoch);
    expect(await byo.getByoDataEgressAck()).toBeNull();
    await expectStale(bindingD1);

    await replantAck(ackD1 as string);
    expect(await byo.getByoDataEgressAck()).toBeNull();
    expect((await byo.getByoAdminState()).ack).toBeNull();
  });

  it("S2: saas mode records providers [] and withdraws the BYO ack (byo-disabled)", async () => {
    setConfig({ providers: A });
    await storeKey("anthropic");
    const binding = await confirmAsShown();
    const ackValue = await rowValue(ACK_KEY);
    const epochByo = (await epochRow()).epoch;

    setConfig({ mode: "saas", providers: A });
    const saas = await byo.observeByoConfig();
    expect(saas.changed).toBe(true);
    expect(saas.deletedAckValue).toBe(ackValue);
    const stored = await epochRow();
    expect(stored).toEqual({ epoch: saas.epoch, providers: [], deployEpoch: null });
    expect(stored.epoch).not.toBe(epochByo);
    expect(await ackRow()).toBeNull();
    expect(await clearAudits()).toEqual([
      expect.objectContaining({ reason: "byo-disabled", previousProviders: "anthropic", currentProviders: "" }),
    ]);

    // Returning to the same BYO configuration does not bring the consent back.
    setConfig({ providers: A });
    expect(await byo.getByoDataEgressAck()).toBeNull();
    await expectStale(binding);
    await replantAck(ackValue as string);
    expect(await byo.getByoDataEgressAck()).toBeNull();
  });

  it("F2: an invalid configuration deletes the ack in one committed transaction, records nothing, and audits config-invalid", async () => {
    setConfig({ providers: A });
    await storeKey("anthropic");
    await confirmAsShown();
    const ackValue = await rowValue(ACK_KEY);
    const storedBefore = await epochRow();
    expect(ackValue).not.toBeNull();
    // A form loaded under valid A before the withdrawal.
    const { binding: formBeforeWithdrawal } = await byo.getByoAdminState();
    expect(formBeforeWithdrawal.configEpoch).toBe(storedBefore.epoch);

    // A malformed deploy epoch: the invalid configuration is never recorded;
    // the deleted ack re-tokens the stored configuration (R2).
    setConfig({ providers: A, deployEpoch: "has space" });
    const invalid = await byo.observeByoConfig();
    expect(invalid).toEqual({
      epoch: null,
      changed: false,
      deletedAckValue: ackValue,
      invalidConfiguration: "AiEngineConfigurationError",
    });
    expect(await rowValue(ACK_KEY)).toBeNull();
    const storedAfter = await epochRow();
    expect(storedAfter.epoch).not.toBe(storedBefore.epoch);
    expect(storedAfter.providers).toEqual(storedBefore.providers);
    expect(storedAfter.deployEpoch).toBe(storedBefore.deployEpoch);
    const epochAfterWithdrawal = await rowValue(EPOCH_KEY);
    expect(await clearAudits()).toEqual([
      expect.objectContaining({
        reason: "config-invalid",
        previousProviders: "anthropic",
        currentProviders: "",
        actorRole: "system",
        targetId: ACK_KEY,
      }),
    ]);
    // Requests and confirmations keep refusing with the configuration error.
    await expect(byo.getByoDataEgressAck()).rejects.toThrow("CNA_AI_CONFIG_EPOCH");
    await expect(byo.getAcknowledgedByoKeyBlob("anthropic")).rejects.toThrow("CNA_AI_CONFIG_EPOCH");

    // Nothing left to withdraw: no second audit and the row is byte-identical.
    expect((await byo.observeByoConfig()).deletedAckValue).toBeNull();
    expect(await clearAudits()).toHaveLength(1);
    expect(await rowValue(EPOCH_KEY)).toBe(epochAfterWithdrawal);

    // Back to valid A: the form loaded before the withdrawal is stale.
    setConfig({ providers: A });
    await expectStale(formBeforeWithdrawal);
    expect(await rowValue(ACK_KEY)).toBeNull();

    // An invalid provider list in byo-api takes the same path.
    await confirmAsShown();
    process.env.CNA_BYO_AI_PROVIDERS = "not-json";
    const invalidProviders = await byo.observeByoConfig();
    expect(invalidProviders.invalidConfiguration).toBe("AiEngineConfigurationError");
    expect(invalidProviders.deletedAckValue).not.toBeNull();
    expect(await rowValue(ACK_KEY)).toBeNull();
    expect((await clearAudits()).map((audit) => audit.reason)).toEqual(["config-invalid", "config-invalid"]);

    // A malformed stored row is left byte-identical (nothing to re-token).
    setConfig({ providers: A });
    await confirmAsShown();
    await prisma.appSetting.update({ where: { key: EPOCH_KEY }, data: { value: "{not json" } });
    setConfig({ providers: A, deployEpoch: "has space" });
    expect((await byo.observeByoConfig()).deletedAckValue).not.toBeNull();
    expect(await rowValue(EPOCH_KEY)).toBe("{not json");

    // Back to valid A: the old consent does not come back.
    setConfig({ providers: A });
    expect(await byo.getByoDataEgressAck()).toBeNull();
    expect((await byo.getByoAdminState()).ack).toBeNull();
  });

  it.each(["observe", "clear-key"] as const)(
    "serializes a concurrent first epoch insert with invalid-config %s",
    async (withdrawal) => {
      await storeKey("anthropic");
      const binding = await confirmAsShown();
      const ack = await ackRow();
      expect(ack).not.toBeNull();
      const stored = await epochRow();
      const firstEpoch = randomUUID();
      // A legacy ack exists, but the epoch row does not yet exist.
      await prisma.appSetting.delete({ where: { key: EPOCH_KEY } });
      setConfig({ deployEpoch: "has space" });
      const replicaReady = Promise.withResolvers<void>();
      await Promise.all([
        prisma.$transaction(async (tx) => {
          await tx.$executeRaw`SELECT pg_advisory_xact_lock(hashtext(${byo.BYO_CONFIG_LOCK_NAMESPACE}), hashtext(${EPOCH_KEY}))`;
          // Without the advisory lock the withdrawal skips the absent epoch
          // row and blocks here instead, after it has already missed the epoch.
          await tx.$executeRaw`SELECT value FROM "AppSetting" WHERE key = ${ACK_KEY} FOR UPDATE`;
          const [{ pid }] = await tx.$queryRaw<Array<{ pid: number }>>`SELECT pg_backend_pid() AS pid`;
          replicaReady.resolve();
          await expect.poll(async () => {
            const [{ waiting }] = await tx.$queryRaw<Array<{ waiting: boolean }>>`
              SELECT EXISTS (
                SELECT 1 FROM pg_locks
                WHERE NOT granted AND ${pid}::int = ANY(pg_blocking_pids(pid))
              ) AS waiting`;
            return waiting;
          }, { timeout: 2_000 }).toBe(true);
          await tx.appSetting.create({
            data: { key: EPOCH_KEY, value: JSON.stringify({ ...stored, epoch: firstEpoch }) },
          });
          await tx.appSetting.update({
            where: { key: ACK_KEY },
            data: { value: JSON.stringify({ ...ack, configEpoch: firstEpoch }) },
          });
        }, { timeout: LONG }).catch((error: unknown) => {
          replicaReady.reject(error);
          throw error;
        }),
        replicaReady.promise.then(async () => {
          if (withdrawal === "observe") await byo.observeByoConfig();
          else await byo.clearByoApiKey("anthropic");
        }),
      ]);

      expect(await ackRow()).toBeNull();
      const after = await epochRow();
      expect(after.epoch).not.toBe(firstEpoch);
      expect(after).toEqual({ ...stored, epoch: after.epoch });
      if (withdrawal === "observe") {
        setConfig({});
        await expectStale({ ...binding, configEpoch: firstEpoch });
      }
    },
    LONG,
  );

  it("F3: a saas replica's re-observation withdraws an ack recorded by an overlapping byo-api replica", async () => {
    // The saas replica observes [] first.
    setConfig({ mode: "saas" });
    expect((await byo.observeByoConfig()).epoch).not.toBeNull();
    expect((await epochRow()).providers).toEqual([]);

    // An overlapping byo-api replica observes A and an admin confirms there.
    setConfig({ providers: A });
    await storeKey("anthropic");
    await confirmAsShown();
    const ackValue = await rowValue(ACK_KEY);
    const epochA = (await epochRow()).epoch;
    expect((await ackRow())?.configEpoch).toBe(epochA);

    // The saas replica's next periodic observation (every 60 s) re-fences it.
    setConfig({ mode: "saas" });
    const reobserved = await byo.observeByoConfig();
    expect(reobserved.changed).toBe(true);
    expect(reobserved.deletedAckValue).toBe(ackValue);
    expect(await ackRow()).toBeNull();
    const stored = await epochRow();
    expect(stored.providers).toEqual([]);
    expect(stored.epoch).not.toBe(epochA);
    expect(await clearAudits()).toEqual([
      expect.objectContaining({ reason: "byo-disabled", previousProviders: "anthropic", currentProviders: "" }),
    ]);

    setConfig({ providers: A });
    expect(await byo.getByoDataEgressAck()).toBeNull();
  });

  it(
    "S3: a confirm racing a changed-configuration observation never leaves an ack bound to a superseded epoch",
    async () => {
      setConfig({ providers: A });
      await storeKey("anthropic");
      const outcomes = { stale: 0, recordedThenWithdrawn: 0, recordedAndKept: 0 };
      for (let round = 0; round < 30; round += 1) {
        setConfig({ providers: A });
        await byo.observeByoConfig();
        const { binding } = await byo.getByoAdminState();
        expect(await ackRow()).toBeNull();

        // Each call reads process.env synchronously before its first await, so
        // the confirm runs under A and the observation (another replica) under A+B.
        const confirm = byo.setByoDataEgressAck("pg-admin", "admin@example.test", binding);
        setConfig({ providers: AB });
        // Vary which side reaches the database first.
        for (let tick = 0; tick < round % 4; tick += 1) await new Promise((resolve) => setImmediate(resolve));
        const observe = byo.observeByoConfig();
        const [confirmed, observed] = await Promise.allSettled([confirm, observe]);

        expect(observed.status, `round ${round}: observation`).toBe("fulfilled");
        const stored = await epochRow();
        const ack = await ackRow();
        if (confirmed.status === "rejected") {
          expect(confirmed.reason, `round ${round}`).toBeInstanceOf(byo.ByoAckStaleError);
          expect(ack, `round ${round}: stale confirm left an ack`).toBeNull();
          outcomes.stale += 1;
        } else if (ack === null) {
          outcomes.recordedThenWithdrawn += 1;
        } else {
          outcomes.recordedAndKept += 1;
        }
        if (ack !== null) {
          expect(ack.configEpoch, `round ${round}: ack bound to a superseded epoch`).toBe(stored.epoch);
          expect([...(ack.providers ?? [])].sort(), `round ${round}: stored config`).toEqual(stored.providers);
          // Validity under whichever configuration the row now records.
          setConfig({ providers: stored.providers });
          expect((await byo.getByoDataEgressAck())?.configEpoch).toBe(stored.epoch);
        }
        await prisma.appSetting.deleteMany({ where: { key: ACK_KEY } });
      }
      expect(outcomes.stale + outcomes.recordedThenWithdrawn + outcomes.recordedAndKept).toBe(30);
      console.info("[pg-test] S3 outcomes", outcomes);
    },
    LONG,
  );

  it("R1: a confirm whose own observation changes the configuration is stale, and the withdrawal and audit stand", async () => {
    setConfig({ providers: A, deployEpoch: "d1" });
    await storeKey("anthropic");
    await confirmAsShown();
    const { binding } = await byo.getByoAdminState();
    const ackValue = await rowValue(ACK_KEY);
    const epochD1 = (await epochRow()).epoch;
    expect(binding.configEpoch).toBe(epochD1);

    setConfig({ providers: A, deployEpoch: "d2" });
    await expectStale(binding);

    const stored = await epochRow();
    expect(stored.deployEpoch).toBe("d2");
    expect(stored.epoch).not.toBe(epochD1);
    expect(await ackRow()).toBeNull();
    const audits = await clearAudits();
    expect(audits).toHaveLength(1);
    expect(audits[0]).toMatchObject({ reason: "config-epoch-change" });
    expect(ackValue).not.toBeNull();
  });

  it("R2: clearing the ack mints a new epoch, so the old binding is stale; clearing an absent ack still mints", async () => {
    setConfig({ providers: A });
    await storeKey("anthropic");
    const binding = await confirmAsShown();
    const before = await epochRow();
    expect(await ackRow()).not.toBeNull();

    await byo.clearByoDataEgressAck();
    const afterClear = await epochRow();
    expect(await ackRow()).toBeNull();
    expect(afterClear.providers).toEqual(before.providers);
    expect(afterClear.deployEpoch).toBe(before.deployEpoch);
    expect(afterClear.epoch).not.toBe(before.epoch);
    await expectStale(binding);
    expect(await ackRow()).toBeNull();

    // No ack recorded now: a form loaded before the clear is still refused.
    const { binding: loadedBeforeClear } = await byo.getByoAdminState();
    expect(loadedBeforeClear.configEpoch).toBe(afterClear.epoch);
    await byo.clearByoDataEgressAck();
    const afterSecondClear = await epochRow();
    expect(afterSecondClear.epoch).not.toBe(afterClear.epoch);
    expect(afterSecondClear.providers).toEqual(before.providers);
    await expectStale(loadedBeforeClear);
    expect(await ackRow()).toBeNull();

    // The admin clear audits in the server action, not here.
    expect(await clearAudits()).toHaveLength(0);
  });

  it("concurrent first-run observations converge on one epoch row without errors", async () => {
    setConfig({ providers: AB, deployEpoch: "first-run" });
    expect(await rowValue(EPOCH_KEY)).toBeNull();

    const results = await Promise.allSettled(Array.from({ length: 6 }, () => byo.observeByoConfig()));

    const errors = results.filter((r) => r.status === "rejected").map((r) => (r as PromiseRejectedResult).reason);
    expect(errors).toEqual([]);
    const values = results.map((r) => (r as PromiseFulfilledResult<ByoModule.ByoConfigObservation>).value);
    const stored = await epochRow();
    expect(stored).toMatchObject({ providers: ["anthropic", "openai"], deployEpoch: "first-run" });
    for (const value of values) expect(value).toEqual({ epoch: stored.epoch, changed: false, deletedAckValue: null });
    expect(await prisma.appSetting.count({ where: { key: EPOCH_KEY } })).toBe(1);
    expect(await clearAudits()).toHaveLength(0);
  });

  it(
    "re-encryption racing a confirm: no deadlock, and no valid ack for a superseded key blob",
    async () => {
      setConfig({ providers: A });
      await storeKey("anthropic");
      const byoField = reencrypt.ENCRYPTED_FIELDS.filter((field) => field.domain === "byo");
      expect(byoField).toHaveLength(1);
      // Real AES-GCM with the test key; every blob counts as stale, so each
      // round really rewrites the key row (and rebinds a valid ack).
      const cipher = {
        currentKeyId: () => "pg-test",
        decrypt: cryptoLib.byoCipher.decrypt,
        encrypt: cryptoLib.byoCipher.encrypt,
        needsReencryption: () => true,
      };
      const outcomes = { staleConfirm: 0, rewritten: 0, conflicts: 0 };
      for (let round = 0; round < 15; round += 1) {
        await prisma.appSetting.deleteMany({ where: { key: ACK_KEY } });
        const { binding } = await byo.getByoAdminState();
        const blobBefore = await rowValue("ai.byo.anthropic.apiKey");

        const confirm = byo.setByoDataEgressAck("pg-admin", "admin@example.test", binding);
        for (let tick = 0; tick < round % 3; tick += 1) await new Promise((resolve) => setImmediate(resolve));
        const rewrite = reencrypt.reencryptStoredCredentials(prisma, cipher, { apply: true, fields: byoField });
        const [confirmed, rewritten] = await Promise.allSettled([confirm, rewrite]);

        // A deadlock (40P01) or lock timeout would reject one of the two.
        expect(rewritten.status, `round ${round}: re-encrypt`).toBe("fulfilled");
        const report = (rewritten as PromiseFulfilledResult<ReencryptModule.ReencryptReport>).value.fields[0];
        expect(report.failed).toBe(0);
        expect(report.rewritten + report.conflicts, `round ${round}: one key row handled`).toBe(1);
        outcomes.rewritten += report.rewritten;
        outcomes.conflicts += report.conflicts;
        const blobAfter = await rowValue("ai.byo.anthropic.apiKey");
        expect(blobAfter !== blobBefore).toBe(report.rewritten === 1);

        const ack = await ackRow();
        if (confirmed.status === "rejected") {
          expect(confirmed.reason, `round ${round}`).toBeInstanceOf(byo.ByoAckStaleError);
          expect(ack, `round ${round}: stale confirm left an ack`).toBeNull();
          outcomes.staleConfirm += 1;
        } else {
          // Recorded: it must cover the blob stored now (rebound, or the rewrite rolled back).
          expect(ack, `round ${round}: recorded ack missing`).not.toBeNull();
          const valid = await byo.getByoDataEgressAck();
          expect(valid, `round ${round}: ack bound to a superseded blob`).not.toBeNull();
          expect(valid?.credentialVersion).toBe(ack?.credentialVersion);
          expect(ack?.configEpoch).toBe((await epochRow()).epoch);
        }
      }
      console.info("[pg-test] re-encrypt vs confirm outcomes", outcomes);
    },
    LONG,
  );
});
