import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// CORE #179 F-05/F-13: AI-calling entry points are throttled per user before
// any provider call, and engine-configuration detail from cna-api is shown to
// admins only.

const mocks = vi.hoisted(() => ({
  requireSession: vi.fn(),
  authorizeEngagement: vi.fn(),
  checkRateLimit: vi.fn(),
  engagementFindUnique: vi.fn(),
  findingDeleteMany: vi.fn(),
  findingFindMany: vi.fn(),
  findingCreateMany: vi.fn(),
  engagementUpdate: vi.fn(),
  transaction: vi.fn(),
  assertAiEngineReady: vi.fn(),
  analyzeEngagement: vi.fn(),
  fetch: vi.fn(),
}));

vi.mock("@/lib/engagement-authz", () => ({
  requireSession: mocks.requireSession,
  authorizeEngagement: mocks.authorizeEngagement,
  denialMessage: () => "denied",
}));
vi.mock("@/lib/rate-limit", () => ({ checkRateLimit: mocks.checkRateLimit }));
vi.mock("@/lib/prisma", () => ({
  prisma: {
    engagement: { findUnique: mocks.engagementFindUnique, update: mocks.engagementUpdate },
    finding: {
      deleteMany: mocks.findingDeleteMany,
      findMany: mocks.findingFindMany,
      createMany: mocks.findingCreateMany,
    },
    ingestedDocument: { findMany: vi.fn().mockResolvedValue([{ fileName: "a.txt", parsedText: "x" }]) },
    discoveryJob: { findFirst: vi.fn().mockResolvedValue(null) },
    $transaction: mocks.transaction,
  },
}));
vi.mock("@/lib/ai-engine", () => ({ assertAiEngineReady: mocks.assertAiEngineReady }));
vi.mock("@/lib/openai", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/openai")>()),
  analyzeEngagement: mocks.analyzeEngagement,
}));
vi.mock("@/lib/api-client", () => ({ apiHeaders: (h: Record<string, string>) => h }));
vi.mock("next/cache", () => ({ revalidatePath: vi.fn() }));

import { POST } from "../app/api/engagements/[id]/chat/route";
import { runAllAnalysis, runAnalysis } from "../app/(dashboard)/engagements/[id]/analysis/actions";
import { AiEngineConfigurationError, AiEngineUnavailableError } from "@/lib/ai-engine-rules";

const CONFIG_DETAIL = "Bring-your-own AI is blocked until an admin acknowledges on the AI Engine page.";

function chatRequest() {
  return new Request("http://localhost/api/engagements/e1/chat", {
    method: "POST",
    body: JSON.stringify({ messages: [{ role: "user", content: "hi" }] }),
  });
}

const params = { params: Promise.resolve({ id: "e1" }) };

function form() {
  const fd = new FormData();
  fd.set("engagementId", "e1");
  return fd;
}

