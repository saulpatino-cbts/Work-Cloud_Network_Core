import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("./crypto", () => ({
  byoCipher: {
    encrypt: vi.fn((value: string) => `sealed(${value.length})`),
    decrypt: vi.fn(),
  },
}));

/**
 * In-memory AppSetting table behind the Prisma calls this module makes. Raw
 * SQL is matched by statement text, so a changed statement fails loudly. Each
 * $transaction runs its callback against the same table and restores it when
 * the callback throws (rollback). `log` records every statement in order, for
 * lock-order and "writes nothing" assertions.
 */
const db = vi.hoisted(() => {
  type Row = { value: string; updatedBy: string | null };
  class DatabaseUnavailableError extends Error {}
  const state = {
    rows: new Map<string, Row>(),
    log: [] as string[],
    setConfigArgs: [] as unknown[][],
    transactionOptions: [] as unknown[],
    /** Transactions that fail before running, like an unreachable database. */
    failTransactions: 0,
    /** Runs before the next transaction begins (another session committing first). */
    beforeNextTransaction: [] as Array<() => void>,
  };
  const sqlOf = (strings: TemplateStringsArray) => strings.join("?").replace(/\s+/g, " ").trim();
  const keyMatcher = (where: { key: string | { in: string[] } }) => {
    const key = where.key;
    return typeof key === "string" ? (candidate: string) => candidate === key : (candidate: string) => key.in.includes(candidate);
  };

  async function queryRaw(strings: TemplateStringsArray, ...values: unknown[]): Promise<unknown[]> {
    const sql = sqlOf(strings);
    if (sql.includes("set_config('lock_timeout'")) {
      state.setConfigArgs.push(values);
      state.log.push("set_config");
      return [{}];
    }
    if (sql === 'SELECT value FROM "AppSetting" WHERE key = ? FOR UPDATE') {
      const key = values[0] as string;
      state.log.push(`lock:${key}`);
      const row = state.rows.get(key);
      return row ? [{ value: row.value }] : [];
    }
    if (sql === 'SELECT key, value FROM "AppSetting" WHERE key = ANY(?) ORDER BY key FOR SHARE') {
      const keys = values[0] as string[];
      state.log.push(`share:${keys.join(",")}`);
      return [...keys]
        .sort()
        .filter((key) => state.rows.has(key))
        .map((key) => ({ key, value: state.rows.get(key)!.value }));
    }
    if (sql === 'DELETE FROM "AppSetting" WHERE key = ? AND value = ? RETURNING value') {
      const [key, value] = values as [string, string];
      state.log.push(`delete:${key}`);
      const row = state.rows.get(key);
      if (!row || row.value !== value) return [];
      state.rows.delete(key);
      return [{ value }];
    }
    throw new Error(`unexpected $queryRaw: ${sql}`);
  }

  async function executeRaw(strings: TemplateStringsArray, ...values: unknown[]): Promise<number> {
    const sql = sqlOf(strings);
    if (sql === "SELECT pg_advisory_xact_lock(hashtext(?), hashtext(?))") {
      expect(values).toEqual(["cna.app-setting", "ai.byo.configEpoch"]);
      state.log.push("lock:epoch-advisory");
      return 0;
    }
    if (sql === 'INSERT INTO "AppSetting" (key, value, "updatedAt") VALUES (?, ?, NOW()) ON CONFLICT (key) DO NOTHING') {
      const [key, value] = values as [string, string];
      state.log.push(`insert:${key}`);
      if (state.rows.has(key)) return 0;
      state.rows.set(key, { value, updatedBy: null });
      return 1;
    }
    if (
      sql ===
      'INSERT INTO "AppSetting" (key, value, "updatedBy", "updatedAt") VALUES (?, ?, ?, NOW()) ON CONFLICT (key) DO NOTHING'
    ) {
      const [key, value, updatedBy] = values as [string, string, string];
      state.log.push(`insert:${key}`);
      if (state.rows.has(key)) return 0;
      state.rows.set(key, { value, updatedBy });
      return 1;
    }
    if (sql === 'UPDATE "AppSetting" SET value = ?, "updatedAt" = NOW() WHERE key = ?') {
      const [value, key] = values as [string, string];
      state.log.push(`update:${key}`);
      const row = state.rows.get(key);
      if (!row) return 0;
      row.value = value;
      return 1;
    }
    if (sql === 'UPDATE "AppSetting" SET value = ?, "updatedBy" = ?, "updatedAt" = NOW() WHERE key = ? AND value = ?') {
      const [value, updatedBy, key, expected] = values as [string, string, string, string];
      state.log.push(`update:${key}`);
      const row = state.rows.get(key);
      if (!row || row.value !== expected) return 0;
      state.rows.set(key, { value, updatedBy });
      return 1;
    }
    throw new Error(`unexpected $executeRaw: ${sql}`);
  }

  const appSetting = {
    findMany: vi.fn(async ({ where }: { where: { key: string | { in: string[] } } }) => {
      const match = keyMatcher(where);
      return [...state.rows].filter(([key]) => match(key)).map(([key, row]) => ({ key, value: row.value }));
    }),
    upsert: vi.fn(
      async ({ where, create, update }: {
        where: { key: string };
        create: { value: string; updatedBy?: string };
        update: { value: string; updatedBy?: string };
      }) => {
        state.log.push(`upsert:${where.key}`);
        const data = state.rows.has(where.key) ? update : create;
        state.rows.set(where.key, { value: data.value, updatedBy: data.updatedBy ?? null });
        return {};
      },
    ),
    deleteMany: vi.fn(async ({ where }: { where: { key: string | { in: string[] } } }) => {
      const match = keyMatcher(where);
      const keys = [...state.rows.keys()].filter(match);
      state.log.push(`deleteMany:${typeof where.key === "string" ? where.key : where.key.in.join(",")}`);
      keys.forEach((key) => state.rows.delete(key));
      return { count: keys.length };
    }),
  };

  const transaction = vi.fn(async (fn: (tx: unknown) => Promise<unknown>, options?: unknown) => {
    state.transactionOptions.push(options);
    state.beforeNextTransaction.shift()?.();
    if (state.failTransactions > 0) {
      state.failTransactions -= 1;
      throw new DatabaseUnavailableError("database unreachable");
    }
    const snapshot = new Map([...state.rows].map(([key, row]) => [key, { ...row }]));
    state.log.push("begin");
    try {
      const result = await fn({ $queryRaw: queryRaw, $executeRaw: executeRaw, appSetting });
      state.log.push("commit");
      return result;
    } catch (error) {
      state.rows.clear();
      snapshot.forEach((row, key) => state.rows.set(key, row));
      state.log.push("rollback");
      throw error;
    }
  });

  function reset() {
    state.rows.clear();
    state.log.length = 0;
    state.setConfigArgs.length = 0;
    state.transactionOptions.length = 0;
    state.failTransactions = 0;
    state.beforeNextTransaction.length = 0;
  }

  return { state, appSetting, transaction, reset, DatabaseUnavailableError };
});

vi.mock("./prisma", () => ({
  prisma: { appSetting: db.appSetting, $transaction: db.transaction },
}));

const audit = vi.hoisted(() => ({ recordAuditEvent: vi.fn(async () => true) }));
vi.mock("./audit", () => ({ recordAuditEvent: audit.recordAuditEvent }));

const clients = vi.hoisted(() => {
  const list = vi.fn().mockResolvedValue({ data: [] });
  return {
    list,
    createAnthropicClient: vi.fn(() => ({ models: { list } })),
    createOpenAiClient: vi.fn(() => ({ models: { list } })),
  };
});

vi.mock("./ai-provider-clients", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./ai-provider-clients")>()),
  createAnthropicClient: clients.createAnthropicClient,
  createOpenAiClient: clients.createOpenAiClient,
}));

import { BYO_PROBE_BUDGET } from "./ai-provider-clients";
import { AiEngineConfigurationError, type ByoProvider } from "./ai-engine-rules";

