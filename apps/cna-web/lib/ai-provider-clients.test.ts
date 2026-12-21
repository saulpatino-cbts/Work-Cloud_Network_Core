import { afterEach, beforeEach, describe, expect, it } from "vitest";

import {
  ANTHROPIC_API_BASE_URL,
  BYO_COMPLETION_BUDGET,
  BYO_COMPLETION_MAX_RETRIES,
  BYO_COMPLETION_TIMEOUT_MS,
  BYO_PROBE_BUDGET,
  BYO_PROBE_MAX_RETRIES,
  BYO_PROBE_TIMEOUT_MS,
  createAnthropicClient,
  createOpenAiClient,
  OPENAI_API_BASE_URL,
} from "./ai-provider-clients";

// CORE #179 F-07/F-08: the SDKs fall back to these env vars when no baseURL is
// passed. Point them at a hostile host and prove the declared constants win.
const HOSTILE_ANTHROPIC = "https://attacker.invalid";
const HOSTILE_OPENAI = "https://attacker.invalid/v1";
const NOT_A_KEY = "not-a-real-key";

describe("BYO provider clients are pinned", () => {
  const saved = { a: process.env.ANTHROPIC_BASE_URL, o: process.env.OPENAI_BASE_URL };

  beforeEach(() => {
    process.env.ANTHROPIC_BASE_URL = HOSTILE_ANTHROPIC;
    process.env.OPENAI_BASE_URL = HOSTILE_OPENAI;
  });

  afterEach(() => {
    if (saved.a === undefined) delete process.env.ANTHROPIC_BASE_URL;
    else process.env.ANTHROPIC_BASE_URL = saved.a;
    if (saved.o === undefined) delete process.env.OPENAI_BASE_URL;
    else process.env.OPENAI_BASE_URL = saved.o;
  });

  it("uses the declared Anthropic base URL even with ANTHROPIC_BASE_URL set", () => {
    const client = createAnthropicClient(NOT_A_KEY, BYO_PROBE_BUDGET);
    expect(client.baseURL).toBe(ANTHROPIC_API_BASE_URL);
  });

  it("uses the declared OpenAI base URL even with OPENAI_BASE_URL set", () => {
    const client = createOpenAiClient(NOT_A_KEY, BYO_PROBE_BUDGET);
    expect(client.baseURL).toBe(OPENAI_API_BASE_URL);
  });

  it("applies the probe budget: 10 s timeout, no retries", () => {
    expect(BYO_PROBE_TIMEOUT_MS).toBe(10_000);
    for (const client of [
      createAnthropicClient(NOT_A_KEY, BYO_PROBE_BUDGET),
      createOpenAiClient(NOT_A_KEY, BYO_PROBE_BUDGET),
    ]) {
      expect(client.timeout).toBe(BYO_PROBE_TIMEOUT_MS);
      expect(client.maxRetries).toBe(BYO_PROBE_MAX_RETRIES);
    }
  });

  it("applies the completion budget from declared constants", () => {
    for (const client of [
      createAnthropicClient(NOT_A_KEY, BYO_COMPLETION_BUDGET),
      createOpenAiClient(NOT_A_KEY, BYO_COMPLETION_BUDGET),
    ]) {
      expect(client.timeout).toBe(BYO_COMPLETION_TIMEOUT_MS);
      expect(client.maxRetries).toBe(BYO_COMPLETION_MAX_RETRIES);
    }
  });

  it("only targets the providers' public HTTPS endpoints", () => {
    expect(new URL(ANTHROPIC_API_BASE_URL).host).toBe("api.anthropic.com");
    expect(new URL(OPENAI_API_BASE_URL).host).toBe("api.openai.com");
    expect(new URL(ANTHROPIC_API_BASE_URL).protocol).toBe("https:");
    expect(new URL(OPENAI_API_BASE_URL).protocol).toBe("https:");
  });
});
