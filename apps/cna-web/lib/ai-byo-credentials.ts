import { decrypt, encrypt } from "./crypto";
import { prisma } from "./prisma";
import { BYO_PROBE_BUDGET, createAnthropicClient, createOpenAiClient } from "./ai-provider-clients";

import {
  AiEngineConfigurationError,
  assertByoProviderAllowed,
  clean,
  configuredByoAiProviders,
  normalizeAiMode,
  type ByoProvider,
} from "./ai-engine-rules";

/**
 * Bring-your-own AI provider keys — the only secrets an admin enters in the
 * app UI. Stored as AppSetting rows (global singletons, like ai.activeEngine),
 * AES-256-GCM encrypted with the same lib/crypto.ts helper the cloud
 * credentials use. cna-api reads the same rows and decrypts them with
 * cna/core/credential_crypto.py — keep the key names in sync with
 * apps/cna-api/routers/chat.py.
 *
 *   ai.byo.<provider>.apiKey   encrypted blob
 *   ai.byo.<provider>.keyHint  last four characters, for the admin page
 *   ai.byo.<provider>.model    optional model override
 *
 * Decrypted keys never leave the server and are never returned to the client.
 */

type ByoField = "apiKey" | "keyHint" | "model";

export function byoSettingKey(provider: ByoProvider, field: ByoField): string {
  return `ai.byo.${provider}.${field}`;
}

export type ByoCredentialStatus = {
  configured: boolean;
  hint: string | null;
  model: string | null;
};

export type ByoCredentialPresence = Record<ByoProvider, ByoCredentialStatus>;

export const PROVIDER_LABELS: Readonly<Record<ByoProvider, string>> = {
  anthropic: "Anthropic Claude",
  openai: "OpenAI",
};

function allowedProviders(): ByoProvider[] {
  if (normalizeAiMode(process.env.CNA_AI_MODE) !== "byo-api") {
    throw new AiEngineConfigurationError("BYO API keys are unavailable in saas mode.");
  }
  return configuredByoAiProviders();
}

function assertProviderAllowed(provider: ByoProvider): void {
  assertByoProviderAllowed(provider, allowedProviders());
}

export function emptyByoPresence(): ByoCredentialPresence {
  return {
    anthropic: { configured: false, hint: null, model: null },
    openai: { configured: false, hint: null, model: null },
  };
}

/** Presence + hint only — never decrypts. Safe to feed to the admin page. */
export async function getByoCredentialPresence(): Promise<ByoCredentialPresence> {
  const providers = allowedProviders();
  const keys = providers.flatMap((provider) =>
    (["apiKey", "keyHint", "model"] as const).map((field) => byoSettingKey(provider, field)),
  );
  const rows = await prisma.appSetting.findMany({
    where: { key: { in: keys } },
    select: { key: true, value: true },
  });
  const byKey = new Map(rows.map((row) => [row.key, row.value]));

  const presence = emptyByoPresence();
  for (const provider of providers) {
    presence[provider] = {
      configured: Boolean(clean(byKey.get(byoSettingKey(provider, "apiKey")))),
      hint: clean(byKey.get(byoSettingKey(provider, "keyHint"))) || null,
      model: clean(byKey.get(byoSettingKey(provider, "model"))) || null,
    };
  }
  return presence;
}

/** Server-only: the plaintext key for a transport call. */
export async function getDecryptedByoApiKey(provider: ByoProvider): Promise<string | null> {
  assertProviderAllowed(provider);
  const row = await prisma.appSetting.findUnique({
    where: { key: byoSettingKey(provider, "apiKey") },
    select: { value: true },
  });
  const blob = clean(row?.value);
  return blob ? decrypt(blob) : null;
}

export class ByoKeyRejectedError extends Error {}

/**
 * Light-probe the key against the provider's models endpoint so a typo or a
 * revoked key surfaces at save time instead of on the first analysis run.
 * Only the HTTP status is reported back — never the key.
 */
export async function probeByoApiKey(provider: ByoProvider, apiKey: string): Promise<void> {
  assertProviderAllowed(provider);
  try {
    if (provider === "anthropic") {
      await createAnthropicClient(apiKey, BYO_PROBE_BUDGET).models.list({ limit: 1 });
    } else {
      await createOpenAiClient(apiKey, BYO_PROBE_BUDGET).models.list();
    }
  } catch (error) {
    const status = (error as { status?: number }).status;
    if (status === 401 || status === 403) {
      throw new ByoKeyRejectedError(`${PROVIDER_LABELS[provider]} rejected this API key (HTTP ${status}).`);
    }
    throw new ByoKeyRejectedError(
      `Could not verify the ${PROVIDER_LABELS[provider]} key${status ? ` (HTTP ${status})` : ""}. Check egress to the provider and try again.`,
    );
  }
}

/**
 * Result of a key save or clear: whether a recorded data-egress acknowledgement
 * was withdrawn by it, so the caller can audit the withdrawal (CORE #179, R-2).
 */
export type ByoKeyChangeResult = { ackWithdrawn: boolean };

