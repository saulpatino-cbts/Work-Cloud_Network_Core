import { createHash, randomUUID } from "node:crypto";

import type { Prisma } from "@prisma/client";

import { decrypt, encrypt } from "./crypto";
import { prisma } from "./prisma";
import { recordAuditEvent } from "./audit";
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
  const providers = configuredByoAiProviders();
  // An invalid CNA_AI_CONFIG_EPOCH blocks BYO like an invalid provider list (CORE #318).
  parseAiConfigEpoch(process.env[AI_CONFIG_EPOCH_ENV]);
  return providers;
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
  const current = currentByoConfig();
  const key = apiKey.trim();
  if (!key) throw new Error("API key must not be empty.");
  if (options.probe ?? true) await probeByoApiKey(provider, key);

  const hint = key.slice(-4);
  const encrypted = encrypt(key);
  // Lock order (CORE #318, R4): epoch row -> key rows -> ack row.
  return runByoTransaction(async (tx) => {
    await mintConfigEpochInTx(tx, current);
    await tx.appSetting.upsert({
      where: { key: byoSettingKey(provider, "apiKey") },
      create: { key: byoSettingKey(provider, "apiKey"), value: encrypted, updatedBy },
      update: { value: encrypted, updatedBy },
    });
    await tx.appSetting.upsert({
      where: { key: byoSettingKey(provider, "keyHint") },
      create: { key: byoSettingKey(provider, "keyHint"), value: hint, updatedBy },
      update: { value: hint, updatedBy },
    });
    // A new key is a new egress decision (CORE #179, M-2): withdraw the ack.
    const { count } = await tx.appSetting.deleteMany({ where: { key: BYO_DATA_EGRESS_ACK_KEY } });
    return { ackWithdrawn: count > 0 };
  });
}

/**
 * Removes the key and its hint; a model override is kept for the next key.
 * The data-egress acknowledgement is withdrawn with it (CORE #179, M-2), and a
 * new configuration epoch is minted in the same transaction (CORE #318, R2).
 * Works for a provider the configuration no longer enables (cleanup), and with
 * an invalid configuration: then an existing epoch row keeps its stored
 * configuration and an absent one is left for the next observation.
 */
export async function clearByoApiKey(provider: ByoProvider): Promise<ByoKeyChangeResult> {
  let current: ByoConfig | null;
  try {
    current = currentByoConfig();
  } catch (error) {
    if (!(error instanceof AiEngineConfigurationError)) throw error;
    current = null;
  }
  return runByoTransaction(async (tx) => {
    await mintConfigEpochInTx(tx, current);
    await tx.appSetting.deleteMany({
      where: { key: { in: [byoSettingKey(provider, "apiKey"), byoSettingKey(provider, "keyHint")] } },
    });
    const { count } = await tx.appSetting.deleteMany({ where: { key: BYO_DATA_EGRESS_ACK_KEY } });
    return { ackWithdrawn: count > 0 };
  });
}

/**
 * Data-egress acknowledgement (CORE #179, F-01). In byo-api mode the
 * assessment context leaves the appliance for a third-party provider, so no
 * BYO completion runs until an admin has recorded that the customer accepts
 * it. Stored as one AppSetting row (JSON: actor id, actor email, timestamp,
 * the sorted provider list it covers, the credential version it saw and the
 * configuration epoch it was confirmed under); cna-api reads the same key —
 * keep it in sync with apps/cna-api/routers/chat.py BYO_DATA_EGRESS_ACK_KEY.
 *
 * The ack is bound to what it approved: it is void when CNA_BYO_AI_PROVIDERS
 * no longer matches its provider list, when any stored key blob no longer
 * matches its credentialVersion, or when its configEpoch is not the stored
 * configuration epoch. Saving or clearing a key, or clearing the ack, deletes
 * it and mints a new epoch in one transaction, so a new provider, a new key or
 * a page loaded before a withdrawal needs a fresh decision.
 *
 * Configuration epoch (CORE #318 item 1). AppSetting `ai.byo.configEpoch`
 * holds `{"epoch": <random token>, "providers": [...], "deployEpoch": ...}`:
 * the BYO configuration last observed (sorted unique providers in byo-api
 * mode, [] otherwise, plus the optional deploy-supplied CNA_AI_CONFIG_EPOCH)
 * and a random token minted on every observed change. observeByoConfig()
 * records the current configuration under the epoch row lock and deletes any
 * ack not bound to the resulting token (a change, a legacy ack without
 * configEpoch, a malformed ack). A read validates an ack only against an epoch
 * row it saw equal to the current configuration in the same query as the ack
 * and key blobs; otherwise it observes and refuses that read. Every process
 * observes at startup and then every 60 s for its whole life (backing off
 * 5 s doubling to 300 s after a failure), in every mode including saas
 * (startByoConfigObservation()), so a replica re-fences an ack recorded by a
 * replica with another configuration within about a minute. An invalid
 * configuration (CNA_BYO_AI_PROVIDERS in byo-api, CNA_AI_CONFIG_EPOCH in any
 * mode) is never recorded, but the observation still deletes the ack
 * (audited as config-invalid) and, when it deleted one and the stored row is
 * valid, gives the stored configuration a fresh token so older forms are
 * stale (R2); requests and confirmations keep refusing with the configuration
 * error.
 * Lock order: epoch advisory lock -> epoch row -> key rows -> ack row. Keep in sync with
 * apps/cna-api/routers/chat.py; both test suites load
 * tests/fixtures/byo_config_epoch_vectors.json.
 *
 * Limits, stated rather than hidden:
 * - A configuration that ran only while the database was unreachable, in
 *   processes that all exited before it recovered, left no trace the core can
 *   read. Without CNA_AI_CONFIG_EPOCH, A -> A+B (never observed) -> A brings
 *   the A ack back. Closing that needs the deployment to supply a
 *   CNA_AI_CONFIG_EPOCH that changes on every AI configuration change,
 *   including a revert or rollback.
 * - Rolling deploys, or web and api with different configurations, fail
 *   closed: each replica keeps re-recording its own configuration and
 *   deleting the ack, so BYO is refused until the rollout finishes and an
 *   admin acknowledges again (availability, not consent, is lost).
 */
