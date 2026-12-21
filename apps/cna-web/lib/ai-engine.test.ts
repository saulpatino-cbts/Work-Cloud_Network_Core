import { beforeEach, describe, expect, it, vi } from "vitest";

// CORE #179 F-01/F-09: BYO completions are refused until an admin records the
// data-egress acknowledgement; saas engines never consult it; key hints can be
// withheld from non-admins.

const mocks = vi.hoisted(() => ({
  findUnique: vi.fn(),
  getByoCredentialPresence: vi.fn(),
  decryptByoApiKey: vi.fn(),
  getAcknowledgedByoKeyBlob: vi.fn(),
  getByoDataEgressAck: vi.fn(),
  getByoAckBinding: vi.fn(),
  anthropicCreate: vi.fn(),
  createAnthropicClient: vi.fn(),
  bedrockSend: vi.fn(),
}));

vi.mock("@/lib/prisma", () => ({
  prisma: { appSetting: { findUnique: mocks.findUnique } },
}));

vi.mock("./ai-byo-credentials", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./ai-byo-credentials")>()),
  getByoCredentialPresence: mocks.getByoCredentialPresence,
  decryptByoApiKey: mocks.decryptByoApiKey,
  getAcknowledgedByoKeyBlob: mocks.getAcknowledgedByoKeyBlob,
  getByoDataEgressAck: mocks.getByoDataEgressAck,
  getByoAckBinding: mocks.getByoAckBinding,
}));

vi.mock("./ai-provider-clients", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./ai-provider-clients")>()),
  createAnthropicClient: mocks.createAnthropicClient,
}));

vi.mock("@aws-sdk/client-bedrock-runtime", () => ({
  BedrockRuntimeClient: class {
    send = mocks.bedrockSend;
  },
  ConverseCommand: class {
    constructor(public input: unknown) {}
  },
}));

import { BYO_COMPLETION_BUDGET } from "./ai-provider-clients";
import {
  AiEngineUnavailableError,
  assertAiEngineReady,
  BYO_DATA_EGRESS_ACK_REQUIRED_MESSAGE,
  generateAiCompletion,
  getAiEngineDashboardState,
  redactByoHints,
} from "./ai-engine";

const OPTIONS = { messages: [{ role: "user" as const, content: "hi" }], maxCompletionTokens: 10 };
const ACK = {
  actorId: "admin-1",
  actorEmail: null,
  acknowledgedAt: "2026-01-02T03:04:05.000Z",
  providers: ["anthropic"],
  credentialVersion: "version-1",
};
const BINDING = { providers: ["anthropic"], credentialVersion: "version-1" };
const KEY_BLOB = "sealed-key-blob";

function presence(hint: string | null = "…abcd") {
  return {
    anthropic: { configured: true, hint, model: null },
    openai: { configured: false, hint: null, model: null },
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  for (const name of [
    "CNA_AI_ENGINE_DEFAULT",
    "CNA_BEDROCK_INFERENCE_PROFILE_ARN",
    "AZURE_OPENAI_ENDPOINT",
  ]) {
    delete process.env[name];
  }
  mocks.findUnique.mockResolvedValue(null);
  mocks.getByoCredentialPresence.mockResolvedValue(presence());
  mocks.decryptByoApiKey.mockReturnValue("not-a-real-key");
  mocks.getAcknowledgedByoKeyBlob.mockResolvedValue({ ack: null, encryptedKey: null });
  mocks.getByoAckBinding.mockResolvedValue(BINDING);
  mocks.anthropicCreate.mockResolvedValue({
    stop_reason: "end_turn",
    content: [{ type: "text", text: "ok" }],
  });
  mocks.createAnthropicClient.mockReturnValue({ messages: { create: mocks.anthropicCreate } });
  mocks.bedrockSend.mockResolvedValue({ output: { message: { content: [{ text: "bedrock-ok" }] } } });
});

