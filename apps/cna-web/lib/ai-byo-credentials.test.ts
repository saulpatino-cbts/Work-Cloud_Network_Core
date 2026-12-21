import { createHash } from "node:crypto";

import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("./crypto", () => ({
  encrypt: vi.fn((value: string) => `sealed(${value.length})`),
  decrypt: vi.fn(),
}));

vi.mock("./prisma", () => ({
  prisma: {
    appSetting: {
      create: vi.fn(),
      deleteMany: vi.fn(),
      findMany: vi.fn(),
      findUnique: vi.fn(),
      updateMany: vi.fn(),
      upsert: vi.fn(),
    },
    $transaction: vi.fn(),
    $queryRaw: vi.fn(),
  },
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

import { prisma } from "./prisma";
import { BYO_PROBE_BUDGET } from "./ai-provider-clients";
import type { ByoProvider } from "./ai-engine-rules";

import {
  BYO_ACK_WITHDRAW_ATTEMPTS,
  BYO_ACK_STALE_MESSAGE,
  BYO_DATA_EGRESS_ACK_KEY,
  ByoAckStaleError,
  byoAckProviderSetChanged,
  byoCredentialVersion,
  byoCredentialVersionInput,
  clearByoApiKey,
  clearByoDataEgressAck,
  getAcknowledgedByoKeyBlob,
  getByoAdminState,
  getByoCredentialPresence,
  getByoDataEgressAck,
  probeByoApiKey,
  setByoApiKey,
  setByoDataEgressAck,
  withdrawByoAckForChangedProviders,
  withdrawByoAckOnStartup,
} from "./ai-byo-credentials";

const appSetting = vi.mocked(prisma.appSetting);

describe("BYO credential allowlist enforcement", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    process.env.CNA_AI_MODE = "byo-api";
    process.env.CNA_BYO_AI_PROVIDERS = '["anthropic"]';
  });

  it("only retrieves settings for enabled providers", async () => {
    appSetting.findMany.mockResolvedValue([]);

    await getByoCredentialPresence();

    expect(appSetting.findMany).toHaveBeenCalledWith(
      expect.objectContaining({
        where: { key: { in: ["ai.byo.anthropic.apiKey", "ai.byo.anthropic.keyHint", "ai.byo.anthropic.model"] } },
      }),
    );
  });

  it("blocks disallowed key retrieval and probing before DB or SDK access", async () => {
    await expect(getAcknowledgedByoKeyBlob("openai")).rejects.toThrow(
      "openai is not enabled by CNA_BYO_AI_PROVIDERS",
    );
    await expect(probeByoApiKey("openai", "not-a-real-key")).rejects.toThrow(
      "openai is not enabled by CNA_BYO_AI_PROVIDERS",
    );
    await expect(setByoApiKey("openai", "not-a-real-key")).rejects.toThrow(
      "openai is not enabled by CNA_BYO_AI_PROVIDERS",
    );
    expect(appSetting.findMany).not.toHaveBeenCalled();
    expect(appSetting.findUnique).not.toHaveBeenCalled();
    expect(prisma.$transaction).not.toHaveBeenCalled();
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

    await expect(setByoApiKey("anthropic", "not-a-real-key")).rejects.toThrow(
      "CNA_BYO_AI_PROVIDERS",
    );
    await expect(probeByoApiKey("anthropic", "not-a-real-key")).rejects.toThrow(
      "CNA_BYO_AI_PROVIDERS",
    );
    await expect(getAcknowledgedByoKeyBlob("anthropic")).rejects.toThrow(
      "CNA_BYO_AI_PROVIDERS",
    );
    expect(appSetting.findMany).not.toHaveBeenCalled();
    expect(appSetting.findUnique).not.toHaveBeenCalled();
    expect(prisma.$transaction).not.toHaveBeenCalled();
  });

  it("keeps disallowed stored keys deletable for cleanup", async () => {
    vi.mocked(prisma.$transaction).mockResolvedValue([{ count: 2 }, { count: 0 }] as never);

    await expect(clearByoApiKey("openai")).resolves.toEqual({ ackWithdrawn: false });

    expect(appSetting.deleteMany).toHaveBeenCalledWith({
      where: { key: { in: ["ai.byo.openai.apiKey", "ai.byo.openai.keyHint"] } },
    });
    expect(appSetting.deleteMany).toHaveBeenCalledWith({ where: { key: "ai.byo.dataEgressAck" } });
  });

  it("reports when clearing a key withdrew a recorded acknowledgement (CORE #179, R-2)", async () => {
    vi.mocked(prisma.$transaction).mockResolvedValue([{ count: 2 }, { count: 1 }] as never);

    await expect(clearByoApiKey("anthropic")).resolves.toEqual({ ackWithdrawn: true });
  });

  it("withdraws the data-egress acknowledgement when a key is saved (CORE #179, M-2)", async () => {
    vi.mocked(prisma.$transaction).mockResolvedValue([{}, {}, { count: 1 }] as never);

    await expect(
      setByoApiKey("anthropic", "not-a-real-key", "admin-1", { probe: false }),
    ).resolves.toEqual({ ackWithdrawn: true });

    expect(prisma.$transaction).toHaveBeenCalledTimes(1);
    expect(vi.mocked(prisma.$transaction).mock.calls[0][0]).toHaveLength(3);
    expect(appSetting.deleteMany).toHaveBeenCalledWith({ where: { key: "ai.byo.dataEgressAck" } });
  });

  it("reports no withdrawal when no acknowledgement was recorded", async () => {
    vi.mocked(prisma.$transaction).mockResolvedValue([{}, {}, { count: 0 }] as never);

    await expect(
      setByoApiKey("anthropic", "not-a-real-key", "admin-1", { probe: false }),
    ).resolves.toEqual({ ackWithdrawn: false });
  });

  it("ignores the allowlist completely in SaaS mode", async () => {
    process.env.CNA_AI_MODE = "saas";
    process.env.CNA_BYO_AI_PROVIDERS = "not-json";

    await expect(getByoCredentialPresence()).rejects.toThrow("unavailable in saas mode");
    expect(appSetting.findMany).not.toHaveBeenCalled();
  });
});