export const BYO_DATA_EGRESS_ACK_KEY = "ai.byo.dataEgressAck";
/** The configuration epoch row (CORE #318). Same key as chat.py BYO_CONFIG_EPOCH_KEY. */
export const BYO_CONFIG_EPOCH_KEY = "ai.byo.configEpoch";
export const BYO_CONFIG_LOCK_NAMESPACE = "cna.app-setting";
/** Optional deploy-supplied epoch; must be identical on web and api. */
export const AI_CONFIG_EPOCH_ENV = "CNA_AI_CONFIG_EPOCH";
const DEPLOY_EPOCH_PATTERN = /^[A-Za-z0-9._:-]{1,128}$/;
const AI_CONFIG_EPOCH_ERROR = `${AI_CONFIG_EPOCH_ENV} must be 1-128 characters from A-Z, a-z, 0-9, ".", "_", ":" and "-".`;

export const BYO_ACK_STALE_MESSAGE =
  "The bring-your-own AI providers, keys or acknowledgement changed since this page loaded. Reload the page, review the current configuration, and acknowledge again.";

/** The configuration an admin saw when acknowledging; rejected if it moved. */
export class ByoAckStaleError extends Error {
  constructor() {
    super(BYO_ACK_STALE_MESSAGE);
  }
}

export type ByoDataEgressAck = {
  actorId: string;
  actorEmail: string | null;
  acknowledgedAt: string;
  providers: ByoProvider[];
  credentialVersion: string;
  configEpoch: string;
};

/** What the admin page displays and the ack form submits back. */
export type ByoAckBinding = { providers: ByoProvider[]; credentialVersion: string; configEpoch: string };

/** The configuration observeByoConfig() records. */
export type ByoConfig = { providers: ByoProvider[]; deployEpoch: string | null };

/**
 * CNA_AI_CONFIG_EPOCH: trimmed; unset or blank is null; anything else must be
 * 1-128 characters of [A-Za-z0-9._:-] or it is a configuration error that
 * blocks BYO and makes observation write nothing (CORE #318, R7). The value is
 * never echoed.
 */
export function parseAiConfigEpoch(value: string | null | undefined): string | null {
  const trimmed = (value ?? "").trim();
  if (!trimmed) return null;
  if (!DEPLOY_EPOCH_PATTERN.test(trimmed)) throw new AiEngineConfigurationError(AI_CONFIG_EPOCH_ERROR);
  return trimmed;
}

/**
 * The configuration in force: the unique sorted configured providers in
 * byo-api mode, [] otherwise, and the deploy epoch. Throws
 * AiEngineConfigurationError on an invalid CNA_BYO_AI_PROVIDERS (byo-api only)
 * or CNA_AI_CONFIG_EPOCH (any mode).
 */
export function currentByoConfig(): ByoConfig {
  const deployEpoch = parseAiConfigEpoch(process.env[AI_CONFIG_EPOCH_ENV]);
  const providers =
    normalizeAiMode(process.env.CNA_AI_MODE) === "byo-api" ? ackProviders(configuredByoAiProviders()) : [];
  return { providers, deployEpoch };
}

/** Canonical provider list for the ack: unique and sorted. */
function ackProviders(providers: readonly string[]): ByoProvider[] {
  return [...new Set(providers)].sort() as ByoProvider[];
}

function sameProviders(a: readonly string[], b: readonly string[]): boolean {
  return a.length === b.length && a.every((value, index) => value === b[index]);
}

type StoredByoConfig = { epoch: string; providers: string[]; deployEpoch: string | null };