import {
  ACK_WITHDRAWN_BY_BYO_DISABLED,
  ACK_WITHDRAWN_BY_CONFIG_EPOCH,
  ACK_WITHDRAWN_BY_CONFIG_INVALID,
  ACK_WITHDRAWN_BY_PROVIDER_CHANGE,
  AI_CONFIG_EPOCH_ENV,
  BYO_ACK_LOCK_TIMEOUT_MS,
  BYO_ACK_STALE_MESSAGE,
  BYO_ACK_STATEMENT_TIMEOUT_MS,
  BYO_ACK_TRANSACTION_TIMEOUT_MS,
  BYO_CONFIG_EPOCH_KEY,
  BYO_DATA_EGRESS_ACK_KEY,
  BYO_OBSERVE_RETRY_INITIAL_MS,
  BYO_OBSERVE_REOBSERVE_INTERVAL_MS,
  BYO_OBSERVE_RETRY_MAX_MS,
  ByoAckStaleError,
  ackBoundToEpoch,
  byoAckProviderSetChanged,
  byoAckWithdrawalReason,
  byoConfigMatches,
  byoCredentialVersion,
  byoCredentialVersionInput,
  clearByoApiKey,
  clearByoDataEgressAck,
  createByoConfigObserver,
  currentByoConfig,
  getAcknowledgedByoKeyBlob,
  getByoAdminState,
  getByoCredentialPresence,
  getByoDataEgressAck,
  observeByoConfig,
  parseAiConfigEpoch,
  probeByoApiKey,
  setByoApiKey,
  setByoDataEgressAck,
  startByoConfigObservation,
  type ByoAckBinding,
} from "./ai-byo-credentials";

type Vectors = {
  settingKey: string;
  deployEpochEnv: string;
  withdrawalReasons: { byoDisabled: string; providerChange: string; configEpochChange: string; configInvalid: string };
  observerSchedule: { initialRetryMs: number; maxRetryMs: number; reobserveIntervalMs: number };
  deployEpoch: { unset: Array<string | null>; valid: Array<{ raw: string; value: string }>; invalid: string[] };
  configMatch: Array<{
    name: string;
    stored: string | null;
    current: { providers: string[]; deployEpoch: string | null };
    matches: boolean;
  }>;
  ackEpochBinding: Array<{ name: string; ackConfigEpoch: string | null; storedEpoch: string | null; bound: boolean }>;
};

// Shared with apps/cna-api (tests/unit): both tiers load the same vectors.
const VECTORS = JSON.parse(
  readFileSync(new URL("../../../tests/fixtures/byo_config_epoch_vectors.json", import.meta.url), "utf8"),
) as Vectors;

const sha256 = (value: string) => createHash("sha256").update(value, "utf8").digest("hex");
const ANTHROPIC_KEY = "ai.byo.anthropic.apiKey";
const OPENAI_KEY = "ai.byo.openai.apiKey";
const ANTHROPIC_BLOB = "anthropic-ciphertext";
const ANTHROPIC_VERSION = sha256(`anthropic:${ANTHROPIC_BLOB}`);

/** providers: the byo-api allowlist, or "saas". deployEpoch: CNA_AI_CONFIG_EPOCH (unset when omitted). */
function configure(providers: string[] | "saas", deployEpoch?: string) {
  if (providers === "saas") {
    process.env.CNA_AI_MODE = "saas";
    delete process.env.CNA_BYO_AI_PROVIDERS;
  } else {
    process.env.CNA_AI_MODE = "byo-api";
    process.env.CNA_BYO_AI_PROVIDERS = JSON.stringify(providers);
  }
  if (deployEpoch === undefined) delete process.env.CNA_AI_CONFIG_EPOCH;
  else process.env.CNA_AI_CONFIG_EPOCH = deployEpoch;
}

function seed(key: string, value: string) {
  db.state.rows.set(key, { value, updatedBy: null });
}

function epochRow(): { epoch: string; providers: string[]; deployEpoch: string | null } | null {
  const row = db.state.rows.get(BYO_CONFIG_EPOCH_KEY);
  return row ? JSON.parse(row.value) : null;
}

function ackRow(): Record<string, unknown> | null {
  const row = db.state.rows.get(BYO_DATA_EGRESS_ACK_KEY);
  return row ? JSON.parse(row.value) : null;
}

function ackJson(extra: Record<string, unknown> = {}) {
  return JSON.stringify({
    actorId: "admin-1",
    actorEmail: null,
    acknowledgedAt: "2026-01-02T03:04:05.000Z",
    providers: ["anthropic"],
    credentialVersion: ANTHROPIC_VERSION,
    ...extra,
  });
}

/** An admin loads the AI Engine page and submits the ack form it rendered. */
async function loadForm(): Promise<ByoAckBinding> {
  return (await getByoAdminState()).binding;
}

async function confirm(binding: ByoAckBinding, actor = "admin-1") {
  return setByoDataEgressAck(actor, `${actor}@example.test`, binding);
}

let warn: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  vi.clearAllMocks();
  db.reset();
  configure(["anthropic"]);
  warn = vi.spyOn(console, "warn").mockImplementation(() => {});
});

afterEach(() => {
  warn.mockRestore();
  vi.useRealTimers();
  delete process.env.CNA_AI_CONFIG_EPOCH;
});

describe("shared configuration-epoch contract (tests/fixtures/byo_config_epoch_vectors.json)", () => {
  it("uses the shared setting key, env name and withdrawal reasons", () => {
    expect(BYO_CONFIG_EPOCH_KEY).toBe(VECTORS.settingKey);
    expect(AI_CONFIG_EPOCH_ENV).toBe(VECTORS.deployEpochEnv);
    expect(ACK_WITHDRAWN_BY_BYO_DISABLED).toBe(VECTORS.withdrawalReasons.byoDisabled);
    expect(ACK_WITHDRAWN_BY_PROVIDER_CHANGE).toBe(VECTORS.withdrawalReasons.providerChange);
    expect(ACK_WITHDRAWN_BY_CONFIG_EPOCH).toBe(VECTORS.withdrawalReasons.configEpochChange);
    expect(ACK_WITHDRAWN_BY_CONFIG_INVALID).toBe(VECTORS.withdrawalReasons.configInvalid);
  });

  it("uses the shared observer schedule", () => {
    expect(BYO_OBSERVE_RETRY_INITIAL_MS).toBe(VECTORS.observerSchedule.initialRetryMs);
    expect(BYO_OBSERVE_RETRY_MAX_MS).toBe(VECTORS.observerSchedule.maxRetryMs);
    expect(BYO_OBSERVE_REOBSERVE_INTERVAL_MS).toBe(VECTORS.observerSchedule.reobserveIntervalMs);
  });

  it.each(VECTORS.deployEpoch.unset)("treats deploy epoch %j as unset", (raw) => {
    expect(parseAiConfigEpoch(raw)).toBeNull();
  });

  it.each(VECTORS.deployEpoch.valid)("accepts deploy epoch $raw", ({ raw, value }) => {
    expect(parseAiConfigEpoch(raw)).toBe(value);
  });

  it.each(VECTORS.deployEpoch.invalid)("rejects deploy epoch %j without echoing it", (raw) => {
    let error: unknown;
    try {
      parseAiConfigEpoch(raw);
    } catch (caught) {
      error = caught;
    }
    expect(error).toBeInstanceOf(AiEngineConfigurationError);
    expect((error as Error).message).toContain("CNA_AI_CONFIG_EPOCH");
    expect((error as Error).message).not.toContain(raw);
  });

  it.each(VECTORS.configMatch)("configMatch: $name", ({ stored, current, matches }) => {
    expect(byoConfigMatches(stored, current)).toBe(matches);
  });

  it.each(VECTORS.ackEpochBinding)("ackEpochBinding: $name", ({ ackConfigEpoch, storedEpoch, bound }) => {
    expect(ackBoundToEpoch(ackConfigEpoch, storedEpoch)).toBe(bound);
  });

  it("derives the current configuration from the environment", () => {
    configure(["openai", "anthropic"], "  d1  ");
    expect(currentByoConfig()).toEqual({ providers: ["anthropic", "openai"], deployEpoch: "d1" });
    configure("saas", "d2");
    expect(currentByoConfig()).toEqual({ providers: [], deployEpoch: "d2" });
    process.env.CNA_AI_MODE = "byo-api";
    process.env.CNA_BYO_AI_PROVIDERS = "not-json";
    expect(() => currentByoConfig()).toThrow(AiEngineConfigurationError);
  });

  it("selects the withdrawal audit reason", () => {
    const anthropic = ackJson();
    expect(byoAckWithdrawalReason(anthropic, [])).toBe("byo-disabled");
    expect(byoAckWithdrawalReason(anthropic, ["anthropic", "openai"])).toBe("provider-change");
    expect(byoAckWithdrawalReason(anthropic, ["anthropic"])).toBe("config-epoch-change");
    expect(byoAckWithdrawalReason("{not json", ["anthropic"])).toBe("config-epoch-change");
    expect(byoAckProviderSetChanged(anthropic, ["anthropic"])).toBe(false);
  });
});

