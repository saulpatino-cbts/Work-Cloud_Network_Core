import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("./crypto", () => ({
  encrypt: vi.fn((value: string) => `sealed(${value.length})`),
  decrypt: vi.fn(),
}));

vi.mock("./prisma", () => ({
  prisma: {
    appSetting: {
      deleteMany: vi.fn(),
      findMany: vi.fn(),
      findUnique: vi.fn(),
      upsert: vi.fn(),
    },
    $transaction: vi.fn(),
  },
}));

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

import {
  BYO_DATA_EGRESS_ACK_KEY,
  clearByoApiKey,
  clearByoDataEgressAck,
  getByoCredentialPresence,
  getByoDataEgressAck,
  getDecryptedByoApiKey,
  probeByoApiKey,
  setByoApiKey,
  setByoDataEgressAck,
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
    await expect(getDecryptedByoApiKey("openai")).rejects.toThrow(
      "openai is not enabled by CNA_BYO_AI_PROVIDERS",
    );
    await expect(probeByoApiKey("openai", "not-a-real-key")).rejects.toThrow(
      "openai is not enabled by CNA_BYO_AI_PROVIDERS",
    );
    await expect(setByoApiKey("openai", "not-a-real-key")).rejects.toThrow(
      "openai is not enabled by CNA_BYO_AI_PROVIDERS",
    );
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
    await expect(getDecryptedByoApiKey("anthropic")).rejects.toThrow(
      "CNA_BYO_AI_PROVIDERS",
    );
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
  beforeEach(() => {
    vi.clearAllMocks();
    process.env.CNA_AI_MODE = "byo-api";
    process.env.CNA_BYO_AI_PROVIDERS = '["anthropic"]';
  });

  it("records the acting admin and timestamp under the shared key", async () => {
    const now = new Date("2026-01-02T03:04:05.000Z");
    const ack = await setByoDataEgressAck("admin-1", "admin@example.test", now);

    expect(ack).toEqual({
      actorId: "admin-1",
      actorEmail: "admin@example.test",
      acknowledgedAt: "2026-01-02T03:04:05.000Z",
      providers: ["anthropic"],
    });
    const value = JSON.stringify(ack);
    expect(appSetting.upsert).toHaveBeenCalledWith({
      where: { key: "ai.byo.dataEgressAck" },
      create: { key: "ai.byo.dataEgressAck", value, updatedBy: "admin-1" },
      update: { value, updatedBy: "admin-1" },
    });
    expect(BYO_DATA_EGRESS_ACK_KEY).toBe("ai.byo.dataEgressAck");
  });

  it("requires an actor", async () => {
    await expect(setByoDataEgressAck(" ", null)).rejects.toThrow("acknowledging admin");
    expect(appSetting.upsert).not.toHaveBeenCalled();
  });

  it("reads a valid acknowledgement", async () => {
    appSetting.findUnique.mockResolvedValue({
      value: '{"actorId":"admin-1","actorEmail":null,"acknowledgedAt":"2026-01-02T03:04:05.000Z","providers":["anthropic"]}',
    } as never);
    await expect(getByoDataEgressAck()).resolves.toEqual({
      actorId: "admin-1",
      actorEmail: null,
      acknowledgedAt: "2026-01-02T03:04:05.000Z",
      providers: ["anthropic"],
    });
  });

  it("stores the sorted provider set it covers", async () => {
    process.env.CNA_BYO_AI_PROVIDERS = '["openai","anthropic"]';
    const ack = await setByoDataEgressAck("admin-1", null, new Date("2026-01-02T03:04:05.000Z"));
    expect(ack.providers).toEqual(["anthropic", "openai"]);
  });

  it("voids an acknowledgement recorded for a different provider set (CORE #179, M-2)", async () => {
    process.env.CNA_BYO_AI_PROVIDERS = '["anthropic","openai"]';
    appSetting.findUnique.mockResolvedValue({
      value: '{"actorId":"admin-1","actorEmail":null,"acknowledgedAt":"2026-01-02T03:04:05.000Z","providers":["anthropic"]}',
    } as never);
    await expect(getByoDataEgressAck()).resolves.toBeNull();
  });

  it("accepts the same provider set in any stored order", async () => {
    process.env.CNA_BYO_AI_PROVIDERS = '["openai","anthropic"]';
    appSetting.findUnique.mockResolvedValue({
      value: '{"actorId":"admin-1","acknowledgedAt":"2026-01-02T03:04:05.000Z","providers":["openai","anthropic"]}',
    } as never);
    await expect(getByoDataEgressAck()).resolves.toMatchObject({ providers: ["anthropic", "openai"] });
  });

  it.each([
    null,
    "",
    "yes",
    "[]",
    '{"actorId":""}',
    '{"actorId":"a"}',
    // Ack rows without a provider list (pre-binding) no longer count (M-2).
    '{"actorId":"a","acknowledgedAt":"2026-01-02T03:04:05.000Z"}',
    '{"actorId":"a","acknowledgedAt":"2026-01-02T03:04:05.000Z","providers":"anthropic"}',
    '{"actorId":"a","acknowledgedAt":"2026-01-02T03:04:05.000Z","providers":[1]}',
  ])(
    "treats a missing or malformed row as not acknowledged: %s",
    async (value) => {
      appSetting.findUnique.mockResolvedValue(value === null ? null : ({ value } as never));
      await expect(getByoDataEgressAck()).resolves.toBeNull();
    },
  );

  it("clears the acknowledgement", async () => {
    appSetting.deleteMany.mockResolvedValue({ count: 1 });
    await clearByoDataEgressAck();
    expect(appSetting.deleteMany).toHaveBeenCalledWith({ where: { key: "ai.byo.dataEgressAck" } });
  });

  it("is unavailable in saas mode", async () => {
    process.env.CNA_AI_MODE = "saas";
    await expect(getByoDataEgressAck()).rejects.toThrow("unavailable in saas mode");
    await expect(setByoDataEgressAck("admin-1", null)).rejects.toThrow("unavailable in saas mode");
    await expect(clearByoDataEgressAck()).rejects.toThrow("unavailable in saas mode");
    expect(appSetting.findUnique).not.toHaveBeenCalled();
    expect(appSetting.upsert).not.toHaveBeenCalled();
    expect(appSetting.deleteMany).not.toHaveBeenCalled();
  });
});