/** The epoch row, or null when absent or malformed (a missing deployEpoch is null). */
function parseStoredByoConfig(value: string | null | undefined): StoredByoConfig | null {
  if (typeof value !== "string") return null;
  let parsed: unknown;
  try {
    parsed = JSON.parse(value);
  } catch {
    return null;
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return null;
  const { epoch, providers, deployEpoch } = parsed as Record<string, unknown>;
  if (typeof epoch !== "string" || !epoch) return null;
  if (!Array.isArray(providers) || !providers.every((p) => typeof p === "string")) return null;
  if (deployEpoch !== undefined && deployEpoch !== null && typeof deployEpoch !== "string") return null;
  return { epoch, providers: providers as string[], deployEpoch: (deployEpoch as string | null | undefined) ?? null };
}

/**
 * True when the stored epoch row records `current`: a well-formed row with a
 * non-empty epoch token, its provider list (sorted, duplicates kept) equal to
 * the unique sorted current providers, and the same deploy epoch. Must agree
 * with apps/cna-api/routers/chat.py; both suites load the configMatch vectors
 * in tests/fixtures/byo_config_epoch_vectors.json.
 */
export function byoConfigMatches(
  storedValue: string | null | undefined,
  current: { providers: readonly string[]; deployEpoch: string | null },
): boolean {
  const stored = parseStoredByoConfig(storedValue);
  return (
    stored !== null &&
    sameProviders([...stored.providers].sort(), ackProviders(current.providers)) &&
    stored.deployEpoch === current.deployEpoch
  );
}

/**
 * True when an ack's configEpoch is the stored epoch token: both non-empty
 * strings and equal. A legacy ack (no configEpoch) is never bound. Must agree
 * with chat.py; both suites load the ackEpochBinding vectors.
 */
export function ackBoundToEpoch(ackConfigEpoch: unknown, storedEpoch: string | null | undefined): boolean {
  return typeof ackConfigEpoch === "string" && ackConfigEpoch !== "" && typeof storedEpoch === "string" &&
    storedEpoch !== "" && ackConfigEpoch === storedEpoch;
}

/** The ack's configEpoch field when it is a string, else null (legacy or malformed ack). */
function ackConfigEpochOf(ackValue: string | null | undefined): string | null {
  try {
    const parsed: unknown = JSON.parse(ackValue ?? "");
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return null;
    const value = (parsed as { configEpoch?: unknown }).configEpoch;
    return typeof value === "string" ? value : null;
  } catch {
    return null;
  }
}

/**
 * Canonical input of the credential version: `<provider>:<encrypted blob>`
 * lines, joined by newlines, for the unique sorted providers (blob trimmed,
 * missing key = empty blob). Must produce the same string as
 * apps/cna-api/routers/chat.py _byo_credential_version_input(); both test
 * suites pin the same canonical strings.
 */
export function byoCredentialVersionInput(
  providers: readonly ByoProvider[],
  blobs: ReadonlyMap<string, string | null | undefined>,
): string {
  return ackProviders(providers)
    .map((provider) => `${provider}:${(blobs.get(byoSettingKey(provider, "apiKey")) ?? "").trim()}`)
    .join("\n");
}

/**
 * Fingerprint of the stored key blobs the ack covers: SHA-256 hex of
 * byoCredentialVersionInput(). Encryption uses a random IV, so every save
 * changes it.
 */
export function byoCredentialVersion(
  providers: readonly ByoProvider[],
  blobs: ReadonlyMap<string, string | null | undefined>,
): string {
  return createHash("sha256").update(byoCredentialVersionInput(providers, blobs), "utf8").digest("hex");
}

type ByoEgressSnapshot = ByoAckBinding & {
  /** The ack row's value, or null when absent or refused for this read. */
  ackValue: string | null;
  /** The epoch token of a row this read saw equal to the current configuration, else null. */
  storedEpoch: string | null;
  blobs: ReadonlyMap<string, string>;
};

/**
 * True when `ackValue` is an ack with a well-formed provider list that is not
 * the `current` set (compared as parseByoDataEgressAck does: the ack's list
 * sorted, against the unique sorted current set). An unparsable ack is not
 * "changed". Used to pick the withdrawal audit reason. Must agree with
 * apps/cna-api/routers/chat.py _byo_ack_provider_set_changed(); both test
 * suites pin the same vectors.
 */
export function byoAckProviderSetChanged(ackValue: string | null | undefined, current: readonly string[]): boolean {
  const acked = ackedProviderList(ackValue);
  return acked !== null && !sameProviders(acked, ackProviders(current));
}

/** The ack's provider list, sorted; null when the ack or its list is malformed. */
function ackedProviderList(ackValue: string | null | undefined): string[] | null {
  const raw = clean(ackValue);
  if (!raw) return null;
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return null;
  const acked = (parsed as { providers?: unknown }).providers;
  if (!Array.isArray(acked) || !acked.every((p) => typeof p === "string")) return null;
  return [...(acked as string[])].sort();
}

/** Audit reasons for an automatic withdrawal (the key-change reason lives in the admin action). */
export const ACK_WITHDRAWN_BY_PROVIDER_CHANGE = "provider-change";
export const ACK_WITHDRAWN_BY_BYO_DISABLED = "byo-disabled";
export const ACK_WITHDRAWN_BY_CONFIG_EPOCH = "config-epoch-change";
/** Withdrawn because the configuration in force is invalid (PR #332 review, F2). */
export const ACK_WITHDRAWN_BY_CONFIG_INVALID = "config-invalid";
/** Actor role recorded when the system, not an admin, withdrew the ack. */
export const SYSTEM_AUDIT_ROLE = "system";
/** Upper bound on the startup observation, so an unreachable database cannot delay boot. */
export const BYO_ACK_STARTUP_TIMEOUT_MS = 5_000;
/**
 * Local lock and statement timeouts on every BYO configuration and ack
 * transaction (PR #305 review), so a held row lock fails the call instead of
 * hanging a request. Same values as BYO_ACK_LOCK_TIMEOUT_MS /
 * BYO_ACK_STATEMENT_TIMEOUT_MS in apps/cna-api/routers/chat.py.
 */
export const BYO_ACK_LOCK_TIMEOUT_MS = 5_000;
export const BYO_ACK_STATEMENT_TIMEOUT_MS = 5_000;
/** Prisma's own bound on those transactions; above the statement timeout. */
export const BYO_ACK_TRANSACTION_TIMEOUT_MS = 10_000;
/** Background observation retry (CORE #318, R6): 5 s doubling, capped at 300 s. */
export const BYO_OBSERVE_RETRY_INITIAL_MS = 5_000;
export const BYO_OBSERVE_RETRY_MAX_MS = 300_000;
/** Steady-state re-observation after a committed one (PR #332 review, F3). */
export const BYO_OBSERVE_REOBSERVE_INTERVAL_MS = 60_000;

type Tx = Prisma.TransactionClient;

/** One interactive transaction under SET LOCAL lock and statement timeouts. */
function runByoTransaction<T>(fn: (tx: Tx) => Promise<T>): Promise<T> {
  return prisma.$transaction(
    async (tx) => {
      // set_config(..., true) is SET LOCAL: it ends with this transaction.
      await tx.$queryRaw`SELECT set_config('lock_timeout', ${`${BYO_ACK_LOCK_TIMEOUT_MS}ms`}, true), set_config('statement_timeout', ${`${BYO_ACK_STATEMENT_TIMEOUT_MS}ms`}, true)`;
      // A row lock cannot serialize first insertion with a withdrawal that sees no row.
      await tx.$executeRaw`SELECT pg_advisory_xact_lock(hashtext(${BYO_CONFIG_LOCK_NAMESPACE}), hashtext(${BYO_CONFIG_EPOCH_KEY}))`;
      return fn(tx);
    },
    { timeout: BYO_ACK_TRANSACTION_TIMEOUT_MS },
  );
}

function epochRowValue(config: { providers: readonly string[]; deployEpoch: string | null }, epoch: string): string {
  return JSON.stringify({ epoch, providers: [...config.providers], deployEpoch: config.deployEpoch });
}

/** First run: the row for `current` with a fresh token; a no-op when the row exists. */
async function insertConfigEpochIfAbsent(tx: Tx, current: ByoConfig): Promise<void> {
  await tx.$executeRaw`INSERT INTO "AppSetting" (key, value, "updatedAt") VALUES (${BYO_CONFIG_EPOCH_KEY}, ${epochRowValue(current, randomUUID())}, NOW()) ON CONFLICT (key) DO NOTHING`;
}

async function lockConfigEpochRow(tx: Tx): Promise<{ value: string } | null> {
  const rows = await tx.$queryRaw<Array<{ value: string }>>`SELECT value FROM "AppSetting" WHERE key = ${BYO_CONFIG_EPOCH_KEY} FOR UPDATE`;
  return rows[0] ?? null;
}

async function writeConfigEpochRow(
  tx: Tx,
  config: { providers: readonly string[]; deployEpoch: string | null },
): Promise<string> {
  const epoch = randomUUID();
  await tx.$executeRaw`UPDATE "AppSetting" SET value = ${epochRowValue(config, epoch)}, "updatedAt" = NOW() WHERE key = ${BYO_CONFIG_EPOCH_KEY}`;
  return epoch;
}

async function lockAckRow(tx: Tx): Promise<{ value: string } | null> {
  const rows = await tx.$queryRaw<Array<{ value: string }>>`SELECT value FROM "AppSetting" WHERE key = ${BYO_DATA_EGRESS_ACK_KEY} FOR UPDATE`;
  return rows[0] ?? null;
}

/**
 * Admin withdrawal path (CORE #318, R2): under the epoch row lock, replace the
 * token with a fresh one for the same stored configuration, so any form loaded
 * before this transaction is stale. An absent row is created for `current`; a
 * malformed row is rewritten for `current`. With no valid `current` (invalid
 * configuration) an absent or malformed row is left alone: nothing validates
 * against it, and the next valid observation mints a fresh token.
 */
async function mintConfigEpochInTx(tx: Tx, current: ByoConfig | null): Promise<void> {
  if (current) await insertConfigEpochIfAbsent(tx, current);
  const row = await lockConfigEpochRow(tx);
  if (!row) return;
  const base = parseStoredByoConfig(row.value) ?? current;
  if (base) await writeConfigEpochRow(tx, base);
}

export type ByoConfigObservation = {
  /** The stored epoch token after this observation; null for an invalid configuration. */
  epoch: string | null;
  /** Whether the stored configuration differed and a new token was minted. */
  changed: boolean;
  /** The ack row deleted because it was not bound to `epoch`, or null. */
  deletedAckValue: string | null;
  /**
   * Set (to the error class name) when the configuration in force is invalid:
   * the observation only withdrew the ack and recorded nothing (F2).
   */
  invalidConfiguration?: string;
};

/** Deletes the ack row if it still holds `ackValue`; returns the deleted value. */
async function deleteAckRowInTx(tx: Tx, ackValue: string): Promise<string | null> {
  const deleted = await tx.$queryRaw<Array<{ value: string }>>`DELETE FROM "AppSetting" WHERE key = ${BYO_DATA_EGRESS_ACK_KEY} AND value = ${ackValue} RETURNING value`;
  return deleted[0]?.value ?? null;
}

/**
 * Invalid configuration (PR #332 review, F2): under the same lock order
 * (epoch row FOR UPDATE when it exists, then the ack row), delete the ack.
 * The invalid configuration itself is never recorded: the epoch row is never
 * inserted, and its stored providers and deployEpoch are never changed.
 *
 * When (and only when) an ack row was deleted AND the locked epoch row parses
 * as a valid stored configuration, the row is rewritten for that same stored
 * configuration with a fresh token (the R2 rule `mintConfigEpochInTx` applies
 * with no valid `current`), so a form loaded before this withdrawal is stale
 * once the configuration is valid again. With no ack, or an absent or
 * malformed row, nothing is written, so a long-running invalid replica does
 * not churn the token on every re-observation.
 */
async function withdrawAckForInvalidConfigInTx(tx: Tx): Promise<string | null> {
  const row = await lockConfigEpochRow(tx);
  const ack = await lockAckRow(tx);
  const deleted = ack ? await deleteAckRowInTx(tx, ack.value) : null;
  if (deleted !== null && row) {
    const stored = parseStoredByoConfig(row.value);
    if (stored) await writeConfigEpochRow(tx, stored);
  }
  return deleted;
}

async function observeByoConfigInTx(tx: Tx, current: ByoConfig): Promise<ByoConfigObservation> {
  await insertConfigEpochIfAbsent(tx, current);
  const row = await lockConfigEpochRow(tx);
  if (!row) throw new Error("BYO configuration epoch row is missing after insert.");
  const stored = parseStoredByoConfig(row.value);
  let epoch: string;
  let changed = false;
  if (stored && byoConfigMatches(row.value, current)) {
    epoch = stored.epoch;
  } else {
    epoch = await writeConfigEpochRow(tx, current);
    changed = true;
  }
  // R3: retire any ack not bound to the epoch now stored — a change, a legacy
  // ack without configEpoch (also on the first-run insert), a malformed ack.
  let deletedAckValue: string | null = null;
  const ack = await lockAckRow(tx);
  if (ack && !ackBoundToEpoch(ackConfigEpochOf(ack.value), epoch)) {
    deletedAckValue = await deleteAckRowInTx(tx, ack.value);
  }
  return { epoch, changed, deletedAckValue };
}

/**
 * Audit reason for an ack the system withdrew: byo-disabled when no provider
 * is configured now, provider-change when the deleted ack named another
 * provider set, config-epoch-change otherwise (a deploy-epoch change, a legacy
 * or stale-epoch ack, a malformed ack).
 */
export function byoAckWithdrawalReason(deletedAckValue: string, currentProviders: readonly string[]): string {
  if (currentProviders.length === 0) return ACK_WITHDRAWN_BY_BYO_DISABLED;
  if (byoAckProviderSetChanged(deletedAckValue, currentProviders)) return ACK_WITHDRAWN_BY_PROVIDER_CHANGE;
  return ACK_WITHDRAWN_BY_CONFIG_EPOCH;
}

/**
 * Records the current BYO configuration (CORE #318 item 1), in one
 * transaction under the epoch row lock: insert the row on first run, mint a
 * fresh token when the stored configuration differs, and delete an ack not
 * bound to the resulting token. After commit, a deletion is audited once as
 * `ai.byo-egress-ack.clear` with a system actor (best effort).
 *
 * An invalid CNA_BYO_AI_PROVIDERS (byo-api) or CNA_AI_CONFIG_EPOCH (any mode)
 * records nothing (R7) but still withdraws consent durably (PR #332 review,
 * F2): one transaction deletes the ack and, only if it deleted one and the
 * stored epoch row is valid, re-tokens that stored configuration (R2); a
 * deletion is audited with reason
 * `config-invalid`, and the result carries `invalidConfiguration` and a null
 * epoch. That committed transaction is a successful observation.
 */
export async function observeByoConfig(): Promise<ByoConfigObservation> {
  let current: ByoConfig;
  try {
    current = currentByoConfig();
  } catch (error) {
    if (!(error instanceof AiEngineConfigurationError)) throw error;
    const deletedAckValue = await runByoTransaction(withdrawAckForInvalidConfigInTx);
    if (deletedAckValue !== null) await auditSystemWithdrawal(deletedAckValue, ACK_WITHDRAWN_BY_CONFIG_INVALID, []);
    return { epoch: null, changed: false, deletedAckValue, invalidConfiguration: errorClassName(error) };
  }
  const result = await runByoTransaction((tx) => observeByoConfigInTx(tx, current));
  if (result.deletedAckValue !== null) {
    await auditSystemWithdrawal(
      result.deletedAckValue,
      byoAckWithdrawalReason(result.deletedAckValue, current.providers),
      current.providers,
    );
  }
  return result;
}

/** Logs and audits (best effort) one committed system withdrawal. */
async function auditSystemWithdrawal(
  deletedAckValue: string,
  reason: string,
  currentProviders: readonly string[],
): Promise<void> {
  console.warn(`[byo-ack] data-egress acknowledgement withdrawn (${reason})`);
  // Same audit action as an admin clear or a key change (R-2), with a system
  // actor. Provider ids are not secret. recordAuditEvent never throws.
  await recordAuditEvent({
    action: "ai.byo-egress-ack.clear",
    actorId: null,
    actorEmail: null,
    actorRole: SYSTEM_AUDIT_ROLE,
    targetType: "AppSetting",
    targetId: BYO_DATA_EGRESS_ACK_KEY,
    metadata: {
      reason,
      previousProviders: (ackedProviderList(deletedAckValue) ?? []).join(","),
      currentProviders: currentProviders.join(","),
    },
  });
}

function errorClassName(error: unknown): string {
  return (error as Error)?.constructor?.name ?? "Error";
}

export type ByoConfigObserver = {
  /**
   * Runs (or joins) the observation, bounded by `timeoutMs`; never throws. A
   * timeout abandons the wait, not the attempt, and never starts a second one.
   * Returns true at once after the first committed observation.
   */
  start(timeoutMs?: number): Promise<boolean>;
  /**
   * Cancels any pending attempt timer. Used by tests: in a process the timers
   * are unref'd and never hold it open, so the loop simply ends with the
   * process and no shutdown hook calls this.
   */
  stop(): void;
  /** At least one observation has committed in this process. */
  readonly observed: boolean;
};

function invalidConfigurationOf(result: unknown): string | null {
  if (typeof result !== "object" || result === null) return null;
  const value = (result as { invalidConfiguration?: unknown }).invalidConfiguration;
  return typeof value === "string" ? value : null;
}

/**
 * Per-process observation loop (CORE #318, R6; PR #332 review, F3), in every
 * mode and for the life of the process: at most one attempt in flight, each
 * awaited to completion (the transaction timeouts bound it). After a committed
 * observation the next runs BYO_OBSERVE_REOBSERVE_INTERVAL_MS (60 s) later, so
 * this replica re-fences an ack another replica recorded under a different
 * configuration (for example a saas replica after an overlapping byo-api one).
 * After a failure the next runs after a backoff of 5 s doubling to 300 s; the
 * next success returns to the 60 s interval. An invalid configuration runs
 * the withdraw-only observation (F2) on the same schedule and is logged once
 * per observer (the process has one). An unchanged configuration logs
 * nothing. The timers are unref'd and never keep the process alive, so the
 * loop ends with the process; no SIGTERM/SIGINT listener is installed,
 * because adding one would suppress Node's default exit on that signal. Logs
 * error class names only.
 */
export function createByoConfigObserver(
  observe: () => Promise<unknown> = observeByoConfig,
): ByoConfigObserver {
  let observed = false;
  let stopped = false;
  let invalidLogged = false;
  let inFlight: Promise<boolean> | null = null;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let nextBackoffMs = BYO_OBSERVE_RETRY_INITIAL_MS;

  /** Replaces any pending timer: the latest outcome decides the next attempt. */
  function scheduleNext(delay: number): void {
    if (stopped) return;
    clearTimeout(timer);
    timer = setTimeout(() => {
      timer = undefined;
      if (!stopped) void attempt();
    }, delay);
    timer.unref?.();
  }

  function attempt(): Promise<boolean> {
    if (inFlight) return inFlight;
    // Create the promise, then publish it; clear it only once it settles and
    // only if it is still the published one. An observe() that throws
    // synchronously therefore cannot leave a settled promise pinned in
    // inFlight (which would block every later attempt).
    const current = (async () => {
      let ok = false;
      try {
        const result = await observe();
        ok = true;
        const invalid = invalidConfigurationOf(result);
        if (invalid !== null && !invalidLogged) {
          invalidLogged = true;
          console.warn("[byo-ack] configuration invalid; acknowledgement withdrawn, nothing recorded:", invalid);
        }
      } catch (error) {
        console.warn("[byo-ack] configuration observation failed, will retry:", errorClassName(error));
      }
      if (ok) {
        observed = true;
        nextBackoffMs = BYO_OBSERVE_RETRY_INITIAL_MS;
        scheduleNext(BYO_OBSERVE_REOBSERVE_INTERVAL_MS);
      } else {
        const delay = nextBackoffMs;
        nextBackoffMs = Math.min(nextBackoffMs * 2, BYO_OBSERVE_RETRY_MAX_MS);
        scheduleNext(delay);
      }
      return ok;
    })();
    inFlight = current;
    void current.finally(() => {
      if (inFlight === current) inFlight = null;
    });
    return current;
  }

  return {
    get observed() {
      return observed;
    },
    async start(timeoutMs: number = BYO_ACK_STARTUP_TIMEOUT_MS): Promise<boolean> {
      if (observed) return true;
      let timeoutTimer: ReturnType<typeof setTimeout> | undefined;
      const timeout = new Promise<"timeout">((resolve) => {
        timeoutTimer = setTimeout(() => resolve("timeout"), timeoutMs);
        timeoutTimer.unref?.();
      });
      try {
        const result = await Promise.race([attempt(), timeout]);
        if (result === "timeout") {
          console.warn(`[byo-ack] startup configuration observation still running after ${timeoutMs} ms`);
          return false;
        }
        return result;
      } finally {
        clearTimeout(timeoutTimer);
      }
    },
    stop(): void {
      stopped = true;
      clearTimeout(timer);
      timer = undefined;
    },
  };
}

const processByoConfigObserver = createByoConfigObserver();

/**
 * The web startup hook (instrumentation.ts), in every mode including saas:
 * observes the configuration, bounded by `timeoutMs` and never throwing, then
 * keeps observing in the background for the life of the process (every 60 s
 * after a commit, backing off after a failure).
 */
export function startByoConfigObservation(timeoutMs: number = BYO_ACK_STARTUP_TIMEOUT_MS): Promise<boolean> {
  return processByoConfigObserver.start(timeoutMs);
}

/**
 * Ack row, epoch row and every allowed key blob in one query, so they agree.
 * When the epoch row does not record the current configuration (or is absent)
 * this read observes it and refuses the ack: a read never validates against
 * an epoch row it did not see equal to the current configuration.
 */
async function readByoEgressSnapshot(extraFields: readonly ByoField[] = []): Promise<ByoEgressSnapshot> {
  const providers = ackProviders(allowedProviders());
  const current = currentByoConfig();
  const fields: ByoField[] = ["apiKey", ...extraFields];
  const rows = await prisma.appSetting.findMany({
    where: {
      key: {
        in: [
          BYO_DATA_EGRESS_ACK_KEY,
          BYO_CONFIG_EPOCH_KEY,
          ...providers.flatMap((provider) => fields.map((field) => byoSettingKey(provider, field))),
        ],
      },
    },
    select: { key: true, value: true },
  });
  const blobs = new Map(rows.map((row) => [row.key, row.value]));
  let ackValue = blobs.get(BYO_DATA_EGRESS_ACK_KEY) ?? null;
  const epochValue = blobs.get(BYO_CONFIG_EPOCH_KEY);
  let storedEpoch: string | null = null;
  let configEpoch = "";
  if (byoConfigMatches(epochValue, current)) {
    storedEpoch = parseStoredByoConfig(epochValue)!.epoch;
    configEpoch = storedEpoch;
  } else {
    // Not observed (or changed): record it durably, and refuse this read.
    ackValue = null;
    try {
      // The committed token for this configuration: a form built on it can
      // be confirmed; the confirm re-checks everything under the lock. The
      // configuration was validated above, so the epoch is never null here.
      configEpoch = (await observeByoConfig()).epoch ?? "";
    } catch (error) {
      // The ack is refused either way; the next read or the retry loop observes.
      console.warn("[byo-ack] configuration observation failed:", errorClassName(error));
    }
  }
  return {
    providers,
    credentialVersion: byoCredentialVersion(providers, blobs),
    configEpoch,
    ackValue,
    storedEpoch,
    blobs,
  };
}

function parseByoDataEgressAck(value: string | null | undefined, snapshot: ByoEgressSnapshot): ByoDataEgressAck | null {
  const raw = clean(value);
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw) as Partial<Record<keyof ByoDataEgressAck, unknown>>;
    if (typeof parsed.actorId !== "string" || !parsed.actorId) return null;
    if (typeof parsed.acknowledgedAt !== "string" || !parsed.acknowledgedAt) return null;
    if (!Array.isArray(parsed.providers) || !parsed.providers.every((p) => typeof p === "string")) {
      return null;
    }
    if (!sameProviders([...(parsed.providers as string[])].sort(), snapshot.providers)) return null;
    if (parsed.credentialVersion !== snapshot.credentialVersion) return null;
    if (!ackBoundToEpoch(parsed.configEpoch, snapshot.storedEpoch)) return null;
    return {
      actorId: parsed.actorId,
      actorEmail: typeof parsed.actorEmail === "string" ? parsed.actorEmail : null,
      acknowledgedAt: parsed.acknowledgedAt,
      providers: snapshot.providers,
      credentialVersion: snapshot.credentialVersion,
      configEpoch: snapshot.storedEpoch as string,
    };
  } catch {
    return null;
  }
}

