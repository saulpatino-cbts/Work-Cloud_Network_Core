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

import {
  AiEmptyCompletionError,
  AiMalformedCompletionError,
  AiProviderRefusalError,
  generateAiCompletion,
} from "./ai-engine";
import { analyzeEngagement, generateDeliverableContent, parseFindingsResponse } from "./openai";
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

// PR #305 review: a missing choice, null content or whitespace-only text used
// to succeed as "", which analyzeEngagement parsed as zero findings. A blank
// completion now rejects centrally in generateAiCompletion, like a refusal.
describe("blank completions reject like a refusal (PR #305 review)", () => {
  const ANTHROPIC_EMPTY = { stop_reason: "end_turn", content: [] };

  it.each([
    ["no content blocks", ANTHROPIC_EMPTY],
    ["whitespace-only text", { stop_reason: "end_turn", content: [{ type: "text", text: " \n\t " }] }],
    ["only non-text blocks", { stop_reason: "end_turn", content: [{ type: "tool_use", id: "t", name: "n", input: {} }] }],
  ])("Anthropic %s", async (_name, response) => {
    mocks.anthropicCreate.mockResolvedValue(response);
    const error = await generateAiCompletion(OPTIONS).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(AiEmptyCompletionError);
    expect(error).toBeInstanceOf(AiProviderRefusalError);
    expect((error as Error).message).toBe("Anthropic returned an empty completion.");
  });

  it.each([
    ["missing choice", { choices: [] }],
    ["null content", { choices: [{ finish_reason: "stop", message: { content: null } }] }],
    ["missing message", { choices: [{ finish_reason: "stop", message: null }] }],
    ["whitespace content", { choices: [{ finish_reason: "stop", message: { content: "   " } }] }],
  ])("OpenAI %s", async (_name, response) => {
    useProvider("openai");
    mocks.openAiCreate.mockResolvedValue(response);
    const error = await generateAiCompletion(OPTIONS).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(AiEmptyCompletionError);
    expect((error as Error).message).toBe("OpenAI returned an empty completion.");
  });

  it("a completion with surrounding whitespace keeps its text unchanged", async () => {
    mocks.anthropicCreate.mockResolvedValue({ stop_reason: "end_turn", content: [{ type: "text", text: " ok\n" }] });
    await expect(generateAiCompletion(OPTIONS)).resolves.toBe(" ok\n");
  });

  it("analyzeEngagement rejects rather than resolving to no findings", async () => {
    mocks.anthropicCreate.mockResolvedValue(ANTHROPIC_EMPTY);
    await expect(
      analyzeEngagement({ topologyJson: null, documents: [{ fileName: "a.txt", text: "x" }], existingFindings: [], focus: "general" }),
    ).rejects.toBeInstanceOf(AiEmptyCompletionError);
  });

  it("runAllAnalysis keeps the existing AI findings when every focus is empty", async () => {
    mocks.anthropicCreate.mockResolvedValue(ANTHROPIC_EMPTY);

    const result = await runAllAnalysis(null, form());

    expect(result.success).toBeUndefined();
    expect(result.error).toMatch(/analysis types failed/);
    expect(mocks.transaction).not.toHaveBeenCalled();
    expect(mocks.findingDeleteMany).not.toHaveBeenCalled();
  });

  it("runAllComplianceChecks reports a failure, not a successful run with zero findings", async () => {
    useProvider("openai");
    mocks.openAiCreate.mockResolvedValue({ choices: [] });

    const result = await runAllComplianceChecks(null, form());

    expect(result.success).toBeUndefined();
    expect(result.error).toBeTruthy();
    expect(mocks.findingCreateMany).not.toHaveBeenCalled();
  });

  it("a deliverable is not generated from an empty completion", async () => {
    mocks.anthropicCreate.mockResolvedValue(ANTHROPIC_EMPTY);
    await expect(
      generateDeliverableContent({
        type: "EXECUTIVE_SUMMARY",
        clientOrg: "Example Org",
        engagementName: "Example",
        title: "Summary",
        findings: [],
      } as unknown as Parameters<typeof generateDeliverableContent>[0]),
    ).rejects.toBeInstanceOf(AiEmptyCompletionError);
  });
});