describe("BYO data-egress acknowledgement gate", () => {
  beforeEach(() => {
    process.env.CNA_AI_MODE = "byo-api";
    process.env.CNA_BYO_AI_PROVIDERS = '["anthropic"]';
  });

  it("refuses a BYO completion before decrypting the key when no ack exists", async () => {
    mocks.getAcknowledgedByoKeyBlob.mockResolvedValue({ ack: null, encryptedKey: null });

    const result = generateAiCompletion(OPTIONS);
    await expect(result).rejects.toBeInstanceOf(AiEngineUnavailableError);
    await expect(result).rejects.toThrow(BYO_DATA_EGRESS_ACK_REQUIRED_MESSAGE);
    expect(mocks.decryptByoApiKey).not.toHaveBeenCalled();
    expect(mocks.createAnthropicClient).not.toHaveBeenCalled();
  });

  it("runs the BYO completion on the pinned client once acknowledged", async () => {
    mocks.getAcknowledgedByoKeyBlob.mockResolvedValue({ ack: ACK, encryptedKey: KEY_BLOB });

    await expect(generateAiCompletion(OPTIONS)).resolves.toBe("ok");
    expect(mocks.createAnthropicClient).toHaveBeenCalledWith("not-a-real-key", BYO_COMPLETION_BUDGET);
  });

  it("decrypts exactly the key read with the ack, with no second key read (CORE #179)", async () => {
    mocks.getAcknowledgedByoKeyBlob.mockResolvedValue({ ack: ACK, encryptedKey: KEY_BLOB });

    await generateAiCompletion(OPTIONS);

    expect(mocks.getAcknowledgedByoKeyBlob).toHaveBeenCalledTimes(1);
    expect(mocks.getAcknowledgedByoKeyBlob).toHaveBeenCalledWith("anthropic");
    expect(mocks.decryptByoApiKey).toHaveBeenCalledTimes(1);
    expect(mocks.decryptByoApiKey).toHaveBeenCalledWith(KEY_BLOB);
    expect(mocks.getByoDataEgressAck).not.toHaveBeenCalled();
  });

  it("names the data and the action in the refusal message", () => {
    for (const fragment of ["admin", "AI Engine page", "tenant", "public IPs", "firewall rules", "document excerpts"]) {
      expect(BYO_DATA_EGRESS_ACK_REQUIRED_MESSAGE).toContain(fragment);
    }
  });
});

describe("assertAiEngineReady preflight (CORE #179, M-1)", () => {
  beforeEach(() => {
    process.env.CNA_AI_MODE = "byo-api";
    process.env.CNA_BYO_AI_PROVIDERS = '["anthropic"]';
  });

  it("refuses without an acknowledgement and never decrypts the key", async () => {
    mocks.getAcknowledgedByoKeyBlob.mockResolvedValue({ ack: null, encryptedKey: null });
    await expect(assertAiEngineReady()).rejects.toThrow(BYO_DATA_EGRESS_ACK_REQUIRED_MESSAGE);
    expect(mocks.decryptByoApiKey).not.toHaveBeenCalled();
  });

  it("refuses when the acknowledged provider has no stored key", async () => {
    mocks.getAcknowledgedByoKeyBlob.mockResolvedValue({ ack: ACK, encryptedKey: KEY_BLOB });
    mocks.getByoCredentialPresence.mockResolvedValue({
      anthropic: { configured: false, hint: null, model: null },
      openai: { configured: false, hint: null, model: null },
    });
    await expect(assertAiEngineReady()).rejects.toBeInstanceOf(AiEngineUnavailableError);
    expect(mocks.decryptByoApiKey).not.toHaveBeenCalled();
  });

  it("resolves the engine when acknowledged and keyed, without decrypting", async () => {
    mocks.getAcknowledgedByoKeyBlob.mockResolvedValue({ ack: ACK, encryptedKey: KEY_BLOB });
    await expect(assertAiEngineReady()).resolves.toBe("anthropic");
    expect(mocks.decryptByoApiKey).not.toHaveBeenCalled();
  });

  it("does not read the ack in saas mode", async () => {
    process.env.CNA_AI_MODE = "saas";
    process.env.CNA_APPLIANCE_CLOUD = "aws";
    process.env.CNA_BEDROCK_MODEL_ID = "bedrock-test-model";
    await expect(assertAiEngineReady()).resolves.toBe("bedrock");
    expect(mocks.getAcknowledgedByoKeyBlob).not.toHaveBeenCalled();
  });
});