describe("BYO credential allowlist enforcement", () => {
  it("only retrieves settings for enabled providers", async () => {
    await getByoCredentialPresence();
    expect(db.appSetting.findMany).toHaveBeenCalledWith(
      expect.objectContaining({
        where: { key: { in: ["ai.byo.anthropic.apiKey", "ai.byo.anthropic.keyHint", "ai.byo.anthropic.model"] } },
      }),
    );
  });

  it("blocks disallowed key retrieval and probing before DB or SDK access", async () => {
    await expect(getAcknowledgedByoKeyBlob("openai")).rejects.toThrow("openai is not enabled by CNA_BYO_AI_PROVIDERS");
    await expect(probeByoApiKey("openai", "not-a-real-key")).rejects.toThrow(
      "openai is not enabled by CNA_BYO_AI_PROVIDERS",
    );
    await expect(setByoApiKey("openai", "not-a-real-key")).rejects.toThrow(
      "openai is not enabled by CNA_BYO_AI_PROVIDERS",
    );
    expect(db.appSetting.findMany).not.toHaveBeenCalled();
    expect(db.transaction).not.toHaveBeenCalled();
  });

  it.each([
    undefined,
    "",
    " ",
    "not-json",
    "{}",
    "[]",
    '["anthropic","anthropic"]',
    '["azure-openai"]',
    '["<ANTHROPIC_API_KEY>"]',
  ])("rejects invalid provider config before save/probe/decrypt: %s", async (config) => {
    if (config === undefined) delete process.env.CNA_BYO_AI_PROVIDERS;
    else process.env.CNA_BYO_AI_PROVIDERS = config;

    await expect(setByoApiKey("anthropic", "not-a-real-key")).rejects.toThrow("CNA_BYO_AI_PROVIDERS");
    await expect(probeByoApiKey("anthropic", "not-a-real-key")).rejects.toThrow("CNA_BYO_AI_PROVIDERS");
    await expect(getAcknowledgedByoKeyBlob("anthropic")).rejects.toThrow("CNA_BYO_AI_PROVIDERS");
    expect(db.appSetting.findMany).not.toHaveBeenCalled();
    expect(db.transaction).not.toHaveBeenCalled();

    // The observation records nothing for an invalid configuration (F2).
    await expect(observeByoConfig()).resolves.toEqual({
      epoch: null,
      changed: false,
      deletedAckValue: null,
      invalidConfiguration: "AiEngineConfigurationError",
    });
    expect(db.state.rows.size).toBe(0);
    expect(db.appSetting.findMany).not.toHaveBeenCalled();
  });

  it("keeps disallowed stored keys deletable for cleanup", async () => {
    seed(OPENAI_KEY, "openai-ciphertext");
    seed("ai.byo.openai.keyHint", "wxyz");
    await expect(clearByoApiKey("openai")).resolves.toEqual({ ackWithdrawn: false });
    expect(db.state.rows.has(OPENAI_KEY)).toBe(false);
    expect(db.state.rows.has("ai.byo.openai.keyHint")).toBe(false);
  });

  it("ignores the allowlist completely in SaaS mode", async () => {
    process.env.CNA_AI_MODE = "saas";
    process.env.CNA_BYO_AI_PROVIDERS = "not-json";
    await expect(getByoCredentialPresence()).rejects.toThrow("unavailable in saas mode");
    expect(db.appSetting.findMany).not.toHaveBeenCalled();
  });
});

describe("BYO key probe uses the pinned, time-bounded client (CORE #179, F-07/F-08)", () => {
  beforeEach(() => configure(["anthropic", "openai"]));

  it.each([
    ["anthropic", clients.createAnthropicClient],
    ["openai", clients.createOpenAiClient],
  ] as const)("probes %s through the factory with the probe budget", async (provider, factory) => {
    await probeByoApiKey(provider, "not-a-real-key");
    expect(factory).toHaveBeenCalledWith("not-a-real-key", BYO_PROBE_BUDGET);
    expect(clients.list).toHaveBeenCalledTimes(1);
  });
});

describe("credential version (CORE #179)", () => {
  // Canonical inputs pinned verbatim in BOTH tiers (the same strings are in
  // tests/unit/test_chat_byo_credentials.py).
  const CANONICAL_VECTORS: Array<{ name: string; providers: ByoProvider[]; blobs: Record<string, string>; canonical: string }> = [
    {
      name: "one provider with a stored key",
      providers: ["anthropic"],
      blobs: { [ANTHROPIC_KEY]: ANTHROPIC_BLOB },
      canonical: "anthropic:anthropic-ciphertext",
    },
    { name: "two providers, unsorted, no keys stored", providers: ["openai", "anthropic"], blobs: {}, canonical: "anthropic:\nopenai:" },
    {
      name: "duplicate providers, padded blob, one key missing",
      providers: ["openai", "anthropic", "openai"],
      blobs: { [OPENAI_KEY]: "  openai-ciphertext\n" },
      canonical: "anthropic:\nopenai:openai-ciphertext",
    },
  ];

  it.each(CANONICAL_VECTORS)("pins the cross-tier canonical input: $name", ({ providers, blobs, canonical }) => {
    const map = new Map(Object.entries(blobs));
    expect(byoCredentialVersionInput(providers, map)).toBe(canonical);
    expect(byoCredentialVersion(providers, map)).toBe(sha256(canonical));
  });
});

