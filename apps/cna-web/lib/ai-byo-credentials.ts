import { createHash } from "node:crypto";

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
 * the sorted provider list it covers, and the credential version it saw);
 * cna-api reads the same key — keep it in sync with
 * apps/cna-api/routers/chat.py BYO_DATA_EGRESS_ACK_KEY.
 *
 * The ack is bound to what it approved: it is void when CNA_BYO_AI_PROVIDERS
 * no longer matches its provider list or when any stored key blob no longer
 * matches its credentialVersion, and it is deleted whenever a BYO key is saved
 * or cleared, so a new provider or a new key needs a fresh decision. The
 * version check makes the binding hold even when a key change races the ack
 * write: an ack written against the old blobs never validates against the new.
 *
 * A provider-set change is a withdrawal, not a suspension (PR #305 review):
 * whichever tier first observes an ack whose provider list differs from the
 * current set (on any read, and at web and api startup) deletes it with a
 * write guarded by its value and updatedAt. So A -> A+B -> A does not bring
 * the A ack back. Keep withdrawByoAckForChangedProviders() in sync with
 * apps/cna-api/routers/chat.py withdraw_byo_ack_for_changed_providers().
 */
export const BYO_DATA_EGRESS_ACK_KEY = "ai.byo.dataEgressAck";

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
};

/** What the admin page displays and the ack form submits back. */
export type ByoAckBinding = { providers: ByoProvider[]; credentialVersion: string };

/** Canonical provider list for the ack: unique and sorted. */
function ackProviders(providers: readonly string[]): ByoProvider[] {
  return [...new Set(providers)].sort() as ByoProvider[];
}

function sameProviders(a: readonly string[], b: readonly string[]): boolean {
  return a.length === b.length && a.every((value, index) => value === b[index]);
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
  ackValue: string | null;
  /**
   * The ack row exactly as this read saw it (null when absent or withdrawn by
   * this read): the compare-and-set guard for recording consent.
   */
  ackRow: { value: string; updatedAt: Date } | null;
  blobs: ReadonlyMap<string, string>;
};

/**
 * True when `ackValue` is an ack with a well-formed provider list that is not
 * the `current` set (compared as parseByoDataEgressAck does: the ack's list
 * sorted, against the unique sorted current set). An unparsable ack is not
 * "changed": it never validates, and only a provider change is withdrawn here.
 * Must agree with apps/cna-api/routers/chat.py _byo_ack_provider_set_changed();
 * both test suites pin the same vectors.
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
/** Actor role recorded when the system, not an admin, withdrew the ack. */
export const SYSTEM_AUDIT_ROLE = "system";
/** Upper bound on the startup withdrawal, so an unreachable database cannot delay boot. */
export const BYO_ACK_STARTUP_TIMEOUT_MS = 5_000;
/**
 * Local lock and statement timeouts on the guarded delete (PR #305 review), so
 * a held row lock fails the withdrawal instead of hanging a request. Same values
 * as BYO_ACK_LOCK_TIMEOUT_MS / BYO_ACK_STATEMENT_TIMEOUT_MS in
 * apps/cna-api/routers/chat.py.
 */
export const BYO_ACK_LOCK_TIMEOUT_MS = 5_000;
export const BYO_ACK_STATEMENT_TIMEOUT_MS = 5_000;
/** Prisma's own bound on the delete transaction; above the statement timeout. */
export const BYO_ACK_DELETE_TRANSACTION_TIMEOUT_MS = 10_000;
/**
 * Guarded-delete attempts while the ack keeps changing under the withdrawal
 * (for example a re-encrypt rebind) but still names another provider set.
 * Same as BYO_ACK_WITHDRAW_ATTEMPTS in apps/cna-api/routers/chat.py.
 */
export const BYO_ACK_WITHDRAW_ATTEMPTS = 3;

type AckRow = { value: string | null; updatedAt?: Date | null } | null | undefined;

/** The guarded delete, under SET LOCAL lock and statement timeouts. */
async function deleteAckRowIfUnchanged(row: { value: string; updatedAt: Date }): Promise<number> {
  return prisma.$transaction(
    async (tx) => {
      // set_config(..., true) is SET LOCAL: it ends with this transaction.
      await tx.$queryRaw`SELECT set_config('lock_timeout', ${`${BYO_ACK_LOCK_TIMEOUT_MS}ms`}, true), set_config('statement_timeout', ${`${BYO_ACK_STATEMENT_TIMEOUT_MS}ms`}, true)`;
      const { count } = await tx.appSetting.deleteMany({
        where: { key: BYO_DATA_EGRESS_ACK_KEY, value: row.value, updatedAt: row.updatedAt },
      });
      return count;
    },
    { timeout: BYO_ACK_DELETE_TRANSACTION_TIMEOUT_MS },
  );
}