describe("saas mode is unaffected by the acknowledgement", () => {
  beforeEach(() => {
    process.env.CNA_AI_MODE = "saas";
  });

  it("completes on Bedrock without reading the ack", async () => {
    process.env.CNA_APPLIANCE_CLOUD = "aws";
    process.env.CNA_BEDROCK_MODEL_ID = "bedrock-test-model";

    await expect(generateAiCompletion(OPTIONS)).resolves.toBe("bedrock-ok");
    expect(mocks.getByoDataEgressAck).not.toHaveBeenCalled();
    expect(mocks.getByoCredentialPresence).not.toHaveBeenCalled();
  });

  it("keeps the existing Azure configuration error and never reads the ack", async () => {
    process.env.CNA_APPLIANCE_CLOUD = "azure";

    await expect(generateAiCompletion(OPTIONS)).rejects.toThrow("Azure OpenAI is not configured");
    expect(mocks.getByoDataEgressAck).not.toHaveBeenCalled();
  });

  it("dashboard state reports no ack and does not read it", async () => {
    process.env.CNA_APPLIANCE_CLOUD = "azure";
    const state = await getAiEngineDashboardState();
    expect(state.byoDataEgressAck).toBeNull();
    expect(mocks.getByoDataEgressAck).not.toHaveBeenCalled();
  });
});

describe("key hints are admin-only (F-09)", () => {
  beforeEach(() => {
    process.env.CNA_AI_MODE = "byo-api";
    process.env.CNA_BYO_AI_PROVIDERS = '["anthropic"]';
    mocks.getByoDataEgressAck.mockResolvedValue(ACK);
  });

  it("redactByoHints keeps configured state and drops the hint", () => {
    const redacted = redactByoHints(presence());
    expect(redacted.anthropic).toEqual({ configured: true, hint: null, model: null });
  });

  it("dashboard withholds hints when includeKeyHints is false", async () => {
    const state = await getAiEngineDashboardState({ includeKeyHints: false });
    expect(state.byo.anthropic.hint).toBeNull();
    expect(state.byo.anthropic.configured).toBe(true);
    expect(state.byoDataEgressAck).toEqual(ACK);
  });

  it("dashboard withholds hints by default — they are opt-in (L-4)", async () => {
    const state = await getAiEngineDashboardState();
    expect(state.byo.anthropic.hint).toBeNull();
    expect(state.engines.every((engine) => !("hint" in engine) || engine.hint == null)).toBe(true);
  });

  it("dashboard returns hints for admins", async () => {
    const state = await getAiEngineDashboardState({ includeKeyHints: true });
    expect(state.byo.anthropic.hint).toBe("…abcd");
    expect(state.byoAckBinding).toEqual(BINDING);
  });

  it("dashboard withholds the ack binding from non-admins", async () => {
    const state = await getAiEngineDashboardState();
    expect(state.byoAckBinding).toBeNull();
    expect(mocks.getByoAckBinding).not.toHaveBeenCalled();
  });

  function apiKeyDetail(state: Awaited<ReturnType<typeof getAiEngineDashboardState>>, id: string) {
    return state.engines.find((engine) => engine.id === id)?.details.find((d) => d.label === "API key")?.value;
  }

  it("non-admins see a configured key as Configured, not Not configured", async () => {
    const state = await getAiEngineDashboardState();
    expect(apiKeyDetail(state, "anthropic")).toBe("Configured");
  });

  it("admins see the masked hint and a missing key reads Not configured", async () => {
    const state = await getAiEngineDashboardState({ includeKeyHints: true });
    expect(apiKeyDetail(state, "anthropic")).toBe("••••…abcd");
    mocks.getByoCredentialPresence.mockResolvedValue({
      anthropic: { configured: false, hint: null, model: null },
      openai: { configured: false, hint: null, model: null },
    });
    const empty = await getAiEngineDashboardState();
    expect(apiKeyDetail(empty, "anthropic")).toBe("Not configured");
  });
});