describe("configuration epoch: observation (CORE #318 item 1)", () => {
  it("records the configuration on first run, with a fresh token, and is idempotent", async () => {
    configure(["openai", "anthropic"], "d1");
    const first = await observeByoConfig();
    expect(epochRow()).toEqual({ epoch: first.epoch, providers: ["anthropic", "openai"], deployEpoch: "d1" });
    expect(first.deletedAckValue).toBeNull();

    const again = await observeByoConfig();
    expect(again).toEqual({ epoch: first.epoch, changed: false, deletedAckValue: null });
    expect(db.state.log).not.toContain(`update:${BYO_CONFIG_EPOCH_KEY}`);
    expect(audit.recordAuditEvent).not.toHaveBeenCalled();
  });

  it("runs under local lock and statement timeouts with the transaction bound", async () => {
    await observeByoConfig();
    expect(db.state.setConfigArgs).toEqual([[`${BYO_ACK_LOCK_TIMEOUT_MS}ms`, `${BYO_ACK_STATEMENT_TIMEOUT_MS}ms`]]);
    expect(db.state.transactionOptions).toEqual([{
      timeout: BYO_ACK_TRANSACTION_TIMEOUT_MS,
      isolationLevel: "ReadCommitted",
    }]);
    expect(db.state.log.slice(0, 5)).toEqual([
      "begin",
      "set_config",
      "lock:epoch-advisory",
      `insert:${BYO_CONFIG_EPOCH_KEY}`,
      `lock:${BYO_CONFIG_EPOCH_KEY}`,
    ]);
  });

  it("mints a new token for a changed configuration and deletes the ack bound to the old one", async () => {
    seed(ANTHROPIC_KEY, ANTHROPIC_BLOB);
    await confirm(await loadForm());
    const before = epochRow()!.epoch;

    configure(["anthropic", "openai"]);
    const result = await observeByoConfig();

    expect(result.changed).toBe(true);
    expect(result.epoch).not.toBe(before);
    expect(epochRow()).toMatchObject({ epoch: result.epoch, providers: ["anthropic", "openai"] });
    expect(ackRow()).toBeNull();
    expect(audit.recordAuditEvent).toHaveBeenCalledWith({
      action: "ai.byo-egress-ack.clear",
      actorId: null,
      actorEmail: null,
      actorRole: "system",
      targetType: "AppSetting",
      targetId: BYO_DATA_EGRESS_ACK_KEY,
      metadata: { reason: "provider-change", previousProviders: "anthropic", currentProviders: "anthropic,openai" },
    });
    expect(warn).toHaveBeenCalledWith("[byo-ack] data-egress acknowledgement withdrawn (provider-change)");
  });

  it("rewrites a malformed epoch row", async () => {
    seed(BYO_CONFIG_EPOCH_KEY, "{not json");
    const result = await observeByoConfig();
    expect(result.changed).toBe(true);
    expect(epochRow()).toEqual({ epoch: result.epoch, providers: ["anthropic"], deployEpoch: null });
  });

  it("voids and retires a legacy ack (no configEpoch) on first run, with an audit", async () => {
    seed(ANTHROPIC_KEY, ANTHROPIC_BLOB);
    seed(BYO_DATA_EGRESS_ACK_KEY, ackJson());

    await expect(getByoDataEgressAck()).resolves.toBeNull();

    expect(ackRow()).toBeNull();
    expect(epochRow()).toMatchObject({ providers: ["anthropic"] });
    expect(audit.recordAuditEvent).toHaveBeenCalledTimes(1);
    expect(audit.recordAuditEvent).toHaveBeenCalledWith(
      expect.objectContaining({
        metadata: { reason: "config-epoch-change", previousProviders: "anthropic", currentProviders: "anthropic" },
      }),
    );
  });

  it("voids and retires a legacy ack when the epoch row already records the configuration", async () => {
    seed(ANTHROPIC_KEY, ANTHROPIC_BLOB);
    await observeByoConfig();
    seed(BYO_DATA_EGRESS_ACK_KEY, ackJson());

    await expect(getByoDataEgressAck()).resolves.toBeNull();
    const result = await observeByoConfig();

    expect(result.changed).toBe(false);
    expect(result.deletedAckValue).toBe(ackJson());
    expect(ackRow()).toBeNull();
  });

  it("retires an ack whose configEpoch names an older epoch", async () => {
    await observeByoConfig();
    seed(BYO_DATA_EGRESS_ACK_KEY, ackJson({ configEpoch: "older-epoch" }));
    await expect(observeByoConfig()).resolves.toMatchObject({ changed: false, deletedAckValue: expect.any(String) });
    expect(ackRow()).toBeNull();
  });

  it("keeps an ack bound to the stored epoch", async () => {
    seed(ANTHROPIC_KEY, ANTHROPIC_BLOB);
    await confirm(await loadForm());
    const before = ackRow();
    await expect(observeByoConfig()).resolves.toMatchObject({ changed: false, deletedAckValue: null });
    expect(ackRow()).toEqual(before);
    expect(audit.recordAuditEvent).not.toHaveBeenCalled();
  });

  it("an invalid CNA_AI_CONFIG_EPOCH blocks BYO requests and records no configuration, in every mode (R7, F2)", async () => {
    seed(ANTHROPIC_KEY, ANTHROPIC_BLOB);
    const binding = { providers: ["anthropic" as const], credentialVersion: ANTHROPIC_VERSION, configEpoch: "e1" };
    for (const mode of [["anthropic"], "saas"] as const) {
      configure(mode === "saas" ? "saas" : [...mode], "has space");
      await expect(observeByoConfig()).resolves.toMatchObject({ epoch: null, invalidConfiguration: "AiEngineConfigurationError" });
    }
    // Withdraw-only: the epoch row is only locked, never inserted or written.
    expect(db.state.log.filter((entry) => !["begin", "commit", "set_config"].includes(entry))).toEqual([
      "lock:epoch-advisory",
      `lock:${BYO_CONFIG_EPOCH_KEY}`,
      `lock:${BYO_DATA_EGRESS_ACK_KEY}`,
      "lock:epoch-advisory",
      `lock:${BYO_CONFIG_EPOCH_KEY}`,
      `lock:${BYO_DATA_EGRESS_ACK_KEY}`,
    ]);
    const rowsBefore = new Map(db.state.rows);
    vi.clearAllMocks();

    configure(["anthropic"], "has space");
    await expect(getByoDataEgressAck()).rejects.toThrow("CNA_AI_CONFIG_EPOCH");
    await expect(getByoAdminState()).rejects.toThrow("CNA_AI_CONFIG_EPOCH");
    await expect(getAcknowledgedByoKeyBlob("anthropic")).rejects.toThrow("CNA_AI_CONFIG_EPOCH");
    await expect(getByoCredentialPresence()).rejects.toThrow("CNA_AI_CONFIG_EPOCH");
    await expect(setByoDataEgressAck("admin-1", null, binding)).rejects.toThrow("CNA_AI_CONFIG_EPOCH");
    await expect(clearByoDataEgressAck()).rejects.toThrow("CNA_AI_CONFIG_EPOCH");
    await expect(setByoApiKey("anthropic", "not-a-real-key", "admin-1", { probe: false })).rejects.toThrow(
      "CNA_AI_CONFIG_EPOCH",
    );

    expect(db.transaction).not.toHaveBeenCalled();
    expect(db.appSetting.findMany).not.toHaveBeenCalled();
    expect(db.state.rows).toEqual(rowsBefore);
    expect(epochRow()).toBeNull();
    expect(audit.recordAuditEvent).not.toHaveBeenCalled();
  });

  it.each([
    ["a malformed CNA_AI_CONFIG_EPOCH", () => configure(["anthropic"], "has space")],
    ["a malformed CNA_AI_CONFIG_EPOCH in saas mode", () => configure("saas", "semi;colon")],
    ["an invalid CNA_BYO_AI_PROVIDERS", () => {
      configure(["anthropic"]);
      process.env.CNA_BYO_AI_PROVIDERS = "not-json";
    }],
  ])("F2: %s withdraws the ack durably, records nothing, and A never accepts the old ack again", async (_name, invalidate) => {
    seed(ANTHROPIC_KEY, ANTHROPIC_BLOB);
    await confirm(await loadForm());
    const ackValue = db.state.rows.get(BYO_DATA_EGRESS_ACK_KEY)!.value;
    const storedBefore = epochRow()!;
    vi.clearAllMocks();
    db.state.log.length = 0;

    invalidate();
    await expect(observeByoConfig()).resolves.toEqual({
      epoch: null,
      changed: false,
      deletedAckValue: ackValue,
      invalidConfiguration: "AiEngineConfigurationError",
    });
    expect(ackRow()).toBeNull();
    // An ack was deleted: a fresh token for the same stored configuration
    // (R2), so forms loaded before the withdrawal are stale; the invalid
    // configuration itself is never recorded.
    const storedAfter = epochRow()!;
    expect(storedAfter.epoch).not.toBe(storedBefore.epoch);
    expect(storedAfter.providers).toEqual(storedBefore.providers);
    expect(storedAfter.deployEpoch).toBe(storedBefore.deployEpoch);
    const epochAfterWithdrawal = db.state.rows.get(BYO_CONFIG_EPOCH_KEY)!.value;
    expect(db.state.log).toEqual([
      "begin",
      "set_config",
      "lock:epoch-advisory",
      `lock:${BYO_CONFIG_EPOCH_KEY}`,
      `lock:${BYO_DATA_EGRESS_ACK_KEY}`,
      `delete:${BYO_DATA_EGRESS_ACK_KEY}`,
      `update:${BYO_CONFIG_EPOCH_KEY}`,
      "commit",
    ]);
    expect(audit.recordAuditEvent).toHaveBeenCalledTimes(1);
    expect(audit.recordAuditEvent).toHaveBeenCalledWith({
      action: "ai.byo-egress-ack.clear",
      actorId: null,
      actorEmail: null,
      actorRole: "system",
      targetType: "AppSetting",
      targetId: BYO_DATA_EGRESS_ACK_KEY,
      metadata: { reason: ACK_WITHDRAWN_BY_CONFIG_INVALID, previousProviders: "anthropic", currentProviders: "" },
    });

    // Nothing left to withdraw: no second audit and no token churn.
    db.state.log.length = 0;
    await expect(observeByoConfig()).resolves.toMatchObject({ deletedAckValue: null });
    expect(audit.recordAuditEvent).toHaveBeenCalledTimes(1);
    expect(db.state.rows.get(BYO_CONFIG_EPOCH_KEY)!.value).toBe(epochAfterWithdrawal);
    expect(db.state.log.some((entry) => entry.startsWith("update:") || entry.startsWith("insert:"))).toBe(false);

    // Back to valid A: the old consent is gone and needs a fresh decision.
    configure(["anthropic"]);
    expect(await getByoDataEgressAck()).toBeNull();
    expect((await getByoAdminState()).ack).toBeNull();
    await expect(getAcknowledgedByoKeyBlob("anthropic")).resolves.toEqual({ ack: null, encryptedKey: null });
  });

  it("F2: a form loaded under valid A before a config-invalid withdrawal is stale once A is valid again", async () => {
    seed(ANTHROPIC_KEY, ANTHROPIC_BLOB);
    await confirm(await loadForm());
    // A second admin loads the form under valid A (ack present, same token).
    const formBeforeWithdrawal = await loadForm();
    expect(formBeforeWithdrawal.configEpoch).toBe(epochRow()!.epoch);

    configure(["anthropic"], "has space");
    await expect(observeByoConfig()).resolves.toMatchObject({ invalidConfiguration: "AiEngineConfigurationError" });
    expect(ackRow()).toBeNull();

    configure(["anthropic"]);
    await expect(confirm(formBeforeWithdrawal, "admin-2")).rejects.toBeInstanceOf(ByoAckStaleError);
    expect(ackRow()).toBeNull();
    // A form loaded after the withdrawal confirms normally.
    await confirm(await loadForm(), "admin-2");
    await expect(getByoDataEgressAck()).resolves.toMatchObject({ actorId: "admin-2" });
  });

  it.each([
    ["no ack exists", () => {
      db.state.rows.delete(BYO_DATA_EGRESS_ACK_KEY);
    }],
    ["the epoch row is malformed", () => {
      db.state.rows.set(BYO_CONFIG_EPOCH_KEY, { value: "{not json", updatedBy: null });
    }],
    ["the epoch row is absent", () => {
      db.state.rows.delete(BYO_CONFIG_EPOCH_KEY);
    }],
  ])("F2: an invalid-config observation leaves the epoch row byte-identical when %s", async (_name, arrange) => {
    seed(ANTHROPIC_KEY, ANTHROPIC_BLOB);
    await confirm(await loadForm());
    arrange();
    const epochBefore = db.state.rows.get(BYO_CONFIG_EPOCH_KEY)?.value;
    const hadAck = db.state.rows.has(BYO_DATA_EGRESS_ACK_KEY);
    db.state.log.length = 0;

    configure(["anthropic"], "has space");
    await expect(observeByoConfig()).resolves.toMatchObject({
      epoch: null,
      deletedAckValue: hadAck ? expect.any(String) : null,
      invalidConfiguration: "AiEngineConfigurationError",
    });
    expect(ackRow()).toBeNull();
    expect(db.state.rows.get(BYO_CONFIG_EPOCH_KEY)?.value).toBe(epochBefore);
    expect(db.state.log.some((entry) => entry.startsWith("update:") || entry.startsWith("insert:"))).toBe(false);
  });

  it("keeps a key clear working under an invalid configuration without creating an epoch row", async () => {
    seed(ANTHROPIC_KEY, ANTHROPIC_BLOB);
    configure(["anthropic"], "has space");
    await expect(clearByoApiKey("anthropic")).resolves.toEqual({ ackWithdrawn: false });
    expect(db.state.rows.has(ANTHROPIC_KEY)).toBe(false);
    expect(epochRow()).toBeNull();
  });
});