/**
 * The recorded acknowledgement, or null when none exists or it no longer
 * covers the configured providers, stored keys and configuration epoch.
 * Refuses in saas mode.
 */
export async function getByoDataEgressAck(): Promise<ByoDataEgressAck | null> {
  const snapshot = await readByoEgressSnapshot();
  return parseByoDataEgressAck(snapshot.ackValue, snapshot);
}

export type ByoAdminState = {
  presence: ByoCredentialPresence;
  ack: ByoDataEgressAck | null;
  binding: ByoAckBinding;
};

/**
 * Everything the admin AI Engine page shows about BYO — key presence and
 * hints, the recorded ack, and the binding the ack form submits — from one
 * read, so the hint an admin reviews and the credentialVersion and
 * configEpoch they acknowledge describe the same stored state (CORE #179).
 */
export async function getByoAdminState(): Promise<ByoAdminState> {
  const snapshot = await readByoEgressSnapshot(["keyHint", "model"]);
  const presence = emptyByoPresence();
  for (const provider of snapshot.providers) {
    presence[provider] = {
      configured: Boolean(clean(snapshot.blobs.get(byoSettingKey(provider, "apiKey")))),
      hint: clean(snapshot.blobs.get(byoSettingKey(provider, "keyHint"))) || null,
      model: clean(snapshot.blobs.get(byoSettingKey(provider, "model"))) || null,
    };
  }
  return {
    presence,
    ack: parseByoDataEgressAck(snapshot.ackValue, snapshot),
    binding: {
      providers: snapshot.providers,
      credentialVersion: snapshot.credentialVersion,
      configEpoch: snapshot.configEpoch,
    },
  };
}

