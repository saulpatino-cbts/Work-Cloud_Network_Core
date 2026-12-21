import Anthropic from "@anthropic-ai/sdk";
import OpenAI from "openai";

/**
 * Pinned SDK clients for the bring-your-own AI providers (CORE #179, F-07/F-08).
 *
 * Both SDKs read ANTHROPIC_BASE_URL / OPENAI_BASE_URL from the environment when
 * no baseURL is passed, so an injected or misconfigured variable could send the
 * admin-entered key and the customer prompt to another host. Every BYO client
 * is built here with an explicit, declared base URL and explicit timeout and
 * retry budgets. Keep the URLs in sync with cna/ai_engine/chat_agent.py.
 */

export const ANTHROPIC_API_BASE_URL = "https://api.anthropic.com";
export const OPENAI_API_BASE_URL = "https://api.openai.com/v1";

/** Save-time key probe: one quick call, no retries. */
export const BYO_PROBE_TIMEOUT_MS = 10_000;
export const BYO_PROBE_MAX_RETRIES = 0;

/**
 * Analysis/deliverable completions can produce up to 16,000 tokens, so the
 * per-request budget is generous but bounded (the SDK default is 10 minutes).
 */
export const BYO_COMPLETION_TIMEOUT_MS = 300_000;
export const BYO_COMPLETION_MAX_RETRIES = 1;

export type ByoClientBudget = {
  timeout: number;
  maxRetries: number;
};

export const BYO_PROBE_BUDGET: Readonly<ByoClientBudget> = {
  timeout: BYO_PROBE_TIMEOUT_MS,
  maxRetries: BYO_PROBE_MAX_RETRIES,
};

export const BYO_COMPLETION_BUDGET: Readonly<ByoClientBudget> = {
  timeout: BYO_COMPLETION_TIMEOUT_MS,
  maxRetries: BYO_COMPLETION_MAX_RETRIES,
};

export function createAnthropicClient(apiKey: string, budget: Readonly<ByoClientBudget>): Anthropic {
  return new Anthropic({
    apiKey,
    baseURL: ANTHROPIC_API_BASE_URL,
    timeout: budget.timeout,
    maxRetries: budget.maxRetries,
  });
}

export function createOpenAiClient(apiKey: string, budget: Readonly<ByoClientBudget>): OpenAI {
  return new OpenAI({
    apiKey,
    baseURL: OPENAI_API_BASE_URL,
    timeout: budget.timeout,
    maxRetries: budget.maxRetries,
  });
}