describe("S1: a configuration change voids the ack for good (CORE #318)", () => {
  beforeEach(() => seed(ANTHROPIC_KEY, ANTHROPIC_BLOB));

  it("without a deploy epoch: A ack stays void after A -> A+B (observed at startup) -> A", async () => {
    await confirm(await loadForm());
    await expect(getByoDataEgressAck()).resolves.toMatchObject({ actorId: "admin-1" });

    configure(["anthropic", "openai"]);
    await observeByoConfig();
    configure(["anthropic"]);

    await expect(getByoDataEgressAck()).resolves.toBeNull();
    await expect(getAcknowledgedByoKeyBlob("anthropic")).resolves.toEqual({ ack: null, encryptedKey: null });
    expect(ackRow()).toBeNull();
  });

  it("without a deploy epoch: A ack stays void after A -> A+B (observed by a read) -> A", async () => {
    await confirm(await loadForm());

    configure(["anthropic", "openai"]);
    await expect(getByoDataEgressAck()).resolves.toBeNull();
    configure(["anthropic"]);

    await expect(getByoDataEgressAck()).resolves.toBeNull();
    expect(ackRow()).toBeNull();
  });

  it("even if the A ack row came back, it is bound to an epoch no longer stored", async () => {
    await confirm(await loadForm());
    const ackValue = db.state.rows.get(BYO_DATA_EGRESS_ACK_KEY)!.value;
    configure(["anthropic", "openai"]);
    await observeByoConfig();
    configure(["anthropic"]);
    await observeByoConfig();
    seed(BYO_DATA_EGRESS_ACK_KEY, ackValue);

    await expect(getByoDataEgressAck()).resolves.toBeNull();
  });

  it("with a deploy epoch: the ack is void after a deploy-epoch change with the same providers", async () => {
    configure(["anthropic"], "d1");
    await confirm(await loadForm());

    configure(["anthropic"], "d2");
    await expect(getByoDataEgressAck()).resolves.toBeNull();
    expect(ackRow()).toBeNull();
    expect(audit.recordAuditEvent).toHaveBeenCalledWith(
      expect.objectContaining({ metadata: expect.objectContaining({ reason: "config-epoch-change" }) }),
    );

    configure(["anthropic"], "d1");
    await expect(getByoDataEgressAck()).resolves.toBeNull();
  });

  it("with a deploy epoch: an A+B configuration never observed still voids the A ack (d1 -> d2 -> d3)", async () => {
    configure(["anthropic"], "d1");
    await confirm(await loadForm());
    // A+B ran under d2 only while the database was down: nothing recorded.
    configure(["anthropic"], "d3");
    await expect(getByoDataEgressAck()).resolves.toBeNull();
  });

  it("documented limit: without a deploy epoch an A+B never observed is undetectable", async () => {
    await confirm(await loadForm());
    // A+B ran only while the database was down, in processes that exited.
    await expect(getByoDataEgressAck()).resolves.toMatchObject({ actorId: "admin-1" });
  });
});