/**
 * Ack and encrypted key for one provider from the same read (CORE #179): the
 * key is only returned when the ack covers exactly that blob. Decrypt with
 * decryptByoApiKey() at the transport call.
 */
export async function getAcknowledgedByoKeyBlob(
  provider: ByoProvider,
): Promise<{ ack: ByoDataEgressAck | null; encryptedKey: string | null }> {
  assertProviderAllowed(provider);
  const snapshot = await readByoEgressSnapshot();
  const ack = parseByoDataEgressAck(snapshot.ackValue, snapshot);
  if (!ack) return { ack: null, encryptedKey: null };
  return { ack, encryptedKey: clean(snapshot.blobs.get(byoSettingKey(provider, "apiKey"))) || null };
}

/** Server-only: plaintext of a blob read by getAcknowledgedByoKeyBlob(). */
export function decryptByoApiKey(encryptedKey: string): string {
  return decrypt(encryptedKey);
}

const STALE = Symbol("stale");

/**
 * Records the ack for the configuration the admin reviewed (CORE #318, R1).
 * `expected` is what the page displayed. First the current configuration is
 * observed in its own committed transaction (it may mint a new epoch and
 * withdraw an ack; that stands even if this confirmation is refused). Then, in
 * one transaction, with the epoch row locked FOR UPDATE and the key rows FOR
 * SHARE (lock order epoch -> keys -> ack): the stored configuration must be
 * the current one, its epoch the one displayed, the providers and the
 * recomputed credential version those displayed; only then is the ack created
 * (when absent) or replaced (guarded by the value locked), bound to that
 * epoch. Anything else writes nothing in that transaction and throws
 * ByoAckStaleError after it.
 */