describe("BYO key probe uses the pinned, time-bounded client (CORE #179, F-07/F-08)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    process.env.CNA_AI_MODE = "byo-api";
    process.env.CNA_BYO_AI_PROVIDERS = '["anthropic","openai"]';
  });

  it.each([
    ["anthropic", clients.createAnthropicClient],
    ["openai", clients.createOpenAiClient],
  ] as const)("probes %s through the factory with the probe budget", async (provider, factory) => {
    await probeByoApiKey(provider, "not-a-real-key");
    expect(factory).toHaveBeenCalledWith("not-a-real-key", BYO_PROBE_BUDGET);
    expect(clients.list).toHaveBeenCalledTimes(1);
  });
});

describe("BYO data-egress acknowledgement store (CORE #179, F-01)", () => {
  // Shared credential-version vector: tests/unit/test_chat_byo_credentials.py
  // pins the same canonical input for the cna-api side.
  const VERSION_INPUT_ANTHROPIC = "anthropic:anthropic-ciphertext";
  const ANTHROPIC_BLOB = "anthropic-ciphertext";
  const sha256 = (value: string) => createHash("sha256").update(value, "utf8").digest("hex");
  const ANTHROPIC_VERSION = sha256(VERSION_INPUT_ANTHROPIC);
  // Canonical inputs pinned verbatim in BOTH tiers (the same strings are in
  // tests/unit/test_chat_byo_credentials.py): unique sorted providers, blob
  // trimmed, missing key = empty value, newline-joined.
  const CANONICAL_VECTORS: Array<{
    name: string;
    providers: ByoProvider[];
    blobs: Record<string, string>;
    canonical: string;
  }> = [
    {
      name: "one provider with a stored key",
      providers: ["anthropic"],
      blobs: { "ai.byo.anthropic.apiKey": ANTHROPIC_BLOB },
      canonical: "anthropic:anthropic-ciphertext",
    },
    {
      name: "two providers, unsorted, no keys stored",
      providers: ["openai", "anthropic"],
      blobs: {},
      canonical: "anthropic:\nopenai:",
    },
    {
      name: "duplicate providers, padded blob, one key missing",
      providers: ["openai", "anthropic", "openai"],
      blobs: { "ai.byo.openai.apiKey": "  openai-ciphertext\n" },
      canonical: "anthropic:\nopenai:openai-ciphertext",
    },
  ];

  function ackJson(providers: unknown, credentialVersion?: string, extra: Record<string, unknown> = {}) {
    return JSON.stringify({
      actorId: "admin-1",
      actorEmail: null,
      acknowledgedAt: "2026-01-02T03:04:05.000Z",
      providers,
      ...(credentialVersion === undefined ? {} : { credentialVersion }),
      ...extra,
    });
  }

  /** Rows returned by the single snapshot query. */
  function stored(ack: string | null, blobs: Record<string, string> = { anthropic: ANTHROPIC_BLOB }) {
    const rows = Object.entries(blobs).map(([provider, value]) => ({ key: `ai.byo.${provider}.apiKey`, value }));
    if (ack !== null) rows.push({ key: "ai.byo.dataEgressAck", value: ack, updatedAt: ACK_UPDATED_AT } as never);
    appSetting.findMany.mockResolvedValue(rows as never);
  }
  const ACK_UPDATED_AT = new Date("2026-01-02T03:04:05.000Z");

  beforeEach(() => {
    vi.clearAllMocks();
    process.env.CNA_AI_MODE = "byo-api";
    process.env.CNA_BYO_AI_PROVIDERS = '["anthropic"]';
  });

  it("matches the shared credential-version vector", () => {
    expect(byoCredentialVersion(["anthropic"], new Map([["ai.byo.anthropic.apiKey", ANTHROPIC_BLOB]]))).toBe(
      ANTHROPIC_VERSION,
    );
    expect(byoCredentialVersion(["openai", "anthropic"], new Map())).toBe(sha256("anthropic:\nopenai:"));
  });

  it.each(CANONICAL_VECTORS)("pins the cross-tier canonical input: $name", ({ providers, blobs, canonical }) => {
    const map = new Map(Object.entries(blobs));
    expect(byoCredentialVersionInput(providers, map)).toBe(canonical);
    expect(byoCredentialVersion(providers, map)).toBe(sha256(canonical));
  });

  it("reads the ack and every allowed key blob in one query", async () => {
    stored(null);
    await getByoDataEgressAck();
    expect(appSetting.findMany).toHaveBeenCalledTimes(1);
    expect(appSetting.findMany).toHaveBeenCalledWith(
      expect.objectContaining({
        where: { key: { in: ["ai.byo.dataEgressAck", "ai.byo.anthropic.apiKey"] } },
      }),
    );
    expect(appSetting.findUnique).not.toHaveBeenCalled();
  });

  it("records the acting admin, timestamp and credential version under the shared key", async () => {
    stored(null);
    const now = new Date("2026-01-02T03:04:05.000Z");
    const ack = await setByoDataEgressAck(
      "admin-1",
      "admin@example.test",
      { providers: ["anthropic"], credentialVersion: ANTHROPIC_VERSION },
      now,
    );

    expect(ack).toEqual({
      actorId: "admin-1",
      actorEmail: "admin@example.test",
      acknowledgedAt: "2026-01-02T03:04:05.000Z",
      providers: ["anthropic"],
      credentialVersion: ANTHROPIC_VERSION,
    });
    const value = JSON.stringify(ack);
    // No ack row in the snapshot: create only, never an upsert.
    expect(appSetting.create).toHaveBeenCalledWith({
      data: { key: "ai.byo.dataEgressAck", value, updatedBy: "admin-1" },
    });
    expect(appSetting.upsert).not.toHaveBeenCalled();
    expect(appSetting.updateMany).not.toHaveBeenCalled();
    expect(BYO_DATA_EGRESS_ACK_KEY).toBe("ai.byo.dataEgressAck");
  });

  describe("recording consent is a compare-and-set on the snapshot's ack row (PR #305 review)", () => {
    const binding = { providers: ["anthropic" as const], credentialVersion: ANTHROPIC_VERSION };

    it("replaces an existing ack only where its value and updatedAt still match the snapshot", async () => {
      const previous = ackJson(["anthropic"], ANTHROPIC_VERSION, { actorId: "admin-0" });
      stored(previous);
      appSetting.updateMany.mockResolvedValue({ count: 1 });

      await setByoDataEgressAck("admin-1", null, binding);

      expect(appSetting.updateMany).toHaveBeenCalledWith({
        where: { key: "ai.byo.dataEgressAck", value: previous, updatedAt: ACK_UPDATED_AT },
        data: { value: expect.any(String), updatedBy: "admin-1" },
      });
      expect(appSetting.create).not.toHaveBeenCalled();
      expect(appSetting.upsert).not.toHaveBeenCalled();
    });

    it("refuses when a clear lands between the snapshot read and the write", async () => {
      // In-memory ack row: the snapshot sees it, then clearByoDataEgressAck
      // removes it before this confirmation writes.
      const table = new Map<string, { value: string; updatedAt: Date }>([
        ["ai.byo.dataEgressAck", { value: ackJson(["anthropic"], ANTHROPIC_VERSION), updatedAt: ACK_UPDATED_AT }],
      ]);
      appSetting.findMany.mockImplementation((async () => {
        const rows = [{ key: "ai.byo.anthropic.apiKey", value: ANTHROPIC_BLOB }] as Array<Record<string, unknown>>;
        const ack = table.get("ai.byo.dataEgressAck");
        if (ack) rows.push({ key: "ai.byo.dataEgressAck", ...ack });
        // The admin's withdrawal commits right after this read.
        await clearByoDataEgressAck();
        return rows;
      }) as never);
      appSetting.deleteMany.mockImplementation((async ({ where }: { where: { key: string } }) => ({
        count: table.delete(where.key) ? 1 : 0,
      })) as never);
      appSetting.updateMany.mockImplementation((async ({
        where,
        data,
      }: {
        where: { key: string; value: string; updatedAt: Date };
        data: { value: string };
      }) => {
        const row = table.get(where.key);
        if (!row || row.value !== where.value || row.updatedAt !== where.updatedAt) return { count: 0 };
        table.set(where.key, { value: data.value, updatedAt: new Date() });
        return { count: 1 };
      }) as never);
      appSetting.upsert.mockImplementation((async ({ where, create }: { where: { key: string }; create: { value: string } }) =>
        table.set(where.key, { value: create.value, updatedAt: new Date() })) as never);

      await expect(setByoDataEgressAck("admin-1", null, binding)).rejects.toThrow(BYO_ACK_STALE_MESSAGE);
      expect(table.has("ai.byo.dataEgressAck")).toBe(false);
    });

    it("refuses when another ack was created after a snapshot that had none (P2002)", async () => {
      stored(null);
      appSetting.create.mockRejectedValue(Object.assign(new Error("Unique constraint failed"), { code: "P2002" }));

      await expect(setByoDataEgressAck("admin-1", null, binding)).rejects.toBeInstanceOf(ByoAckStaleError);
      expect(appSetting.upsert).not.toHaveBeenCalled();
    });

    it("rethrows a create failure that is not a conflict", async () => {
      stored(null);
      appSetting.create.mockRejectedValue(new Error("connection reset"));

      await expect(setByoDataEgressAck("admin-1", null, binding)).rejects.toThrow("connection reset");
    });
  });

  it("requires an actor", async () => {
    stored(null);
    await expect(
      setByoDataEgressAck(" ", null, { providers: ["anthropic"], credentialVersion: ANTHROPIC_VERSION }),
    ).rejects.toThrow("acknowledging admin");
    expect(appSetting.upsert).not.toHaveBeenCalled();
  });

  it("refuses an ack for a key that changed after the page loaded", async () => {
    stored(null, { anthropic: "replacement-ciphertext" });
    await expect(
      setByoDataEgressAck("admin-1", null, { providers: ["anthropic"], credentialVersion: ANTHROPIC_VERSION }),
    ).rejects.toBeInstanceOf(ByoAckStaleError);
    expect(appSetting.upsert).not.toHaveBeenCalled();
  });

  it("refuses an ack for a provider set other than the one displayed", async () => {
    process.env.CNA_BYO_AI_PROVIDERS = '["anthropic","openai"]';
    stored(null);
    const { binding: current } = await getByoAdminState();
    await expect(
      setByoDataEgressAck("admin-1", null, { providers: ["anthropic"], credentialVersion: current.credentialVersion }),
    ).rejects.toThrow(BYO_ACK_STALE_MESSAGE);
    expect(appSetting.upsert).not.toHaveBeenCalled();
  });

  it("returns the binding the admin page displays", async () => {
    process.env.CNA_BYO_AI_PROVIDERS = '["openai","anthropic"]';
    stored(null, {});
    await expect(getByoAdminState()).resolves.toMatchObject({
      binding: { providers: ["anthropic", "openai"], credentialVersion: sha256("anthropic:\nopenai:") },
    });
  });

  it("builds the admin hint, ack and binding from one read of the same rows (CORE #179 review)", async () => {
    const ack = ackJson(["anthropic"], ANTHROPIC_VERSION);
    appSetting.findMany.mockResolvedValue([
      { key: "ai.byo.anthropic.apiKey", value: ANTHROPIC_BLOB },
      { key: "ai.byo.anthropic.keyHint", value: "abcd" },
      { key: "ai.byo.dataEgressAck", value: ack },
    ] as never);

    const state = await getByoAdminState();

    expect(appSetting.findMany).toHaveBeenCalledTimes(1);
    expect(appSetting.findMany).toHaveBeenCalledWith(
      expect.objectContaining({
        where: {
          key: {
            in: [
              "ai.byo.dataEgressAck",
              "ai.byo.anthropic.apiKey",
              "ai.byo.anthropic.keyHint",
              "ai.byo.anthropic.model",
            ],
          },
        },
      }),
    );
    expect(state.presence.anthropic).toEqual({ configured: true, hint: "abcd", model: null });
    expect(state.binding).toEqual({ providers: ["anthropic"], credentialVersion: ANTHROPIC_VERSION });
    expect(state.ack).toMatchObject({ actorId: "admin-1", credentialVersion: ANTHROPIC_VERSION });
  });

  it("reads a valid acknowledgement", async () => {
    stored(ackJson(["anthropic"], ANTHROPIC_VERSION));
    await expect(getByoDataEgressAck()).resolves.toEqual({
      actorId: "admin-1",
      actorEmail: null,
      acknowledgedAt: "2026-01-02T03:04:05.000Z",
      providers: ["anthropic"],
      credentialVersion: ANTHROPIC_VERSION,
    });
  });

  it("voids an acknowledgement once the stored key blob changes", async () => {
    stored(ackJson(["anthropic"], ANTHROPIC_VERSION), { anthropic: "replacement-ciphertext" });
    await expect(getByoDataEgressAck()).resolves.toBeNull();
  });

  it("refuses an ack inserted while a key save was in flight (PR #305 review)", async () => {
    // In-memory AppSetting table with READ COMMITTED visibility. Prisma batch
    // operations are lazy, so each op is a thenable that applies on await
    // (a standalone call) or when the transaction applies it (a batch).
    const table = new Map<string, string>([["ai.byo.anthropic.apiKey", ANTHROPIC_BLOB]]);
    type Op = { kind: "upsert" | "create" | "deleteMany"; apply: () => unknown };
    const lazy = (op: Op) =>
      Object.assign(
        {
          then: (ok: (v: unknown) => unknown, no: (e: unknown) => unknown) =>
            Promise.resolve().then(op.apply).then(ok, no),
        },
        op,
      );
    appSetting.upsert.mockImplementation(((args: { where: { key: string }; create: { value: string } }) =>
      lazy({ kind: "upsert", apply: () => table.set(args.where.key, args.create.value) })) as never);
    appSetting.create.mockImplementation(((args: { data: { key: string; value: string } }) =>
      lazy({
        kind: "create",
        apply: () => {
          if (table.has(args.data.key)) throw Object.assign(new Error("Unique constraint failed"), { code: "P2002" });
          return table.set(args.data.key, args.data.value);
        },
      })) as never);
    appSetting.deleteMany.mockImplementation(((args: { where: { key: string } }) =>
      lazy({ kind: "deleteMany", apply: () => ({ count: table.delete(args.where.key) ? 1 : 0 }) })) as never);
    appSetting.findMany.mockImplementation((async (args: { where: { key: { in: string[] } } }) =>
      args.where.key.in
        .filter((key) => table.has(key))
        .map((key) => ({ key, value: table.get(key) }))) as never);

    let commitKeySave!: () => void;
    const keySaveCommitted = new Promise<void>((resolve) => (commitKeySave = resolve));
    vi.mocked(prisma.$transaction).mockImplementation((async (ops: Op[]) => {
      // The ack delete runs first and finds no row; the writes stay invisible
      // to other sessions until the transaction commits.
      const results: unknown[] = ops.map((op) => (op.kind === "deleteMany" ? op.apply() : undefined));
      await keySaveCommitted;
      ops.forEach((op, index) => {
        if (op.kind === "upsert") results[index] = op.apply();
      });
      return results;
    }) as never);

    // 1. No ack row exists; the key save starts and its delete removes nothing.
    const keySave = setByoApiKey("anthropic", "not-a-real-key", "admin-1", { probe: false });
    await vi.waitFor(() => expect(prisma.$transaction).toHaveBeenCalled());
    // 2. The admin acknowledges the key they saw: the create inserts with the old version.
    await setByoDataEgressAck("admin-1", null, { providers: ["anthropic"], credentialVersion: ANTHROPIC_VERSION });
    expect(JSON.parse(table.get(BYO_DATA_EGRESS_ACK_KEY) ?? "{}")).toMatchObject({
      credentialVersion: ANTHROPIC_VERSION,
    });
    // 3. The new key commits, leaving the ack row in place.
    commitKeySave();
    await expect(keySave).resolves.toEqual({ ackWithdrawn: false });
    expect(table.get("ai.byo.anthropic.apiKey")).not.toBe(ANTHROPIC_BLOB);
    expect(table.has(BYO_DATA_EGRESS_ACK_KEY)).toBe(true);

    // 4. Every read refuses it: the ack is bound to the old blob, not the new key.
    await expect(getByoDataEgressAck()).resolves.toBeNull();
    await expect(getAcknowledgedByoKeyBlob("anthropic")).resolves.toEqual({ ack: null, encryptedKey: null });
  });

  it("voids an acknowledgement recorded for a different provider set (CORE #179, M-2)", async () => {
    process.env.CNA_BYO_AI_PROVIDERS = '["anthropic","openai"]';
    stored(ackJson(["anthropic"], ANTHROPIC_VERSION));
    await expect(getByoDataEgressAck()).resolves.toBeNull();
  });

  it("accepts the same provider set in any stored order", async () => {
    process.env.CNA_BYO_AI_PROVIDERS = '["openai","anthropic"]';
    stored(ackJson(["openai", "anthropic"], sha256("anthropic:\nopenai:")), {});
    await expect(getByoDataEgressAck()).resolves.toMatchObject({ providers: ["anthropic", "openai"] });
  });

  it.each([
    "",
    "yes",
    "[]",
    '{"actorId":""}',
    '{"actorId":"a"}',
    // Ack rows without a provider list (pre-binding) no longer count (M-2).
    '{"actorId":"a","acknowledgedAt":"2026-01-02T03:04:05.000Z"}',
    '{"actorId":"a","acknowledgedAt":"2026-01-02T03:04:05.000Z","providers":"anthropic"}',
    '{"actorId":"a","acknowledgedAt":"2026-01-02T03:04:05.000Z","providers":[1]}',
    // Ack rows without a credential version (pre-binding) no longer count.
    '{"actorId":"a","acknowledgedAt":"2026-01-02T03:04:05.000Z","providers":["anthropic"]}',
  ])("treats a missing or malformed row as not acknowledged: %s", async (value) => {
    stored(value);
    await expect(getByoDataEgressAck()).resolves.toBeNull();
  });

  it("treats a missing row as not acknowledged", async () => {
    stored(null);
    await expect(getByoDataEgressAck()).resolves.toBeNull();
  });

  it("returns the key blob only from the snapshot whose ack covers it", async () => {
    stored(ackJson(["anthropic"], ANTHROPIC_VERSION));
    await expect(getAcknowledgedByoKeyBlob("anthropic")).resolves.toMatchObject({
      encryptedKey: ANTHROPIC_BLOB,
    });

    stored(ackJson(["anthropic"], ANTHROPIC_VERSION), { anthropic: "replacement-ciphertext" });
    await expect(getAcknowledgedByoKeyBlob("anthropic")).resolves.toEqual({ ack: null, encryptedKey: null });
    expect(appSetting.findUnique).not.toHaveBeenCalled();
  });

  it("clears the acknowledgement", async () => {
    appSetting.deleteMany.mockResolvedValue({ count: 1 });
    await clearByoDataEgressAck();
    expect(appSetting.deleteMany).toHaveBeenCalledWith({ where: { key: "ai.byo.dataEgressAck" } });
  });

  it("is unavailable in saas mode", async () => {
    process.env.CNA_AI_MODE = "saas";
    const binding = { providers: ["anthropic" as const], credentialVersion: ANTHROPIC_VERSION };
    await expect(getByoDataEgressAck()).rejects.toThrow("unavailable in saas mode");
    await expect(setByoDataEgressAck("admin-1", null, binding)).rejects.toThrow("unavailable in saas mode");
    await expect(clearByoDataEgressAck()).rejects.toThrow("unavailable in saas mode");
    expect(appSetting.findMany).not.toHaveBeenCalled();
    expect(appSetting.upsert).not.toHaveBeenCalled();
    expect(appSetting.deleteMany).not.toHaveBeenCalled();
  });
});