describe("S2: saas and the startup observation (CORE #318, R6)", () => {
  it("observation in saas mode records [] and voids the BYO ack", async () => {
    seed(ANTHROPIC_KEY, ANTHROPIC_BLOB);
    await confirm(await loadForm());

    configure("saas");
    await observeByoConfig();

    expect(epochRow()).toMatchObject({ providers: [], deployEpoch: null });
    expect(ackRow()).toBeNull();
    expect(audit.recordAuditEvent).toHaveBeenCalledWith(
      expect.objectContaining({
        metadata: { reason: "byo-disabled", previousProviders: "anthropic", currentProviders: "" },
      }),
    );
    await expect(getByoDataEgressAck()).rejects.toThrow("unavailable in saas mode");

    configure(["anthropic"]);
    await expect(getByoDataEgressAck()).resolves.toBeNull();
  });

  it("retries with backoff, one attempt in flight, then re-observes every 60 s for the life of the process (F3)", async () => {
    vi.useFakeTimers();
    const outcomes = [new Error("down"), new Error("down"), new Error("down"), null];
    const observe = vi.fn(async () => {
      const outcome = outcomes.shift();
      if (outcome) throw outcome;
    });
    const observer = createByoConfigObserver(observe);

    await expect(observer.start(1_000)).resolves.toBe(false);
    expect(observe).toHaveBeenCalledTimes(1);
    expect(warn).toHaveBeenCalledWith("[byo-ack] configuration observation failed, will retry:", "Error");

    await vi.advanceTimersByTimeAsync(BYO_OBSERVE_RETRY_INITIAL_MS - 1);
    expect(observe).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(observe).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(2 * BYO_OBSERVE_RETRY_INITIAL_MS - 1);
    expect(observe).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(1);
    expect(observe).toHaveBeenCalledTimes(3);
    await vi.advanceTimersByTimeAsync(4 * BYO_OBSERVE_RETRY_INITIAL_MS);
    expect(observe).toHaveBeenCalledTimes(4);
    expect(observer.observed).toBe(true);
    await expect(observer.start()).resolves.toBe(true);
    expect(observe).toHaveBeenCalledTimes(4);

    // Steady state: one observation per interval, and nothing logged.
    warn.mockClear();
    await vi.advanceTimersByTimeAsync(BYO_OBSERVE_REOBSERVE_INTERVAL_MS - 1);
    expect(observe).toHaveBeenCalledTimes(4);
    await vi.advanceTimersByTimeAsync(1);
    expect(observe).toHaveBeenCalledTimes(5);
    await vi.advanceTimersByTimeAsync(10 * BYO_OBSERVE_REOBSERVE_INTERVAL_MS);
    expect(observe).toHaveBeenCalledTimes(15);
    expect(warn).not.toHaveBeenCalled();
    observer.stop();
    await vi.advanceTimersByTimeAsync(10 * BYO_OBSERVE_REOBSERVE_INTERVAL_MS);
    expect(observe).toHaveBeenCalledTimes(15);
  });

  it("after a committed observation, a failure backs off from 5 s and the next success returns to the 60 s interval (F3)", async () => {
    vi.useFakeTimers();
    const outcomes: Array<Error | null> = [null, new Error("down"), new Error("down"), null, new Error("down"), null];
    const observe = vi.fn(async () => {
      const outcome = outcomes.shift() ?? null;
      if (outcome) throw outcome;
    });
    const observer = createByoConfigObserver(observe);

    await expect(observer.start(1_000)).resolves.toBe(true);
    await vi.advanceTimersByTimeAsync(BYO_OBSERVE_REOBSERVE_INTERVAL_MS);
    expect(observe).toHaveBeenCalledTimes(2); // fails
    expect(observer.observed).toBe(true);
    await vi.advanceTimersByTimeAsync(BYO_OBSERVE_RETRY_INITIAL_MS);
    expect(observe).toHaveBeenCalledTimes(3); // fails
    await vi.advanceTimersByTimeAsync(2 * BYO_OBSERVE_RETRY_INITIAL_MS);
    expect(observe).toHaveBeenCalledTimes(4); // succeeds
    // Back on the interval, not the backoff.
    await vi.advanceTimersByTimeAsync(4 * BYO_OBSERVE_RETRY_INITIAL_MS);
    expect(observe).toHaveBeenCalledTimes(4);
    await vi.advanceTimersByTimeAsync(BYO_OBSERVE_REOBSERVE_INTERVAL_MS - 4 * BYO_OBSERVE_RETRY_INITIAL_MS);
    expect(observe).toHaveBeenCalledTimes(5); // fails
    // The backoff restarted at 5 s after the success in between.
    await vi.advanceTimersByTimeAsync(BYO_OBSERVE_RETRY_INITIAL_MS);
    expect(observe).toHaveBeenCalledTimes(6);
    observer.stop();
  });

  it("caps the backoff at 300 s", async () => {
    vi.useFakeTimers();
    const observe = vi.fn(async () => {
      throw new Error("down");
    });
    const observer = createByoConfigObserver(observe);
    await observer.start(1_000);
    // 5, 10, 20, 40, 80, 160 s, then 300 s each.
    for (const delay of [5, 10, 20, 40, 80, 160, 300, 300]) {
      await vi.advanceTimersByTimeAsync(delay * 1_000);
    }
    expect(observe).toHaveBeenCalledTimes(9);
    await vi.advanceTimersByTimeAsync(BYO_OBSERVE_RETRY_MAX_MS - 1);
    expect(observe).toHaveBeenCalledTimes(9);
    await vi.advanceTimersByTimeAsync(1);
    expect(observe).toHaveBeenCalledTimes(10);
    observer.stop();
    await vi.advanceTimersByTimeAsync(BYO_OBSERVE_RETRY_MAX_MS * 2);
    expect(observe).toHaveBeenCalledTimes(10);
  });

  it("never starts a second attempt because a caller timed out", async () => {
    vi.useFakeTimers();
    let finish!: () => void;
    const observe = vi.fn(() => new Promise<void>((resolve) => (finish = resolve)));
    const observer = createByoConfigObserver(observe);

    const first = observer.start(1_000);
    await vi.advanceTimersByTimeAsync(1_000);
    await expect(first).resolves.toBe(false);
    expect(warn).toHaveBeenCalledWith("[byo-ack] startup configuration observation still running after 1000 ms");

    const second = observer.start(1_000);
    await vi.advanceTimersByTimeAsync(BYO_OBSERVE_RETRY_MAX_MS);
    expect(observe).toHaveBeenCalledTimes(1);

    finish();
    await expect(second).resolves.toBe(false);
    await vi.advanceTimersByTimeAsync(0);
    expect(observer.observed).toBe(true);
    expect(observe).toHaveBeenCalledTimes(1);
    observer.stop();
  });

  it("an invalid configuration counts as observed, re-runs the withdraw-only path every interval, and logs once (F2, F3)", async () => {
    vi.useFakeTimers();
    const observe = vi.fn(async () => ({
      epoch: null,
      changed: false,
      deletedAckValue: null,
      invalidConfiguration: "AiEngineConfigurationError",
    }));
    const observer = createByoConfigObserver(observe);
    await expect(observer.start(1_000)).resolves.toBe(true);
    expect(observer.observed).toBe(true);
    await vi.advanceTimersByTimeAsync(5 * BYO_OBSERVE_REOBSERVE_INTERVAL_MS);
    expect(observe).toHaveBeenCalledTimes(6);
    expect(warn).toHaveBeenCalledTimes(1);
    expect(warn).toHaveBeenCalledWith(
      "[byo-ack] configuration invalid; acknowledgement withdrawn, nothing recorded:",
      "AiEngineConfigurationError",
    );
    observer.stop();
  });

  it("F3: re-observation withdraws an ack another replica recorded under a different configuration", async () => {
    vi.useFakeTimers();
    seed(ANTHROPIC_KEY, ANTHROPIC_BLOB);
    // This replica runs saas and observes [].
    configure("saas");
    const observer = createByoConfigObserver();
    await expect(observer.start(1_000)).resolves.toBe(true);
    expect(epochRow()).toMatchObject({ providers: [] });

    // An overlapping byo-api replica observes A and an admin confirms there.
    configure(["anthropic"]);
    await confirm(await loadForm());
    const ackValue = db.state.rows.get(BYO_DATA_EGRESS_ACK_KEY)!.value;
    expect(await getByoDataEgressAck()).not.toBeNull();
    configure("saas");
    vi.clearAllMocks();

    await vi.advanceTimersByTimeAsync(BYO_OBSERVE_REOBSERVE_INTERVAL_MS - 1);
    expect(ackRow()).not.toBeNull();
    await vi.advanceTimersByTimeAsync(1);
    expect(ackRow()).toBeNull();
    expect(epochRow()).toMatchObject({ providers: [] });
    expect(audit.recordAuditEvent).toHaveBeenCalledTimes(1);
    expect(audit.recordAuditEvent).toHaveBeenCalledWith(
      expect.objectContaining({
        actorRole: "system",
        metadata: { reason: ACK_WITHDRAWN_BY_BYO_DISABLED, previousProviders: "anthropic", currentProviders: "" },
      }),
    );
    configure(["anthropic"]);
    expect(await getByoDataEgressAck()).toBeNull();
    configure("saas");
    expect(ackValue).toBeTruthy();

    // A failed re-observation backs off from 5 s; the success after it goes back to 60 s.
    vi.clearAllMocks();
    db.state.failTransactions = 1;
    await vi.advanceTimersByTimeAsync(BYO_OBSERVE_REOBSERVE_INTERVAL_MS);
    expect(db.transaction).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(BYO_OBSERVE_RETRY_INITIAL_MS);
    expect(db.transaction).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(2 * BYO_OBSERVE_RETRY_INITIAL_MS);
    expect(db.transaction).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(BYO_OBSERVE_REOBSERVE_INTERVAL_MS - 2 * BYO_OBSERVE_RETRY_INITIAL_MS);
    expect(db.transaction).toHaveBeenCalledTimes(3);
    observer.stop();
  });

  it("an observer that throws synchronously does not pin the in-flight guard", async () => {
    vi.useFakeTimers();
    let calls = 0;
    const observe = vi.fn((): Promise<unknown> => {
      calls += 1;
      if (calls <= 2) throw new Error("sync");
      return Promise.resolve();
    });
    const observer = createByoConfigObserver(observe);

    await expect(observer.start(1_000)).resolves.toBe(false);
    expect(observe).toHaveBeenCalledTimes(1);
    expect(warn).toHaveBeenCalledWith("[byo-ack] configuration observation failed, will retry:", "Error");

    // A direct later attempt launches a new observation...
    await expect(observer.start(1_000)).resolves.toBe(false);
    expect(observe).toHaveBeenCalledTimes(2);

    // ...and so does the scheduled retry (the second consecutive failure
    // doubled the backoff), which then commits.
    await vi.advanceTimersByTimeAsync(2 * BYO_OBSERVE_RETRY_INITIAL_MS);
    expect(observe).toHaveBeenCalledTimes(3);
    expect(observer.observed).toBe(true);
    observer.stop();
  });

  // The per-process observer is a module singleton, so this runs once.
  it("the startup hook observes in saas mode, retries after the database recovers, and never throws", async () => {
    vi.useFakeTimers();
    seed(BYO_DATA_EGRESS_ACK_KEY, ackJson());
    configure("saas");
    db.state.failTransactions = 2;

    await expect(startByoConfigObservation(1_000)).resolves.toBe(false);
    expect(warn).toHaveBeenCalledWith(
      "[byo-ack] configuration observation failed, will retry:",
      "DatabaseUnavailableError",
    );
    expect(epochRow()).toBeNull();

    await vi.advanceTimersByTimeAsync(BYO_OBSERVE_RETRY_INITIAL_MS);
    expect(epochRow()).toBeNull();
    await vi.advanceTimersByTimeAsync(2 * BYO_OBSERVE_RETRY_INITIAL_MS);
    expect(epochRow()).toMatchObject({ providers: [] });
    expect(ackRow()).toBeNull();
    expect(db.transaction).toHaveBeenCalledTimes(3);

    // It keeps observing (F3): one more transaction per interval, never a
    // second one in between.
    await vi.advanceTimersByTimeAsync(BYO_OBSERVE_REOBSERVE_INTERVAL_MS - 1);
    expect(db.transaction).toHaveBeenCalledTimes(3);
    await vi.advanceTimersByTimeAsync(1);
    expect(db.transaction).toHaveBeenCalledTimes(4);
    await expect(startByoConfigObservation(1_000)).resolves.toBe(true);
    expect(db.transaction).toHaveBeenCalledTimes(4);
  });
});