// PR #305 review: a non-empty but malformed answer such as `{}` passed the
// blank check, and analyzeEngagement turned a missing `findings` into []. A run
// where every focus returned that shape deleted the existing AI findings. The
// findings schema is now validated, and a malformed answer rejects like a refusal.
describe("malformed findings responses reject like a refusal (PR #305 review)", () => {
  const VALID = {
    title: "Open management port",
    severity: "HIGH",
    category: "Access Control",
    description: "RDP is reachable from the internet.",
    recommendation: "1. Restrict the NSG rule.",
  };
  const anthropicText = (text: string) => ({ stop_reason: "end_turn", content: [{ type: "text", text }] });

  it.each([
    ["an empty object", "{}"],
    ["invalid JSON", "not json at all"],
    ["a JSON array", "[]"],
    ["JSON null", "null"],
    ["a non-array findings field", '{"findings": {"title": "x"}}'],
    ["a null findings field", '{"findings": null}'],
    ["only unusable items", '{"findings": [{}, 1, "x", {"title": "t", "severity": "SEVERE"}]}'],
  ])("rejects %s", (_name, raw) => {
    const error = (() => {
      try {
        parseFindingsResponse(raw);
      } catch (e) {
        return e;
      }
      return null;
    })();
    expect(error).toBeInstanceOf(AiMalformedCompletionError);
    expect(error).toBeInstanceOf(AiProviderRefusalError);
    expect((error as Error).message).toBe("The AI response did not match the expected findings format.");
  });

  it("accepts an explicit empty findings array as a valid empty answer", () => {
    expect(parseFindingsResponse('{"findings": []}')).toEqual([]);
  });

  // Documented item rule: any unusable item rejects the whole response, so a
  // partly malformed answer is a failed focus, never a partial success.
  it.each([
    ["a blank title", { ...VALID, title: "  " }],
    ["a missing title", { ...VALID, title: undefined }],
    ["an unknown severity", { ...VALID, severity: "SEVERE" }],
    ["a missing category", { ...VALID, category: undefined }],
    ["a non-string description", { ...VALID, description: 42 }],
    ["a null item", null],
    ["a non-object item", "finding"],
  ])("rejects the whole response when one item is unusable (%s), even beside a valid one", (_name, bad) => {
    const raw = JSON.stringify({ findings: [VALID, bad] });
    expect(() => parseFindingsResponse(raw)).toThrow(AiMalformedCompletionError);
  });

  it("accepts an optional field's wrong type and normalises severity (documented item rule)", () => {
    const raw = JSON.stringify({
      findings: [
        VALID,
        { ...VALID, recommendation: 3 },
        { ...VALID, title: "Lower-case severity", severity: "medium", msLearnLinks: "not-an-array" },
      ],
    });
    expect(parseFindingsResponse(raw)).toEqual([
      VALID,
      { ...VALID, recommendation: null },
      { ...VALID, title: "Lower-case severity", severity: "MEDIUM" },
    ]);
  });

  it("runAllAnalysis keeps the existing AI findings when every focus mixes a valid and an unusable item", async () => {
    mocks.anthropicCreate.mockResolvedValue(
      anthropicText(JSON.stringify({ findings: [VALID, { ...VALID, severity: "SEVERE" }] })),
    );

    const result = await runAllAnalysis(null, form());

    expect(result.error).toMatch(/analysis types failed/);
    expect(mocks.transaction).not.toHaveBeenCalled();
    expect(mocks.findingDeleteMany).not.toHaveBeenCalled();
  });

  it("keeps an item without a recommendation, storing a null recommendation", () => {
    const withoutRecommendation: Record<string, unknown> = { ...VALID };
    delete withoutRecommendation.recommendation;
    const raw = JSON.stringify({
      findings: [withoutRecommendation, { ...VALID, title: "Blank recommendation", recommendation: "   " }],
    });
    expect(parseFindingsResponse(raw)).toEqual([
      { ...VALID, recommendation: null },
      { ...VALID, title: "Blank recommendation", recommendation: null },
    ]);
  });

  it.each([
    ["a json-tagged fence", "```json\n%s\n```"],
    ["a bare fence", "```\n%s\n```"],
    ["a fence with CRLF and surrounding whitespace", "  ```JSON\r\n%s\r\n```  \n"],
  ])("strips %s around the JSON", (_name, template) => {
    const raw = template.replace("%s", JSON.stringify({ findings: [VALID] }));
    expect(parseFindingsResponse(raw)).toEqual([VALID]);
  });

  it("still rejects a fenced response that is not the findings schema", () => {
    expect(() => parseFindingsResponse("```json\n{}\n```")).toThrow(AiMalformedCompletionError);
  });

  it("never quotes the response in the error", () => {
    const error = (() => {
      try {
        parseFindingsResponse('{"summary": "customer-text-marker"}');
      } catch (e) {
        return e as Error;
      }
      return null;
    })();
    expect(error?.message).not.toContain("customer-text-marker");
  });

  it("analyzeEngagement rejects {} rather than resolving to no findings", async () => {
    mocks.anthropicCreate.mockResolvedValue(anthropicText("{}"));
    await expect(
      analyzeEngagement({ topologyJson: null, documents: [{ fileName: "a.txt", text: "x" }], existingFindings: [], focus: "general" }),
    ).rejects.toBeInstanceOf(AiMalformedCompletionError);
  });

  it("runAllAnalysis keeps the existing AI findings when every focus returns {}", async () => {
    mocks.anthropicCreate.mockResolvedValue(anthropicText("{}"));

    const result = await runAllAnalysis(null, form());

    expect(result.success).toBeUndefined();
    expect(result.error).toMatch(/analysis types failed/);
    expect(mocks.transaction).not.toHaveBeenCalled();
    expect(mocks.findingDeleteMany).not.toHaveBeenCalled();
  });

  it("runAllAnalysis keeps the existing AI findings when every focus returns only unusable items", async () => {
    mocks.anthropicCreate.mockResolvedValue(anthropicText('{"findings": [{}]}'));

    const result = await runAllAnalysis(null, form());

    expect(result.error).toMatch(/analysis types failed/);
    expect(mocks.findingDeleteMany).not.toHaveBeenCalled();
  });

  it("runAllComplianceChecks reports a failure when every check returns {}", async () => {
    mocks.anthropicCreate.mockResolvedValue(anthropicText("{}"));

    const result = await runAllComplianceChecks(null, form());

    expect(result.success).toBeUndefined();
    expect(result.error).toBeTruthy();
    expect(mocks.findingCreateMany).not.toHaveBeenCalled();
  });
});