describe("a provider-set change durably withdraws the acknowledgement (PR #305 review)", () => {
  const ANTHROPIC_BLOB = "anthropic-ciphertext";
  const ACK_KEY = "ai.byo.dataEgressAck";
  const ANTHROPIC_ACK = JSON.stringify({
    actorId: "admin-1",
    actorEmail: null,
    acknowledgedAt: "2026-01-02T03:04:05.000Z",
    providers: ["anthropic"],
    credentialVersion: createHash("sha256").update(`anthropic:${ANTHROPIC_BLOB}`, "utf8").digest("hex"),
  });
  type Row = { key: string; value: string; updatedAt: Date };
  let rows: Map<string, Row>;

  // Provider-change vectors pinned verbatim in tests/unit/test_chat_byo_credentials.py
  // (PROVIDER_CHANGE_VECTORS): [ack value, current providers, changed?].
  const PROVIDER_CHANGE_VECTORS: Array<[string, ByoProvider[], boolean]> = [
    ['{"providers":["anthropic"]}', ["anthropic"], false],
    ['{"providers":["openai","anthropic"]}', ["anthropic", "openai"], false],
    ['{"providers":["anthropic"]}', ["anthropic", "openai"], true],
    ['{"providers":["anthropic","openai"]}', ["anthropic"], true],
    ['{"providers":["anthropic"]}', [], true],
    ["not json", ["anthropic"], false],
    ['{"providers":"anthropic"}', ["anthropic"], false],
    ["", ["anthropic"], false],
  ];

  /** In-memory AppSetting table honouring the filters the store uses. */
  function installStore(initial: Record<string, string>) {
    rows = new Map(
      Object.entries(initial).map(([key, value]) => [key, { key, value, updatedAt: new Date("2026-01-02T03:04:05Z") }]),
    );
    appSetting.findMany.mockImplementation((async (args: { where: { key: { in: string[] } } }) =>
      args.where.key.in.flatMap((key) => (rows.has(key) ? [{ ...rows.get(key)! }] : []))) as never);
    appSetting.findUnique.mockImplementation((async (args: { where: { key: string } }) =>
      rows.has(args.where.key) ? { ...rows.get(args.where.key)! } : null) as never);
    appSetting.deleteMany.mockImplementation((async (args: {
      where: { key: string; value?: string; updatedAt?: Date };
    }) => {
      const row = rows.get(args.where.key);
      if (!row) return { count: 0 };
      if ("value" in args.where && row.value !== args.where.value) return { count: 0 };
      if ("updatedAt" in args.where && row.updatedAt.getTime() !== args.where.updatedAt?.getTime()) {
        return { count: 0 };
      }
      rows.delete(args.where.key);
      return { count: 1 };
    }) as never);
    // Interactive transaction: the guarded delete runs inside one, after the
    // SET LOCAL timeouts (PR #305 review).
    vi.mocked(prisma.$transaction).mockImplementation((async (fn: (tx: unknown) => unknown) =>
      fn({ $queryRaw: prisma.$queryRaw, appSetting })) as never);
  }

  beforeEach(() => {
    vi.clearAllMocks();
    vi.spyOn(console, "warn").mockImplementation(() => {});
    process.env.CNA_AI_MODE = "byo-api";
    process.env.CNA_BYO_AI_PROVIDERS = '["anthropic"]';
  });

  it.each(PROVIDER_CHANGE_VECTORS)("matches the cross-tier vector: %s vs %j", (ack, providers, changed) => {
    expect(byoAckProviderSetChanged(ack, providers)).toBe(changed);
  });

  it("does not restore the ack when A -> A+B -> A", async () => {
    installStore({ "ai.byo.anthropic.apiKey": ANTHROPIC_BLOB, [ACK_KEY]: ANTHROPIC_ACK });
    await expect(getByoDataEgressAck()).resolves.toMatchObject({ providers: ["anthropic"] });

    process.env.CNA_BYO_AI_PROVIDERS = '["anthropic","openai"]';
    await expect(getByoDataEgressAck()).resolves.toBeNull();
    expect(rows.has(ACK_KEY)).toBe(false);

    process.env.CNA_BYO_AI_PROVIDERS = '["anthropic"]';
    await expect(getByoDataEgressAck()).resolves.toBeNull();
    await expect(getAcknowledgedByoKeyBlob("anthropic")).resolves.toEqual({ ack: null, encryptedKey: null });
  });

  it("guards the withdrawal by the value and updatedAt that were read", async () => {
    installStore({ "ai.byo.anthropic.apiKey": ANTHROPIC_BLOB, [ACK_KEY]: ANTHROPIC_ACK });
    process.env.CNA_BYO_AI_PROVIDERS = '["anthropic","openai"]';
    await getByoDataEgressAck();
    expect(appSetting.deleteMany).toHaveBeenCalledWith({
      where: { key: ACK_KEY, value: ANTHROPIC_ACK, updatedAt: new Date("2026-01-02T03:04:05Z") },
    });
  });

  it("does not delete an ack re-recorded between the read and the delete", async () => {
    installStore({ "ai.byo.anthropic.apiKey": ANTHROPIC_BLOB, [ACK_KEY]: ANTHROPIC_ACK });
    process.env.CNA_BYO_AI_PROVIDERS = '["anthropic","openai"]';
    const read = appSetting.findMany.getMockImplementation()!;
    appSetting.findMany.mockImplementationOnce((async (args: never) => {
      const snapshot = await read(args);
      rows.set(ACK_KEY, { key: ACK_KEY, value: "re-recorded", updatedAt: new Date("2026-01-03T00:00:00Z") });
      return snapshot;
    }) as never);
    await expect(getByoDataEgressAck()).resolves.toBeNull();
    expect(rows.get(ACK_KEY)?.value).toBe("re-recorded");
  });

  it("still refuses the ack when the withdrawal write fails", async () => {
    installStore({ "ai.byo.anthropic.apiKey": ANTHROPIC_BLOB, [ACK_KEY]: ANTHROPIC_ACK });
    process.env.CNA_BYO_AI_PROVIDERS = '["anthropic","openai"]';
    appSetting.deleteMany.mockRejectedValueOnce(new Error("db down"));
    await expect(getByoDataEgressAck()).resolves.toBeNull();
    expect(console.warn).toHaveBeenCalledWith("[byo-ack] withdrawal failed:", "Error");
  });

  it("audits an automatic withdrawal with a system actor and both provider lists", async () => {
    installStore({ "ai.byo.anthropic.apiKey": ANTHROPIC_BLOB, [ACK_KEY]: ANTHROPIC_ACK });
    process.env.CNA_BYO_AI_PROVIDERS = '["openai","anthropic"]';
    await getByoDataEgressAck();
    expect(audit.recordAuditEvent).toHaveBeenCalledTimes(1);
    expect(audit.recordAuditEvent).toHaveBeenCalledWith({
      action: "ai.byo-egress-ack.clear",
      actorId: null,
      actorEmail: null,
      actorRole: "system",
      targetType: "AppSetting",
      targetId: ACK_KEY,
      metadata: { reason: "provider-change", previousProviders: "anthropic", currentProviders: "anthropic,openai" },
    });
  });

  it("audits a startup withdrawal after leaving byo-api as byo-disabled", async () => {
    installStore({ [ACK_KEY]: ANTHROPIC_ACK });
    process.env.CNA_AI_MODE = "saas";
    await expect(withdrawByoAckForChangedProviders()).resolves.toBe(true);
    expect(audit.recordAuditEvent).toHaveBeenCalledWith(
      expect.objectContaining({
        action: "ai.byo-egress-ack.clear",
        actorRole: "system",
        metadata: { reason: "byo-disabled", previousProviders: "anthropic", currentProviders: "" },
      }),
    );
  });

  it("writes no audit row, and gives up after a bounded number of attempts, when the guarded delete never matches", async () => {
    installStore({ "ai.byo.anthropic.apiKey": ANTHROPIC_BLOB, [ACK_KEY]: ANTHROPIC_ACK });
    process.env.CNA_BYO_AI_PROVIDERS = '["anthropic","openai"]';
    appSetting.deleteMany.mockResolvedValue({ count: 0 } as never);
    await getByoDataEgressAck();
    expect(BYO_ACK_WITHDRAW_ATTEMPTS).toBe(3);
    expect(appSetting.deleteMany).toHaveBeenCalledTimes(3);
    expect(audit.recordAuditEvent).not.toHaveBeenCalled();
    expect(console.warn).toHaveBeenCalledWith("[byo-ack] withdrawal gave up after 3 attempts: the ack kept changing");
  });

  it("retries the withdrawal when a re-encrypt rebind lands between the read and the delete", async () => {
    installStore({ "ai.byo.anthropic.apiKey": ANTHROPIC_BLOB, [ACK_KEY]: ANTHROPIC_ACK });
    process.env.CNA_BYO_AI_PROVIDERS = '["anthropic","openai"]';
    const rebound = JSON.stringify({ ...JSON.parse(ANTHROPIC_ACK), credentialVersion: "rebound" });
    const read = appSetting.findMany.getMockImplementation()!;
    appSetting.findMany.mockImplementationOnce((async (args: never) => {
      const snapshot = await read(args);
      rows.set(ACK_KEY, { key: ACK_KEY, value: rebound, updatedAt: new Date("2026-01-03T00:00:00Z") });
      return snapshot;
    }) as never);

    await expect(getByoDataEgressAck()).resolves.toBeNull();

    expect(rows.has(ACK_KEY)).toBe(false);
    expect(appSetting.deleteMany).toHaveBeenCalledTimes(2);
    expect(appSetting.deleteMany).toHaveBeenLastCalledWith({
      where: { key: ACK_KEY, value: rebound, updatedAt: new Date("2026-01-03T00:00:00Z") },
    });
    expect(audit.recordAuditEvent).toHaveBeenCalledTimes(1);
  });

  it("runs the guarded delete under local lock and statement timeouts", async () => {
    installStore({ "ai.byo.anthropic.apiKey": ANTHROPIC_BLOB, [ACK_KEY]: ANTHROPIC_ACK });
    process.env.CNA_BYO_AI_PROVIDERS = '["anthropic","openai"]';
    await getByoDataEgressAck();
    expect(prisma.$transaction).toHaveBeenCalledWith(expect.any(Function), { timeout: 10_000 });
    expect(prisma.$queryRaw).toHaveBeenCalledTimes(1);
    const [sql, ...values] = vi.mocked(prisma.$queryRaw).mock.calls[0] as unknown as [TemplateStringsArray, ...unknown[]];
    expect(sql.join("?")).toBe("SELECT set_config('lock_timeout', ?, true), set_config('statement_timeout', ?, true)");
    expect(values).toEqual(["5000ms", "5000ms"]);
    expect(rows.has(ACK_KEY)).toBe(false);
  });

  it("treats a lock timeout as a failed withdrawal: the ack is still refused", async () => {
    installStore({ "ai.byo.anthropic.apiKey": ANTHROPIC_BLOB, [ACK_KEY]: ANTHROPIC_ACK });
    process.env.CNA_BYO_AI_PROVIDERS = '["anthropic","openai"]';
    class LockNotAvailable extends Error {}
    appSetting.deleteMany.mockRejectedValueOnce(new LockNotAvailable("canceling statement due to lock timeout"));
    await expect(getByoDataEgressAck()).resolves.toBeNull();
    expect(console.warn).toHaveBeenCalledWith("[byo-ack] withdrawal failed:", "LockNotAvailable");
  });

  it("writes no audit row when the ack matches the current set", async () => {
    installStore({ "ai.byo.anthropic.apiKey": ANTHROPIC_BLOB, [ACK_KEY]: ANTHROPIC_ACK });
    await getByoDataEgressAck();
    expect(audit.recordAuditEvent).not.toHaveBeenCalled();
  });

  it("bounds the startup withdrawal so an unreachable database cannot delay boot", async () => {
    vi.useFakeTimers();
    try {
      appSetting.findUnique.mockReturnValue(new Promise(() => {}) as never);
      const startup = withdrawByoAckOnStartup(5_000);
      await vi.advanceTimersByTimeAsync(5_000);
      await expect(startup).resolves.toBe(false);
      expect(console.warn).toHaveBeenCalledWith("[byo-ack] startup provider check timed out after 5000 ms");
      expect(appSetting.deleteMany).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("never throws from the startup hook, and logs only the error class", async () => {
    installStore({ [ACK_KEY]: ANTHROPIC_ACK });
    process.env.CNA_BYO_AI_PROVIDERS = '["not-a-provider"]';
    await expect(withdrawByoAckOnStartup()).resolves.toBe(false);
    expect(console.warn).toHaveBeenCalledWith("[byo-ack] startup provider check skipped:", expect.any(String));
    expect(rows.has(ACK_KEY)).toBe(true);
  });

  it("withdraws through the startup hook when the set changed", async () => {
    installStore({ [ACK_KEY]: ANTHROPIC_ACK });
    process.env.CNA_BYO_AI_PROVIDERS = '["anthropic","openai"]';
    await expect(withdrawByoAckOnStartup()).resolves.toBe(true);
    expect(rows.has(ACK_KEY)).toBe(false);
  });

  it("withdraws at startup when the configured set differs", async () => {
    installStore({ [ACK_KEY]: ANTHROPIC_ACK });
    process.env.CNA_BYO_AI_PROVIDERS = '["anthropic","openai"]';
    await expect(withdrawByoAckForChangedProviders()).resolves.toBe(true);
    expect(rows.has(ACK_KEY)).toBe(false);
  });

  it("withdraws at startup when BYO is switched off (saas mode)", async () => {
    installStore({ [ACK_KEY]: ANTHROPIC_ACK });
    process.env.CNA_AI_MODE = "saas";
    await expect(withdrawByoAckForChangedProviders()).resolves.toBe(true);
    expect(rows.has(ACK_KEY)).toBe(false);
  });

  it("keeps the ack at startup when the set is unchanged", async () => {
    installStore({ [ACK_KEY]: ANTHROPIC_ACK });
    await expect(withdrawByoAckForChangedProviders()).resolves.toBe(false);
    expect(appSetting.deleteMany).not.toHaveBeenCalled();
  });

  it("withdraws nothing at startup when the provider configuration is invalid", async () => {
    installStore({ [ACK_KEY]: ANTHROPIC_ACK });
    process.env.CNA_BYO_AI_PROVIDERS = '["not-a-provider"]';
    await expect(withdrawByoAckForChangedProviders()).rejects.toThrow();
    expect(rows.has(ACK_KEY)).toBe(true);
  });
});