describe("reads (CORE #179, CORE #318)", () => {
  beforeEach(() => seed(ANTHROPIC_KEY, ANTHROPIC_BLOB));

  it("reads the ack, the epoch row and every allowed key blob in one query", async () => {
    await observeByoConfig();
    vi.clearAllMocks();
    await getByoDataEgressAck();
    expect(db.appSetting.findMany).toHaveBeenCalledTimes(1);
    expect(db.appSetting.findMany).toHaveBeenCalledWith(
      expect.objectContaining({
        where: { key: { in: [BYO_DATA_EGRESS_ACK_KEY, BYO_CONFIG_EPOCH_KEY, ANTHROPIC_KEY] } },
      }),
    );
    expect(db.transaction).not.toHaveBeenCalled();
  });

  it("builds the admin hint, ack and binding from one read of the same rows", async () => {
    seed("ai.byo.anthropic.keyHint", "abcd");
    await confirm(await loadForm());
    vi.clearAllMocks();

    const state = await getByoAdminState();

    expect(db.appSetting.findMany).toHaveBeenCalledTimes(1);
    expect(db.appSetting.findMany).toHaveBeenCalledWith(
      expect.objectContaining({
        where: {
          key: {
            in: [
              BYO_DATA_EGRESS_ACK_KEY,
              BYO_CONFIG_EPOCH_KEY,
              ANTHROPIC_KEY,
              "ai.byo.anthropic.keyHint",
              "ai.byo.anthropic.model",
            ],
          },
        },
      }),
    );
    expect(state.presence.anthropic).toEqual({ configured: true, hint: "abcd", model: null });
    expect(state.binding).toEqual({
      providers: ["anthropic"],
      credentialVersion: ANTHROPIC_VERSION,
      configEpoch: epochRow()!.epoch,
    });
    expect(state.ack).toEqual({
      actorId: "admin-1",
      actorEmail: "admin-1@example.test",
      acknowledgedAt: expect.any(String),
      providers: ["anthropic"],
      credentialVersion: ANTHROPIC_VERSION,
      configEpoch: epochRow()!.epoch,
    });
  });

  it("observes an absent or changed configuration on read and refuses the ack for that read", async () => {
    // A valid-looking ack bound to an epoch row that does not record the current config.
    seed(BYO_CONFIG_EPOCH_KEY, JSON.stringify({ epoch: "e1", providers: ["openai"], deployEpoch: null }));
    seed(BYO_DATA_EGRESS_ACK_KEY, ackJson({ configEpoch: "e1" }));

    const state = await getByoAdminState();

    expect(state.ack).toBeNull();
    expect(epochRow()).toMatchObject({ providers: ["anthropic"] });
    expect(state.binding.configEpoch).toBe(epochRow()!.epoch);
    expect(ackRow()).toBeNull();
  });

  it("refuses the ack, and logs the error class only, when the read's observation fails", async () => {
    seed(BYO_DATA_EGRESS_ACK_KEY, ackJson({ configEpoch: "e1" }));
    db.state.failTransactions = 1;

    const state = await getByoAdminState();

    expect(state.ack).toBeNull();
    expect(state.binding.configEpoch).toBe("");
    expect(warn).toHaveBeenCalledWith("[byo-ack] configuration observation failed:", "DatabaseUnavailableError");
    // A form built on the failed read cannot be confirmed.
    await expect(confirm(state.binding)).rejects.toBeInstanceOf(ByoAckStaleError);
  });

  it("voids an acknowledgement once the stored key blob changes", async () => {
    await confirm(await loadForm());
    seed(ANTHROPIC_KEY, "replacement-ciphertext");
    await expect(getByoDataEgressAck()).resolves.toBeNull();
    await expect(getAcknowledgedByoKeyBlob("anthropic")).resolves.toEqual({ ack: null, encryptedKey: null });
  });

  it("returns the key blob only from the snapshot whose ack covers it", async () => {
    await confirm(await loadForm());
    await expect(getAcknowledgedByoKeyBlob("anthropic")).resolves.toMatchObject({ encryptedKey: ANTHROPIC_BLOB });
  });

  it("accepts the same provider set in any stored order", async () => {
    configure(["openai", "anthropic"]);
    await observeByoConfig();
    const epoch = epochRow()!.epoch;
    seed(
      BYO_DATA_EGRESS_ACK_KEY,
      ackJson({ providers: ["openai", "anthropic"], credentialVersion: sha256(`anthropic:${ANTHROPIC_BLOB}\nopenai:`), configEpoch: epoch }),
    );
    await expect(getByoDataEgressAck()).resolves.toMatchObject({ providers: ["anthropic", "openai"] });
  });

  it.each([
    "",
    "yes",
    "[]",
    '{"actorId":""}',
    '{"actorId":"a"}',
    '{"actorId":"a","acknowledgedAt":"2026-01-02T03:04:05.000Z"}',
    '{"actorId":"a","acknowledgedAt":"2026-01-02T03:04:05.000Z","providers":"anthropic"}',
    '{"actorId":"a","acknowledgedAt":"2026-01-02T03:04:05.000Z","providers":[1]}',
    '{"actorId":"a","acknowledgedAt":"2026-01-02T03:04:05.000Z","providers":["anthropic"]}',
  ])("treats a malformed ack row as not acknowledged: %s", async (value) => {
    await observeByoConfig();
    seed(BYO_DATA_EGRESS_ACK_KEY, value);
    await expect(getByoDataEgressAck()).resolves.toBeNull();
  });

  it("treats an ack without a configEpoch as not acknowledged even when everything else matches", async () => {
    await observeByoConfig();
    seed(BYO_DATA_EGRESS_ACK_KEY, ackJson());
    await expect(getByoDataEgressAck()).resolves.toBeNull();
    seed(BYO_DATA_EGRESS_ACK_KEY, ackJson({ configEpoch: epochRow()!.epoch }));
    await expect(getByoDataEgressAck()).resolves.toMatchObject({ configEpoch: epochRow()!.epoch });
  });

  it("is unavailable in saas mode", async () => {
    configure("saas");
    const binding = { providers: ["anthropic" as const], credentialVersion: ANTHROPIC_VERSION, configEpoch: "e1" };
    await expect(getByoDataEgressAck()).rejects.toThrow("unavailable in saas mode");
    await expect(setByoDataEgressAck("admin-1", null, binding)).rejects.toThrow("unavailable in saas mode");
    await expect(clearByoDataEgressAck()).rejects.toThrow("unavailable in saas mode");
    expect(db.appSetting.findMany).not.toHaveBeenCalled();
    expect(db.transaction).not.toHaveBeenCalled();
  });
});