function readAckRow(): Promise<AckRow> {
  return prisma.appSetting.findUnique({
    where: { key: BYO_DATA_EGRESS_ACK_KEY },
    select: { value: true, updatedAt: true },
  });
}

/**
 * Deletes the ack row when its provider list is not the current set, guarded
 * by the value and updatedAt that were read, so an ack recorded or rebound in
 * between is never deleted blindly. A guarded delete that matched nothing
 * re-reads the ack and retries, up to BYO_ACK_WITHDRAW_ATTEMPTS, while it still
 * names another provider set: a re-encrypt rebind changes the value but not the
 * providers (PR #305 review). Returns whether a row was deleted.
 */
async function withdrawAckRowIfProvidersChanged(firstRow: AckRow, current: readonly string[]): Promise<boolean> {
  let row = firstRow;
  for (let attempt = 1; ; attempt++) {
    if (!row?.value || !(row.updatedAt instanceof Date)) return false;
    if (!byoAckProviderSetChanged(row.value, current)) return false;
    const count = await deleteAckRowIfUnchanged({ value: row.value, updatedAt: row.updatedAt });
    if (count > 0) break;
    if (attempt >= BYO_ACK_WITHDRAW_ATTEMPTS) {
      console.warn(`[byo-ack] withdrawal gave up after ${attempt} attempts: the ack kept changing`);
      return false;
    }
    row = await readAckRow();
  }
  const reason = current.length === 0 ? ACK_WITHDRAWN_BY_BYO_DISABLED : ACK_WITHDRAWN_BY_PROVIDER_CHANGE;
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
      previousProviders: (ackedProviderList(row.value) ?? []).join(","),
      currentProviders: ackProviders(current).join(","),
    },
  });
  return true;
}

/**
 * Startup check (instrumentation.ts): withdraws an ack recorded for a provider
 * set other than the configured one, so a provider change withdraws the ack
 * even if nothing reads it before the change is reverted. In saas mode the BYO
 * provider set is empty. An invalid CNA_BYO_AI_PROVIDERS throws (the caller
 * logs it) and withdraws nothing: BYO is blocked by that error anyway.
 */
export async function withdrawByoAckForChangedProviders(): Promise<boolean> {
  const current = normalizeAiMode(process.env.CNA_AI_MODE) === "byo-api" ? configuredByoAiProviders() : [];
  return withdrawAckRowIfProvidersChanged(await readAckRow(), current);
}

/**
 * The web startup hook: withdrawByoAckForChangedProviders(), bounded by
 * `timeoutMs` and never throwing, so neither an unreachable database nor an
 * invalid provider configuration can delay or fail boot. A timed-out call is
 * abandoned, not cancelled; the next ack read withdraws a stale ack anyway.
 */
export async function withdrawByoAckOnStartup(timeoutMs: number = BYO_ACK_STARTUP_TIMEOUT_MS): Promise<boolean> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<"timeout">((resolve) => {
    timer = setTimeout(() => resolve("timeout"), timeoutMs);
    timer.unref?.();
  });
  try {
    const result = await Promise.race([withdrawByoAckForChangedProviders(), timeout]);
    if (result === "timeout") {
      console.warn(`[byo-ack] startup provider check timed out after ${timeoutMs} ms`);
      return false;
    }
    return result;
  } catch (error) {
    console.warn("[byo-ack] startup provider check skipped:", (error as Error)?.constructor?.name ?? "Error");
    return false;
  } finally {
    clearTimeout(timer);
  }
}

/** Ack row and every allowed key blob in one query, so they agree. */
async function readByoEgressSnapshot(extraFields: readonly ByoField[] = []): Promise<ByoEgressSnapshot> {
  const providers = ackProviders(allowedProviders());
  const fields: ByoField[] = ["apiKey", ...extraFields];
  const rows = await prisma.appSetting.findMany({
    where: {
      key: {
        in: [
          BYO_DATA_EGRESS_ACK_KEY,
          ...providers.flatMap((provider) => fields.map((field) => byoSettingKey(provider, field))),
        ],
      },
    },
    select: { key: true, value: true, updatedAt: true },
  });
  const blobs = new Map(rows.map((row) => [row.key, row.value]));
  let ackValue = blobs.get(BYO_DATA_EGRESS_ACK_KEY) ?? null;
  const readAck = rows.find((row) => row.key === BYO_DATA_EGRESS_ACK_KEY);
  let ackRow = readAck ? { value: readAck.value, updatedAt: readAck.updatedAt } : null;
  // Observed a provider change: withdraw durably, not just for this read.
  if (byoAckProviderSetChanged(ackValue, providers)) {
    try {
      if (await withdrawAckRowIfProvidersChanged(readAck, providers)) ackRow = null;
    } catch (error) {
      // The ack is refused below either way; the next read or startup retries.
      console.warn("[byo-ack] withdrawal failed:", (error as Error)?.constructor?.name ?? "Error");
    }
    ackValue = null;
  }
  return {
    providers,
    credentialVersion: byoCredentialVersion(providers, blobs),
    ackValue,
    ackRow,
    blobs,
  };
}