export async function setByoDataEgressAck(
  actorId: string,
  actorEmail: string | null,
  expected: ByoAckBinding,
  now: Date = new Date(),
): Promise<ByoDataEgressAck> {
  const providers = ackProviders(allowedProviders());
  const current = currentByoConfig();
  if (providers.length === 0) {
    throw new AiEngineConfigurationError("No BYO AI providers are configured to acknowledge.");
  }
  if (!clean(actorId)) throw new Error("An acknowledging admin is required.");

  await observeByoConfig();

  const ack: ByoDataEgressAck = {
    actorId,
    actorEmail,
    acknowledgedAt: now.toISOString(),
    providers,
    credentialVersion: expected.credentialVersion,
    configEpoch: expected.configEpoch,
  };
  const value = JSON.stringify(ack);
  const outcome = await runByoTransaction(async (tx) => {
    const epochRow = await lockConfigEpochRow(tx);
    if (!epochRow || !byoConfigMatches(epochRow.value, current)) return STALE;
    if (!ackBoundToEpoch(expected.configEpoch, parseStoredByoConfig(epochRow.value)?.epoch)) return STALE;
    if (!sameProviders(ackProviders(expected.providers), providers)) return STALE;
    const keyNames = providers.map((provider) => byoSettingKey(provider, "apiKey"));
    const keyRows = await tx.$queryRaw<Array<{ key: string; value: string }>>`SELECT key, value FROM "AppSetting" WHERE key = ANY(${keyNames}) ORDER BY key FOR SHARE`;
    const version = byoCredentialVersion(providers, new Map(keyRows.map((row) => [row.key, row.value])));
    if (!expected.credentialVersion || version !== expected.credentialVersion) return STALE;
    const seen = await lockAckRow(tx);
    const written = seen
      ? await tx.$executeRaw`UPDATE "AppSetting" SET value = ${value}, "updatedBy" = ${actorId}, "updatedAt" = NOW() WHERE key = ${BYO_DATA_EGRESS_ACK_KEY} AND value = ${seen.value}`
      : await tx.$executeRaw`INSERT INTO "AppSetting" (key, value, "updatedBy", "updatedAt") VALUES (${BYO_DATA_EGRESS_ACK_KEY}, ${value}, ${actorId}, NOW()) ON CONFLICT (key) DO NOTHING`;
    return written > 0 ? "recorded" : STALE;
  });
  if (outcome === STALE) throw new ByoAckStaleError();
  return ack;
}

/**
 * Withdraws the acknowledgement and mints a new configuration epoch in the
 * same transaction (CORE #318, R2), even when no ack was recorded, so any ack
 * form loaded before this call is stale.
 */
export async function clearByoDataEgressAck(): Promise<void> {
  allowedProviders();
  const current = currentByoConfig();
  await runByoTransaction(async (tx) => {
    await mintConfigEpochInTx(tx, current);
    await tx.appSetting.deleteMany({ where: { key: BYO_DATA_EGRESS_ACK_KEY } });
  });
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
