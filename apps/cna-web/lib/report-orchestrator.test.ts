import { beforeEach, describe, expect, it, vi } from "vitest";

// CORE #179: an engine configuration refusal (e.g. BYO without its data-egress
// acknowledgement) must fail the comprehensive report, not degrade every
// section into a placeholder that the background job then marks COMPLETED.

const mocks = vi.hoisted(() => ({ generateAiCompletion: vi.fn() }));

vi.mock("@/lib/ai-engine", () => ({ generateAiCompletion: mocks.generateAiCompletion }));
vi.mock("@/lib/openai", () => ({
  fetchMsLearnContext: vi.fn().mockResolvedValue(""),
  summarizeTopology: vi.fn().mockReturnValue(""),
}));

import { AiEngineUnavailableError } from "@/lib/ai-engine-rules";
import { generateComprehensiveReport } from "@/lib/report-orchestrator";
import type { DeliverableContext } from "@/lib/openai";

const REFUSAL = "Bring-your-own AI is blocked until an admin records the data-egress acknowledgement.";

function ctx(findings: unknown[]): DeliverableContext {
  return {
    title: "Assessment",
    clientOrg: "Contoso",
    engagementName: "Eng",
    findings,
    topologyJson: null,
    credentialsInfo: [],
    documents: [],
  } as unknown as DeliverableContext;
}

const FINDING = {
  id: "f1",
  title: "Open NSG rule",
  severity: "HIGH",
  category: "Network Security",
  description: "Inbound any/any",
  recommendation: "Restrict",
};

beforeEach(() => {
  vi.clearAllMocks();
  mocks.generateAiCompletion.mockRejectedValue(new AiEngineUnavailableError(REFUSAL));
});

describe("generateComprehensiveReport engine refusal (CORE #179)", () => {
  it("rejects with the refusal instead of publishing placeholder sections", async () => {
    await expect(generateComprehensiveReport(ctx([FINDING]))).rejects.toBeInstanceOf(AiEngineUnavailableError);
  });

  it("does not retry a section on a configuration refusal", async () => {
    await expect(generateComprehensiveReport(ctx([FINDING]))).rejects.toThrow(REFUSAL);
    // First batch only, one call per section, no retry pass.
    expect(mocks.generateAiCompletion.mock.calls.length).toBeLessThanOrEqual(2);
  });

  it("rejects when only the executive-summary synthesis is refused", async () => {
    // Every domain section completes; only the synthesis pass is refused, so
    // this fails if the executive-summary catch stops rethrowing the refusal.
    let synthesis = false;
    const sectionsCompleted: string[] = [];
    mocks.generateAiCompletion.mockImplementation(async () => {
      if (synthesis) throw new AiEngineUnavailableError(REFUSAL);
      return "SUMMARY: ok\n\nSection body.";
    });
    const progress = vi.fn(async (step: { stepId: string; status: string }) => {
      if (step.stepId === "executive" && step.status === "running") synthesis = true;
      else if (step.status === "done") sectionsCompleted.push(step.stepId);
    });

    await expect(generateComprehensiveReport(ctx([FINDING]), progress)).rejects.toThrow(REFUSAL);
    expect(synthesis).toBe(true);
    expect(sectionsCompleted.length).toBeGreaterThan(0);
    expect(sectionsCompleted).not.toContain("executive");
  });
});
