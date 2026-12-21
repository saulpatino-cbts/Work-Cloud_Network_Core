import { beforeEach, describe, expect, it, vi } from "vitest";

// PR #305 review: a provider refusal (Anthropic stop_reason "refusal", OpenAI
// `refusal` or finish_reason "content_filter") used to come back as "", which
// parsed as "no findings". A run where every focus was refused then counted
// as fully successful and deleted the existing AI findings. A refusal now
// rejects, so the per-focus promise is a failure and the guards keep the data.
// Real ai-engine, openai and action modules; only the provider SDK clients,
// the credential store and the database are faked.

const mocks = vi.hoisted(() => ({
  anthropicCreate: vi.fn(),
  openAiCreate: vi.fn(),
  findingFindMany: vi.fn(),
  findingDeleteMany: vi.fn(),
  findingCreateMany: vi.fn(),
  transaction: vi.fn(),
}));

vi.mock("@/lib/prisma", () => ({
  prisma: {
    appSetting: { findUnique: vi.fn().mockResolvedValue(null) },
    finding: {
      findMany: mocks.findingFindMany,
      deleteMany: mocks.findingDeleteMany,
      createMany: mocks.findingCreateMany,
    },
    engagement: { update: vi.fn() },
    ingestedDocument: { findMany: vi.fn().mockResolvedValue([{ fileName: "a.txt", parsedText: "x" }]) },
    discoveryJob: { findFirst: vi.fn().mockResolvedValue(null) },
    $transaction: mocks.transaction,
  },
}));

vi.mock("./ai-byo-credentials", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./ai-byo-credentials")>()),
  getByoCredentialPresence: vi.fn().mockResolvedValue({
    anthropic: { configured: true, hint: null, model: null },
    openai: { configured: true, hint: null, model: null },
  }),
  getAcknowledgedByoKeyBlob: vi.fn().mockResolvedValue({ ack: { providers: [] }, encryptedKey: "sealed-key-blob" }),
  decryptByoApiKey: vi.fn().mockReturnValue("not-a-real-key"),
}));

vi.mock("./ai-provider-clients", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./ai-provider-clients")>()),
  createAnthropicClient: () => ({ messages: { create: mocks.anthropicCreate } }),
  createOpenAiClient: () => ({ chat: { completions: { create: mocks.openAiCreate } } }),
}));

vi.mock("@/lib/engagement-authz", () => ({
  authorizeEngagement: vi.fn().mockResolvedValue({ ok: true, userId: "u1" }),
  requireSession: vi.fn().mockResolvedValue({ id: "u1", email: null, platformRole: "USER" }),
  denialMessage: () => "denied",
}));
vi.mock("@/lib/rate-limit", () => ({ checkRateLimit: vi.fn().mockResolvedValue(true) }));
vi.mock("next/cache", () => ({ revalidatePath: vi.fn() }));

import { AiProviderRefusalError, generateAiCompletion } from "./ai-engine";
import { analyzeEngagement } from "./openai";
import { runAllAnalysis } from "../app/(dashboard)/engagements/[id]/analysis/actions";
import { runAllComplianceChecks } from "../app/(dashboard)/engagements/[id]/documents/actions";

const OPTIONS = { messages: [{ role: "user" as const, content: "hi" }], maxCompletionTokens: 10 };
const ANTHROPIC_REFUSAL = { stop_reason: "refusal", content: [] };

function useProvider(provider: "anthropic" | "openai") {
  process.env.CNA_AI_MODE = "byo-api";
  process.env.CNA_BYO_AI_PROVIDERS = JSON.stringify([provider]);
}

function form() {
  const fd = new FormData();
  fd.set("engagementId", "e1");
  return fd;
}

beforeEach(() => {
  vi.clearAllMocks();
  delete process.env.CNA_AI_ENGINE_DEFAULT;
  useProvider("anthropic");
  mocks.findingFindMany.mockResolvedValue([{ id: "ai-1", title: "Old", severity: "HIGH", category: "c", description: "d" }]);
});

describe("provider refusals reject instead of returning empty text (PR #305 review)", () => {
  it("Anthropic stop_reason refusal", async () => {
    mocks.anthropicCreate.mockResolvedValue(ANTHROPIC_REFUSAL);
    await expect(generateAiCompletion(OPTIONS)).rejects.toBeInstanceOf(AiProviderRefusalError);
  });

  it.each([
    ["message.refusal", { finish_reason: "stop", message: { content: null, refusal: "I can't help with that." } }],
    ["finish_reason content_filter", { finish_reason: "content_filter", message: { content: "" } }],
  ])("OpenAI %s", async (_name, choice) => {
    useProvider("openai");
    mocks.openAiCreate.mockResolvedValue({ choices: [choice] });
    const error = await generateAiCompletion(OPTIONS).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(AiProviderRefusalError);
    // The message names provider and reason only, never the refusal text.
    expect((error as Error).message).not.toContain("help with that");
  });

  it("a normal completion still returns its text", async () => {
    mocks.anthropicCreate.mockResolvedValue({ stop_reason: "end_turn", content: [{ type: "text", text: "ok" }] });
    await expect(generateAiCompletion(OPTIONS)).resolves.toBe("ok");
  });

  it("analyzeEngagement rejects rather than resolving to no findings", async () => {
    mocks.anthropicCreate.mockResolvedValue(ANTHROPIC_REFUSAL);
    await expect(
      analyzeEngagement({ topologyJson: null, documents: [{ fileName: "a.txt", text: "x" }], existingFindings: [], focus: "general" }),
    ).rejects.toBeInstanceOf(AiProviderRefusalError);
  });

  it("runAllAnalysis keeps the existing AI findings when every focus is refused", async () => {
    mocks.anthropicCreate.mockResolvedValue(ANTHROPIC_REFUSAL);

    const result = await runAllAnalysis(null, form());

    expect(result.success).toBeUndefined();
    expect(result.error).toMatch(/analysis types failed/);
    expect(mocks.transaction).not.toHaveBeenCalled();
    expect(mocks.findingDeleteMany).not.toHaveBeenCalled();
  });

  it("runAllComplianceChecks reports a failure, not a successful run with zero findings", async () => {
    useProvider("openai");
    mocks.openAiCreate.mockResolvedValue({ choices: [{ finish_reason: "content_filter", message: { content: "" } }] });

    const result = await runAllComplianceChecks(null, form());

    expect(result.success).toBeUndefined();
    expect(result.error).toBeTruthy();
    expect(mocks.findingCreateMany).not.toHaveBeenCalled();
  });
});