export async function setByoApiKey(
  provider: ByoProvider,
  apiKey: string,
  updatedBy?: string,
  options: { probe?: boolean } = {},
): Promise<ByoKeyChangeResult> {
  assertProviderAllowed(provider);
  const key = apiKey.trim();
  if (!key) throw new Error("API key must not be empty.");
  if (options.probe ?? true) await probeByoApiKey(provider, key);

  const hint = key.slice(-4);
  const encrypted = encrypt(key);
  const [, , ackDeleted] = await prisma.$transaction([
    prisma.appSetting.upsert({
      where: { key: byoSettingKey(provider, "apiKey") },
      create: { key: byoSettingKey(provider, "apiKey"), value: encrypted, updatedBy },
      update: { value: encrypted, updatedBy },
    }),
    prisma.appSetting.upsert({
      where: { key: byoSettingKey(provider, "keyHint") },
      create: { key: byoSettingKey(provider, "keyHint"), value: hint, updatedBy },
      update: { value: hint, updatedBy },
    }),
    // A new key is a new egress decision (CORE #179, M-2): withdraw the ack.
    prisma.appSetting.deleteMany({ where: { key: BYO_DATA_EGRESS_ACK_KEY } }),
  ]);
  return { ackWithdrawn: ackDeleted.count > 0 };
}

/**
 * Removes the key and its hint; a model override is kept for the next key.
 * The data-egress acknowledgement is withdrawn with it (CORE #179, M-2).
 */
export async function clearByoApiKey(provider: ByoProvider): Promise<ByoKeyChangeResult> {
  const [, ackDeleted] = await prisma.$transaction([
    prisma.appSetting.deleteMany({
      where: { key: { in: [byoSettingKey(provider, "apiKey"), byoSettingKey(provider, "keyHint")] } },
    }),
    prisma.appSetting.deleteMany({ where: { key: BYO_DATA_EGRESS_ACK_KEY } }),
  ]);
  return { ackWithdrawn: ackDeleted.count > 0 };
}

/**
 * Data-egress acknowledgement (CORE #179, F-01). In byo-api mode the
 * assessment context leaves the appliance for a third-party provider, so no
 * BYO completion runs until an admin has recorded that the customer accepts
 * it. Stored as one AppSetting row (JSON: actor id, actor email, timestamp,
 * and the sorted provider list it covers); cna-api reads the same key — keep
 * it in sync with apps/cna-api/routers/chat.py BYO_DATA_EGRESS_ACK_KEY.
 *
 * The ack is bound to what it approved: it is void when CNA_BYO_AI_PROVIDERS
 * no longer matches its provider list, and it is deleted whenever a BYO key is
 * saved or cleared, so a new provider or a new key needs a fresh decision.
 */
export const BYO_DATA_EGRESS_ACK_KEY = "ai.byo.dataEgressAck";

export type ByoDataEgressAck = {
  actorId: string;
  actorEmail: string | null;
  acknowledgedAt: string;
  providers: ByoProvider[];
};

/** Canonical provider list for the ack: unique and sorted. */
function ackProviders(providers: readonly ByoProvider[]): ByoProvider[] {
  return [...new Set(providers)].sort();
}

function sameProviders(a: readonly string[], b: readonly string[]): boolean {
  return a.length === b.length && a.every((value, index) => value === b[index]);
}

function parseByoDataEgressAck(
  value: string | null | undefined,
  configured: readonly ByoProvider[],
): ByoDataEgressAck | null {
  const raw = clean(value);
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw) as Partial<Record<keyof ByoDataEgressAck, unknown>>;
    if (typeof parsed.actorId !== "string" || !parsed.actorId) return null;
    if (typeof parsed.acknowledgedAt !== "string" || !parsed.acknowledgedAt) return null;
    if (!Array.isArray(parsed.providers) || !parsed.providers.every((p) => typeof p === "string")) {
      return null;
    }
    const expected = ackProviders(configured);
    if (!sameProviders([...(parsed.providers as string[])].sort(), expected)) return null;
    return {
      actorId: parsed.actorId,
      actorEmail: typeof parsed.actorEmail === "string" ? parsed.actorEmail : null,
      acknowledgedAt: parsed.acknowledgedAt,
      providers: expected,
    };
  } catch {
    return null;
  }
}

/**
 * The recorded acknowledgement, or null when none exists or it no longer
 * covers the configured providers. Refuses in saas mode.
 */
export async function getByoDataEgressAck(): Promise<ByoDataEgressAck | null> {
  const providers = allowedProviders();
  const row = await prisma.appSetting.findUnique({
    where: { key: BYO_DATA_EGRESS_ACK_KEY },
    select: { value: true },
  });
  return parseByoDataEgressAck(row?.value, providers);
}

export async function setByoDataEgressAck(
  actorId: string,
  actorEmail: string | null,
  now: Date = new Date(),
): Promise<ByoDataEgressAck> {
  const providers = ackProviders(allowedProviders());
  if (providers.length === 0) {
    throw new AiEngineConfigurationError("No BYO AI providers are configured to acknowledge.");
  }
  if (!clean(actorId)) throw new Error("An acknowledging admin is required.");
  const ack: ByoDataEgressAck = { actorId, actorEmail, acknowledgedAt: now.toISOString(), providers };
  const value = JSON.stringify(ack);
  await prisma.appSetting.upsert({
    where: { key: BYO_DATA_EGRESS_ACK_KEY },
    create: { key: BYO_DATA_EGRESS_ACK_KEY, value, updatedBy: actorId },
    update: { value, updatedBy: actorId },
  });
  return ack;
}

export async function clearByoDataEgressAck(): Promise<void> {
  allowedProviders();
  await prisma.appSetting.deleteMany({ where: { key: BYO_DATA_EGRESS_ACK_KEY } });
}

export async function setByoModel(
  provider: ByoProvider,
  model: string | null,
  updatedBy?: string,
): Promise<void> {
  const value = clean(model);
  const key = byoSettingKey(provider, "model");
  if (!value) {
    await prisma.appSetting.deleteMany({ where: { key } });
    return;
  }
  assertProviderAllowed(provider);
  await prisma.appSetting.upsert({
    where: { key },
    create: { key, value, updatedBy },
    update: { value, updatedBy },
  });
}