describe("recording consent (CORE #318, R1)", () => {
  beforeEach(() => seed(ANTHROPIC_KEY, ANTHROPIC_BLOB));

  it("records the acting admin, timestamp, credential version and configuration epoch", async () => {
    const binding = await loadForm();
    const now = new Date("2026-01-02T03:04:05.000Z");
    const ack = await setByoDataEgressAck("admin-1", "admin@example.test", binding, now);

    expect(ack).toEqual({
      actorId: "admin-1",
      actorEmail: "admin@example.test",
      acknowledgedAt: "2026-01-02T03:04:05.000Z",
      providers: ["anthropic"],
      credentialVersion: ANTHROPIC_VERSION,
      configEpoch: epochRow()!.epoch,
    });
    expect(db.state.rows.get(BYO_DATA_EGRESS_ACK_KEY)).toEqual({ value: JSON.stringify(ack), updatedBy: "admin-1" });
  });

  it("observes in its own transaction, then locks epoch -> keys -> ack before writing (R4)", async () => {
    const binding = await loadForm();
    db.state.log.length = 0;
    await confirm(binding);

    const confirmTx = db.state.log.slice(db.state.log.lastIndexOf("begin"));
    expect(db.state.log.filter((entry) => entry === "begin")).toHaveLength(2);
    expect(confirmTx).toEqual([
      "begin",
      "set_config",
      "lock:epoch-advisory",
      `lock:${BYO_CONFIG_EPOCH_KEY}`,
      `share:${ANTHROPIC_KEY}`,
      `lock:${BYO_DATA_EGRESS_ACK_KEY}`,
      `insert:${BYO_DATA_EGRESS_ACK_KEY}`,
      "commit",
    ]);
  });

  it("replaces an existing ack guarded by the value it locked", async () => {
    await confirm(await loadForm(), "admin-1");
    await confirm(await loadForm(), "admin-2");
    expect(ackRow()).toMatchObject({ actorId: "admin-2" });
    expect(db.state.log).toContain(`update:${BYO_DATA_EGRESS_ACK_KEY}`);
  });

  it("requires an actor", async () => {
    await expect(setByoDataEgressAck(" ", null, await loadForm())).rejects.toThrow("An acknowledging admin is required.");
  });

  it.each([
    ["a key that changed after the page loaded", { credentialVersion: sha256("anthropic:other") }],
    ["an empty credential version", { credentialVersion: "" }],
    ["a provider set other than the one displayed", { providers: ["anthropic", "openai"] as ByoProvider[] }],
    ["an empty configuration epoch", { configEpoch: "" }],
    ["another configuration epoch", { configEpoch: "not-the-stored-epoch" }],
  ])("refuses an ack for %s and writes nothing", async (_name, override) => {
    const binding = { ...(await loadForm()), ...override };
    await expect(confirm(binding)).rejects.toThrow(BYO_ACK_STALE_MESSAGE);
    expect(ackRow()).toBeNull();
  });

  it("S3: a confirm after a concurrent observation (A -> A+B -> A elsewhere) is stale", async () => {
    const binding = await loadForm();
    configure(["anthropic", "openai"]);
    await observeByoConfig();
    configure(["anthropic"]);
    await observeByoConfig();

    await expect(confirm(binding)).rejects.toBeInstanceOf(ByoAckStaleError);
    expect(ackRow()).toBeNull();
  });

  it("S3: a confirm is stale when another replica re-records the configuration between its two transactions", async () => {
    const binding = await loadForm();
    const otherReplicaEpoch = "other-replica-epoch";
    // Confirm's own observation commits first; then another replica records
    // A+B (new token) before the confirm transaction locks the row.
    db.state.beforeNextTransaction.push(
      () => {},
      () => seed(BYO_CONFIG_EPOCH_KEY, JSON.stringify({ epoch: otherReplicaEpoch, providers: ["anthropic", "openai"], deployEpoch: null })),
    );

    await expect(confirm(binding)).rejects.toBeInstanceOf(ByoAckStaleError);
    expect(ackRow()).toBeNull();
    expect(epochRow()!.epoch).toBe(otherReplicaEpoch);
  });

  it("R1: refuses when the locked epoch row does not record this process's configuration, even with the same token", async () => {
    const binding = await loadForm();
    db.state.beforeNextTransaction.push(
      () => {},
      () =>
        seed(
          BYO_CONFIG_EPOCH_KEY,
          JSON.stringify({ epoch: binding.configEpoch, providers: ["anthropic", "openai"], deployEpoch: null }),
        ),
    );

    await expect(confirm(binding)).rejects.toBeInstanceOf(ByoAckStaleError);
    expect(ackRow()).toBeNull();
  });

  it("S3: a rejected confirm keeps the withdrawal its observation committed, and its audit", async () => {
    // Another replica recorded A+B and an ack bound to it; this one runs A
    // and its admin submits a form rendered under A+B.
    configure(["anthropic", "openai"]);
    seed(OPENAI_KEY, "openai-ciphertext");
    const staleBinding = await loadForm();
    await confirm(staleBinding);
    const abEpoch = epochRow()!.epoch;
    configure(["anthropic"]);

    await expect(confirm(staleBinding)).rejects.toBeInstanceOf(ByoAckStaleError);

    expect(ackRow()).toBeNull();
    expect(epochRow()).toMatchObject({ providers: ["anthropic"] });
    expect(epochRow()!.epoch).not.toBe(abEpoch);
    expect(db.state.log.filter((entry) => entry === "commit").length).toBeGreaterThanOrEqual(1);
    expect(audit.recordAuditEvent).toHaveBeenCalledWith(
      expect.objectContaining({
        metadata: { reason: "provider-change", previousProviders: "anthropic,openai", currentProviders: "anthropic" },
      }),
    );
  });

  it("S3/R2: a second admin's form loaded before a clear is stale", async () => {
    const formOfAdmin2 = await loadForm();
    await confirm(await loadForm(), "admin-1");
    await clearByoDataEgressAck();

    await expect(confirm(formOfAdmin2, "admin-2")).rejects.toBeInstanceOf(ByoAckStaleError);
    expect(ackRow()).toBeNull();
  });

  it("S3/R2: clearing an absent ack still mints a new epoch for the same configuration", async () => {
    const before = await loadForm();
    const stored = epochRow()!;
    await clearByoDataEgressAck();
    expect(epochRow()).toEqual({ ...stored, epoch: expect.any(String) });
    expect(epochRow()!.epoch).not.toBe(stored.epoch);
    await expect(confirm(before)).rejects.toBeInstanceOf(ByoAckStaleError);
  });

  it("R2: clearing creates the epoch row when it is absent", async () => {
    await clearByoDataEgressAck();
    expect(epochRow()).toMatchObject({ providers: ["anthropic"], deployEpoch: null });
  });
});

describe("key changes withdraw the ack and mint an epoch (CORE #179 M-2, CORE #318 R2)", () => {
  beforeEach(() => seed(ANTHROPIC_KEY, ANTHROPIC_BLOB));

  it("saving a key deletes the ack and mints in one transaction, epoch -> key -> ack", async () => {
    const binding = await loadForm();
    await confirm(binding);
    const before = epochRow()!.epoch;
    db.state.log.length = 0;

    await expect(setByoApiKey("anthropic", "not-a-real-key", "admin-1", { probe: false })).resolves.toEqual({
      ackWithdrawn: true,
    });

    expect(db.state.log).toEqual([
      "begin",
      "set_config",
      "lock:epoch-advisory",
      `insert:${BYO_CONFIG_EPOCH_KEY}`,
      `lock:${BYO_CONFIG_EPOCH_KEY}`,
      `update:${BYO_CONFIG_EPOCH_KEY}`,
      `upsert:${ANTHROPIC_KEY}`,
      "upsert:ai.byo.anthropic.keyHint",
      `deleteMany:${BYO_DATA_EGRESS_ACK_KEY}`,
      "commit",
    ]);
    expect(epochRow()!.epoch).not.toBe(before);
    expect(ackRow()).toBeNull();
    await expect(confirm(binding)).rejects.toBeInstanceOf(ByoAckStaleError);
  });

  it("clearing a key deletes the ack and mints", async () => {
    await confirm(await loadForm());
    const before = epochRow()!.epoch;
    await expect(clearByoApiKey("anthropic")).resolves.toEqual({ ackWithdrawn: true });
    expect(epochRow()!.epoch).not.toBe(before);
    expect(ackRow()).toBeNull();
    expect(db.state.rows.has(ANTHROPIC_KEY)).toBe(false);
  });

  it("reports no withdrawal when no acknowledgement was recorded, and still mints", async () => {
    await observeByoConfig();
    const before = epochRow()!.epoch;
    await expect(setByoApiKey("anthropic", "not-a-real-key", "admin-1", { probe: false })).resolves.toEqual({
      ackWithdrawn: false,
    });
    expect(epochRow()!.epoch).not.toBe(before);
  });

  it("an ack recorded against the old key is refused after a key save", async () => {
    await confirm(await loadForm());
    await setByoApiKey("anthropic", "not-a-real-key", "admin-1", { probe: false });
    await expect(getByoDataEgressAck()).resolves.toBeNull();
  });
});
