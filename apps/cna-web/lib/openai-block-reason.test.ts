import { describe, expect, it, vi } from "vitest";

vi.mock("@/lib/ai-engine", () => ({ generateAiCompletion: vi.fn() }));

import { LEGACY_BLOCK_REASON_PLACEHOLDER, promptSafeBlockReason, summarizeTopology } from "./openai";

// CORE #312 review M1: a block_reason stored before categorised reasons existed
// holds raw provider text and must not reach the model prompt.
const LEAKED = "AuthorizationFailed: client 'SENTINEL-312' on /subscriptions/0000-sentinel";

function blockedTopology(blockReason: string | null): string {
  return JSON.stringify({
    subscriptions: [
      { subscription_id: "sub-1", subscription_name: "Prod", discovery_blocked: true, block_reason: blockReason },
    ],
  });
}

describe("block_reason in the model prompt", () => {
  it("replaces a legacy free-text reason with a generic marker", () => {
    const prompt = summarizeTopology(blockedTopology(LEAKED));
    expect(prompt).not.toContain("SENTINEL-312");
    expect(prompt).toContain(`[BLOCKED: ${LEGACY_BLOCK_REASON_PLACEHOLDER}]`);
  });

  it("passes a categorised reason through unchanged", () => {
    const reason = "access_denied: Grant the service principal the Reader role on this subscription, then re-run discovery.";
    expect(summarizeTopology(blockedTopology(reason))).toContain(`[BLOCKED: ${reason}]`);
  });

  it("keeps the default for a missing reason", () => {
    expect(summarizeTopology(blockedTopology(null))).toContain("[BLOCKED: insufficient permissions]");
  });

  it.each(["access_denied", "opt_in_required", "throttled", "auth_failed", "other"])(
    "accepts the %s category",
    (category) => {
      expect(promptSafeBlockReason(`${category}: static text.`)).toBe(`${category}: static text.`);
    },
  );
});