function parseByoDataEgressAck(value: string | null | undefined, binding: ByoAckBinding): ByoDataEgressAck | null {
  const raw = clean(value);
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw) as Partial<Record<keyof ByoDataEgressAck, unknown>>;
    if (typeof parsed.actorId !== "string" || !parsed.actorId) return null;
    if (typeof parsed.acknowledgedAt !== "string" || !parsed.acknowledgedAt) return null;
    if (!Array.isArray(parsed.providers) || !parsed.providers.every((p) => typeof p === "string")) {
      return null;
    }
    if (!sameProviders([...(parsed.providers as string[])].sort(), binding.providers)) return null;
    if (parsed.credentialVersion !== binding.credentialVersion) return null;
    return {
      actorId: parsed.actorId,
      actorEmail: typeof parsed.actorEmail === "string" ? parsed.actorEmail : null,
      acknowledgedAt: parsed.acknowledgedAt,
      providers: binding.providers,
      credentialVersion: binding.credentialVersion,
    };
  } catch {
    return null;
  }
}

/**
 * The recorded acknowledgement, or null when none exists or it no longer
 * covers the configured providers and stored keys. Refuses in saas mode.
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
 * read, so the hint an admin reviews and the credentialVersion they
 * acknowledge describe the same stored keys (CORE #179).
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
    binding: { providers: snapshot.providers, credentialVersion: snapshot.credentialVersion },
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

/** Prisma's unique-constraint violation, matched by code. */
function isUniqueViolation(error: unknown): boolean {
  return typeof error === "object" && error !== null && (error as { code?: unknown }).code === "P2002";
}

/**
 * Records the ack for the configuration the admin reviewed. `expected` is what
 * the page displayed; if the providers or keys changed since, this throws
 * ByoAckStaleError instead of approving a configuration nobody saw.
 *
 * The write is a compare-and-set against the ack row this call's snapshot read
 * (PR #305 review): with no row it only creates (a concurrent insert is a
 * unique violation), and with a row it only updates that exact value and
 * updatedAt. So a clear, another ack, a key-change withdrawal or a re-encrypt
 * rebind landing after the snapshot makes this throw ByoAckStaleError instead
 * of recreating or overwriting consent.
 */
export async function setByoDataEgressAck(
  actorId: string,
  actorEmail: string | null,
  expected: ByoAckBinding,
  now: Date = new Date(),
): Promise<ByoDataEgressAck> {
  const snapshot = await readByoEgressSnapshot();
  if (snapshot.providers.length === 0) {
    throw new AiEngineConfigurationError("No BYO AI providers are configured to acknowledge.");
  }
  if (!clean(actorId)) throw new Error("An acknowledging admin is required.");
  if (
    !sameProviders(ackProviders(expected.providers), snapshot.providers) ||
    expected.credentialVersion !== snapshot.credentialVersion
  ) {
    throw new ByoAckStaleError();
  }
  const ack: ByoDataEgressAck = {
    actorId,
    actorEmail,
    acknowledgedAt: now.toISOString(),
    providers: snapshot.providers,
    credentialVersion: snapshot.credentialVersion,
  };
  const value = JSON.stringify(ack);
  const seen = snapshot.ackRow;
  if (!seen) {
    try {
      await prisma.appSetting.create({ data: { key: BYO_DATA_EGRESS_ACK_KEY, value, updatedBy: actorId } });
    } catch (error) {
      if (isUniqueViolation(error)) throw new ByoAckStaleError();
      throw error;
    }
    return ack;
  }
  if (!(seen.updatedAt instanceof Date)) throw new ByoAckStaleError();
  const { count } = await prisma.appSetting.updateMany({
    where: { key: BYO_DATA_EGRESS_ACK_KEY, value: seen.value, updatedAt: seen.updatedAt },
    data: { value, updatedBy: actorId },
  });
  if (count === 0) throw new ByoAckStaleError();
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