beforeEach(() => {
  vi.clearAllMocks();
  process.env.CNA_API_INTERNAL_URL = "http://cna-api.internal";
  vi.stubGlobal("fetch", mocks.fetch);
  mocks.requireSession.mockResolvedValue({ id: "u1", email: "u1@example.test", platformRole: "USER" });
  mocks.engagementFindUnique.mockResolvedValue({ id: "e1" });
  mocks.authorizeEngagement.mockResolvedValue({ ok: true, userId: "u1" });
  mocks.checkRateLimit.mockResolvedValue(true);
  mocks.assertAiEngineReady.mockResolvedValue("anthropic");
  mocks.findingFindMany.mockResolvedValue([]);
  mocks.findingDeleteMany.mockReturnValue("delete-op");
  mocks.findingCreateMany.mockReturnValue("create-op");
  mocks.engagementUpdate.mockReturnValue("update-op");
  mocks.transaction.mockResolvedValue([]);
  mocks.fetch.mockResolvedValue(
    new Response(JSON.stringify({ detail: CONFIG_DETAIL }), {
      status: 503,
      headers: { "X-CNA-Refusal": "engine-configuration" },
    }),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("chat route throttling and error detail", () => {
  it("returns 429 without calling cna-api when the user is over the limit", async () => {
    mocks.checkRateLimit.mockResolvedValue(false);

    const res = await POST(chatRequest(), params);

    expect(res.status).toBe(429);
    expect(mocks.checkRateLimit).toHaveBeenCalledWith("u1", "copilotChat", 20, 60_000);
    expect(mocks.fetch).not.toHaveBeenCalled();
  });

  it("does not consume the limit for callers who fail the engagement gate", async () => {
    mocks.authorizeEngagement.mockResolvedValue({ ok: false, reason: "not-member" });

    const res = await POST(chatRequest(), params);

    expect(res.status).toBe(403);
    expect(mocks.checkRateLimit).not.toHaveBeenCalled();
  });

  it("gives non-admins a generic message for an engine configuration error", async () => {
    const res = await POST(chatRequest(), params);
    const body = (await res.json()) as { error: string };

    expect(res.status).toBe(503);
    expect(body.error).not.toContain("acknowledges");
    expect(body.error).toContain("Contact an administrator");
  });

  it("gives admins the configuration detail", async () => {
    mocks.requireSession.mockResolvedValue({ id: "a1", email: "a1@example.test", platformRole: "ADMIN" });

    const res = await POST(chatRequest(), params);
    const body = (await res.json()) as { error: string };

    expect(res.status).toBe(503);
    expect(body.error).toContain("acknowledges");
  });

  it("keeps retry guidance for a retryable 503 such as a busy database pool (PR #305 review)", async () => {
    mocks.fetch.mockResolvedValue(
      new Response(JSON.stringify({ detail: "database busy; retry shortly" }), {
        status: 503,
        headers: { "Retry-After": "2" },
      }),
    );

    const res = await POST(chatRequest(), params);
    const body = (await res.json()) as { error: string };

    expect(res.status).toBe(503);
    expect(res.headers.get("Retry-After")).toBe("2");
    expect(body.error).toBe("database busy; retry shortly");
    expect(body.error).not.toContain("Contact an administrator");
  });

  it("fails closed: an unmarked 503 without Retry-After is generic for non-admins (PR #305 review)", async () => {
    // An older api, or a proxy that strips X-CNA-Refusal, must not expose detail.
    mocks.fetch.mockResolvedValue(new Response(JSON.stringify({ detail: CONFIG_DETAIL }), { status: 503 }));

    const res = await POST(chatRequest(), params);
    const body = (await res.json()) as { error: string };

    expect(res.status).toBe(503);
    expect(body.error).toBe("The AI copilot is not available right now. Contact an administrator.");
  });

  it("never shows the DATABASE_URL refusal to non-admins, marked or not", async () => {
    for (const headers of [{ "X-CNA-Refusal": "engine-configuration" }, {}] as HeadersInit[]) {
      mocks.fetch.mockResolvedValue(
        new Response(JSON.stringify({ detail: "DATABASE_URL not configured" }), { status: 503, headers }),
      );

      const body = (await (await POST(chatRequest(), params)).json()) as { error: string };

      expect(body.error).not.toContain("DATABASE_URL");
      expect(body.error).toContain("Contact an administrator");
    }
  });

  it("hides a missing CNA_API_INTERNAL_URL from non-admins and shows it to admins (PR #305 review)", async () => {
    delete process.env.CNA_API_INTERNAL_URL;

    const userRes = await POST(chatRequest(), params);
    const userBody = (await userRes.json()) as { error: string };
    expect(userRes.status).toBe(503);
    expect(userBody.error).toBe("The AI copilot is not available right now. Contact an administrator.");
    expect(userBody.error).not.toContain("CNA_API_INTERNAL_URL");

    mocks.requireSession.mockResolvedValue({ id: "a1", email: "a1@example.test", platformRole: "ADMIN" });
    const adminRes = await POST(chatRequest(), params);
    const adminBody = (await adminRes.json()) as { error: string };
    expect(adminRes.status).toBe(503);
    expect(adminBody.error).toContain("CNA_API_INTERNAL_URL unset");
    expect(mocks.fetch).not.toHaveBeenCalled();
  });
});

describe("analysis actions throttling", () => {
  it("runAnalysis refuses before any AI call when over the limit", async () => {
    mocks.checkRateLimit.mockResolvedValue(false);

    const result = await runAnalysis(null, form());

    expect(result.error).toMatch(/Too many analysis requests/);
    expect(mocks.checkRateLimit).toHaveBeenCalledWith("u1", "runAnalysis");
    expect(mocks.analyzeEngagement).not.toHaveBeenCalled();
  });

  it("runAllAnalysis refuses before deleting stale findings when over the limit", async () => {
    mocks.checkRateLimit.mockResolvedValue(false);

    const result = await runAllAnalysis(null, form());

    expect(result.error).toMatch(/Too many analysis requests/);
    expect(mocks.checkRateLimit).toHaveBeenCalledWith("u1", "runAllAnalysis");
    expect(mocks.findingDeleteMany).not.toHaveBeenCalled();
    expect(mocks.analyzeEngagement).not.toHaveBeenCalled();
  });
});

describe("runAllAnalysis changes nothing unless a focus succeeds (CORE #179, M-1)", () => {
  function expectNoWrites() {
    expect(mocks.transaction).not.toHaveBeenCalled();
    expect(mocks.findingDeleteMany).not.toHaveBeenCalled();
    expect(mocks.findingCreateMany).not.toHaveBeenCalled();
    expect(mocks.engagementUpdate).not.toHaveBeenCalled();
  }

  it("a missing data-egress acknowledgement leaves findings and status intact", async () => {
    mocks.assertAiEngineReady.mockRejectedValue(new AiEngineUnavailableError(CONFIG_DETAIL));

    const result = await runAllAnalysis(null, form());

    expect(result.error).toContain("Contact an administrator");
    expect(result.error).not.toContain("acknowledges");
    expect(mocks.analyzeEngagement).not.toHaveBeenCalled();
    expect(mocks.findingFindMany).not.toHaveBeenCalled();
    expectNoWrites();
  });

  it("shows the configuration detail to platform admins only (L-3)", async () => {
    mocks.requireSession.mockResolvedValue({ id: "a1", email: "a1@example.test", platformRole: "ADMIN" });
    mocks.assertAiEngineReady.mockRejectedValue(new AiEngineUnavailableError(CONFIG_DETAIL));

    const result = await runAllAnalysis(null, form());

    expect(result.error).toContain("acknowledges");
    expectNoWrites();
  });

  it("when every focus fails, neither findings nor status change", async () => {
    mocks.analyzeEngagement.mockRejectedValue(Object.assign(new Error("boom"), { status: 500 }));

    const result = await runAllAnalysis(null, form());

    expect(result.error).toMatch(/analysis types failed/);
    expectNoWrites();
  });

  it("replaces AI findings and sets status in one transaction once a focus succeeds", async () => {
    mocks.analyzeEngagement.mockRejectedValue(new Error("boom"));
    mocks.analyzeEngagement.mockResolvedValueOnce([
      { title: "T1", severity: "HIGH", category: "c", description: "d", recommendation: "r" },
    ]);

    const result = await runAllAnalysis(null, form());

    expect(result).toEqual({ success: true, count: 1 });
    expect(mocks.findingFindMany).toHaveBeenCalledWith(
      expect.objectContaining({ where: { engagementId: "e1", aiGenerated: false } }),
    );
    expect(mocks.transaction).toHaveBeenCalledWith(["delete-op", "create-op", "update-op"]);
  });

  it("a partially failed run that yields no findings keeps the existing AI findings", async () => {
    mocks.analyzeEngagement.mockRejectedValue(new Error("boom"));
    mocks.analyzeEngagement.mockResolvedValueOnce([]);

    const result = await runAllAnalysis(null, form());

    expect(result.success).toBeUndefined();
    expect(result.error).toMatch(/existing AI findings were kept/);
    expectNoWrites();
  });

  it("deletes only the AI findings that existed before the provider calls", async () => {
    mocks.findingFindMany.mockImplementation(async (args: { where: { aiGenerated?: boolean } }) =>
      args.where.aiGenerated === true ? [{ id: "old-1" }, { id: "old-2" }] : [],
    );
    mocks.analyzeEngagement.mockResolvedValue([
      { title: "T1", severity: "HIGH", category: "c", description: "d", recommendation: "r" },
    ]);

    const result = await runAllAnalysis(null, form());

    expect(result).toEqual({ success: true, count: 1 });
    expect(mocks.findingDeleteMany).toHaveBeenCalledWith({
      where: { engagementId: "e1", aiGenerated: true, id: { in: ["old-1", "old-2"] } },
    });
  });
});

describe("runAnalysis engine-unavailable detail (CORE #179, L-3)", () => {
  it("refuses before any AI call and hides detail from non-admins", async () => {
    mocks.assertAiEngineReady.mockRejectedValue(new AiEngineUnavailableError(CONFIG_DETAIL));

    const result = await runAnalysis(null, form());

    expect(result.error).toContain("Contact an administrator");
    expect(mocks.analyzeEngagement).not.toHaveBeenCalled();
    expect(mocks.findingCreateMany).not.toHaveBeenCalled();
  });

  it("hides a completion-time unavailable error from non-admins", async () => {
    mocks.analyzeEngagement.mockRejectedValue(new AiEngineUnavailableError(CONFIG_DETAIL));

    const result = await runAnalysis(null, form());

    expect(result.error).toContain("Contact an administrator");
    expect(result.error).not.toContain("acknowledges");
  });
});
describe("analysis discloses an engine configuration error to admins only (PR #305 review)", () => {
  const CONFIG = "CNA_BYO_AI_PROVIDERS must be a JSON array of enabled BYO providers.";

  it("runAllAnalysis applies the rule to a settled AiEngineConfigurationError rejection", async () => {
    mocks.analyzeEngagement.mockRejectedValue(new AiEngineConfigurationError(CONFIG));

    expect((await runAllAnalysis(null, form())).error).toBe(
      "AI analysis is not available right now. Contact an administrator.",
    );
    mocks.requireSession.mockResolvedValue({ id: "a1", email: "a1@example.test", platformRole: "ADMIN" });
    expect((await runAllAnalysis(null, form())).error).toBe(`AI analysis is unavailable: ${CONFIG}`);
    expect(mocks.analyzeEngagement).toHaveBeenCalled();
    expect(mocks.transaction).not.toHaveBeenCalled();
  });

  it("runAnalysis gives non-admins the generic refusal and admins the detail", async () => {
    mocks.assertAiEngineReady.mockRejectedValue(new AiEngineConfigurationError(CONFIG));

    expect((await runAnalysis(null, form())).error).toBe(
      "AI analysis is not available right now. Contact an administrator.",
    );
    mocks.requireSession.mockResolvedValue({ id: "a1", email: "a1@example.test", platformRole: "ADMIN" });
    expect((await runAnalysis(null, form())).error).toBe(`AI analysis is unavailable: ${CONFIG}`);
    expect(mocks.analyzeEngagement).not.toHaveBeenCalled();
  });
});

// PR #305 review: one focus succeeding while another raised an engine refusal
// (for example the acknowledgement withdrawn during the parallel calls)
// replaced every AI finding with the partial set and reported success.
describe("runAllAnalysis makes no writes when any focus is refused (PR #305 review)", () => {
  const FINDING = { title: "T1", severity: "HIGH", category: "c", description: "d", recommendation: "r" };

  function expectNoWrites() {
    expect(mocks.transaction).not.toHaveBeenCalled();
    expect(mocks.findingDeleteMany).not.toHaveBeenCalled();
    expect(mocks.findingCreateMany).not.toHaveBeenCalled();
    expect(mocks.engagementUpdate).not.toHaveBeenCalled();
  }

  beforeEach(() => {
    mocks.findingFindMany.mockImplementation(async (args: { where: { aiGenerated?: boolean } }) =>
      args.where.aiGenerated === true ? [{ id: "old-1" }] : [],
    );
    mocks.analyzeEngagement.mockRejectedValue(new AiEngineUnavailableError(CONFIG_DETAIL));
    mocks.analyzeEngagement.mockResolvedValueOnce([FINDING]);
  });

  it("gives non-admins the generic refusal for a mixed success and refusal run", async () => {
    const result = await runAllAnalysis(null, form());

    expect(result).toEqual({ error: "AI analysis is not available right now. Contact an administrator." });
    expectNoWrites();
  });

  it("gives admins the refusal detail for a mixed success and refusal run", async () => {
    mocks.requireSession.mockResolvedValue({ id: "a1", email: "a1@example.test", platformRole: "ADMIN" });

    const result = await runAllAnalysis(null, form());

    expect(result).toEqual({ error: `AI analysis is unavailable: ${CONFIG_DETAIL}` });
    expectNoWrites();
  });

  it("refuses even when there are no prior AI findings to lose", async () => {
    mocks.findingFindMany.mockResolvedValue([]);

    const result = await runAllAnalysis(null, form());

    expect(result.success).toBeUndefined();
    expectNoWrites();
  });

  it("keeps the existing AI findings when a partial run fails for another reason", async () => {
    mocks.analyzeEngagement.mockReset();
    mocks.analyzeEngagement.mockRejectedValue(new Error("boom"));
    mocks.analyzeEngagement.mockResolvedValueOnce([FINDING]);

    const result = await runAllAnalysis(null, form());

    expect(result.success).toBeUndefined();
    expect(result.error).toMatch(/a partial run does not replace them; existing AI findings were kept/);
    expectNoWrites();
  });

  it("names the failed foci by their fixed labels, never the error text", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    mocks.analyzeEngagement.mockReset();
    mocks.analyzeEngagement.mockImplementation(async ({ focus }: { focus: string }) => {
      if (focus === "zero_trust" || focus === "resilience") throw new Error("provider said customer-secret-text");
      return focus === "general" ? [FINDING] : [];
    });

    const result = await runAllAnalysis(null, form());

    expect(result.error).toMatch(/^2 of 11 analysis types failed \(Zero Trust, Resilience Assumptions\)/);
    expect(result.error).not.toContain("customer-secret-text");
    expect(errorSpy).toHaveBeenCalledWith(
      "[runAllAnalysis][error]",
      { failedFoci: ["Zero Trust", "Resilience Assumptions"] },
      expect.anything(),
    );
    expect(JSON.stringify(errorSpy.mock.calls)).not.toContain("customer-secret-text");
    errorSpy.mockRestore();
  });
});
