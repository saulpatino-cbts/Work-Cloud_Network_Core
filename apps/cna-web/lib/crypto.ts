import { createCipheriv, createDecipheriv, hkdfSync, randomBytes } from "crypto";

/**
 * AES-256-GCM encryption for the secrets the web tier stores in Postgres
 * (cloud-credential secrets and BYO AI provider keys). Python twin:
 * cna/core/credential_crypto.py — change both files and both tests together.
 *
 * KEYRING (CORE #165, DATA-006)
 * -----------------------------
 * Cloud credentials use `CREDENTIAL_ENCRYPTION_KEY` and
 * `CREDENTIAL_ENCRYPTION_KEYS_PREVIOUS`. AI provider credentials use only
 * `CNA_BYO_KEY_ENCRYPTION_KEY` and `CNA_BYO_KEY_ENCRYPTION_KEYS_PREVIOUS`.
 * Each current key encrypts new values in its domain. Previous keys (optional,
 * comma-separated; empty or unset = none) only decrypt. Every key is base64
 * decoding to exactly 32 bytes; a malformed,
 * empty or duplicate entry fails closed. Error messages name the variable and
 * the entry position, never a key.
 *
 * WIRE FORMATS
 * ------------
 *   <ivB64>:<tagB64>:<ciphertextB64>            "legacy" — no key id, no AAD
 *   v2:<kid>:<ivB64>:<tagB64>:<ciphertextB64>   "v2"
 *
 * Both are always READ. `<kid>` is a non-secret fingerprint of the key: the
 * first 16 hex characters of HKDF-SHA256(key, salt = empty, info =
 * KEY_ID_LABEL) — the same construction lib/portal-token.ts uses, with its own
 * label, so the id is independent of every other key derived from this one and
 * reveals nothing usable about it. The header `v2:<kid>` is bound as GCM
 * additional authenticated data, so swapping the kid, changing the version or
 * stripping the header back to the legacy form fails authentication. Legacy
 * values carry no id and are tried against the current key, then each
 * previous key in order.
 *
 * TWO-PHASE ROLLOUT — WHICH FORMAT IS WRITTEN
 * -------------------------------------------
 * A pre-keyring image reads only the legacy form. If this release wrote v2, an
 * incident rollback to an older digest could not read any credential saved
 * since the upgrade, turning the rollback into an outage. So:
 *
 *   Phase 1 (#306): CIPHERTEXT_WRITE_FORMAT = "legacy". encrypt()
 *     writes `iv:tag:ct` under the current key. This preserves cloud format
 *     compatibility; pre-#346 readers still cannot read BYO-key ciphertext.
 *     The re-encrypt job moves values from a previous key to the current key
 *     and leaves values the current key already opens untouched.
 *   Phase 2 (this release, core issue #304): CIPHERTEXT_WRITE_FORMAT = "v2".
 *     Both appliances' 210/220 rollback floor refuses any digest older than
 *     the #306 reader (9aab3d5), so every rollback target reads v2. encrypt()
 *     writes v2, and the job also converts current-key legacy values.
 *
 * The constant is code, not configuration, on purpose: which format is safe to
 * write depends on which images can be rolled back to, which is a release
 * decision, not a per-appliance one. The v2 writer stays implemented and
 * tested (encryptAs, needsReencryptionFor) so Phase 2 is a one-line change.
 *
 * This file is also executed directly by Node's type stripping (the
 * re-encrypt job in the web image), so it must use only erasable TypeScript
 * syntax (no enums, namespaces or parameter properties) and no `@/` imports.
 */

const ALGO = "aes-256-gcm" as const;
const BASE64_PATTERN =
  /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/;

export type CiphertextWriteFormat = "legacy" | "v2";
/**
 * Format encrypt() writes. See TWO-PHASE ROLLOUT above before changing it.
 * Phase 2 (core issue #304): v2.
 */
export const CIPHERTEXT_WRITE_FORMAT: CiphertextWriteFormat = "v2";

export const CIPHERTEXT_VERSION = "v2";
/** HKDF `info` label for the key id; changing it orphans every v2 value. */
export const KEY_ID_LABEL = "cna:credential-encryption-key-id:v1";
const KEY_ID_BYTES = 8; // rendered as 16 hex characters
const KEY_ID_PATTERN = /^[0-9a-f]{16}$/;
const KEY_BYTES = 32;
const IV_BYTES = 12; // 96-bit IV — GCM standard
const TAG_BYTES = 16;
const PREVIOUS_KEYS_SEPARATOR = ",";
const TAMPERED = "Ciphertext is tampered or the key is wrong";

type KeyEntry = { id: string; key: Buffer };
type Keyring = { current: KeyEntry; previous: KeyEntry[] };

function decodeBase64(value: string, errorMessage: string): Buffer {
  if (!BASE64_PATTERN.test(value)) throw new Error(errorMessage);
  const decoded = Buffer.from(value, "base64");
  if (decoded.toString("base64") !== value) throw new Error(errorMessage);
  return decoded;
}

/** The non-secret key id stored in every v2 ciphertext header. */
export function keyId(key: Buffer): string {
  // Empty salt: the key is already a full-entropy 32-byte secret, so HKDF is
  // here for domain separation via `info` (as in lib/portal-token.ts).
  return Buffer.from(hkdfSync("sha256", key, Buffer.alloc(0), KEY_ID_LABEL, KEY_ID_BYTES)).toString(
    "hex",
  );
}

function parseKey(b64: string, name: string): Buffer {
  const key = decodeBase64(b64, `${name} must be valid base64`);
  if (key.length !== KEY_BYTES)
    throw new Error(`${name} must decode to exactly ${KEY_BYTES} bytes`);
  return key;
}

function parseKeyring(
  currentRaw: string | undefined,
  previousRaw: string | undefined,
  currentName: string,
  previousName: string,
): Keyring {
  const currentB64 = currentRaw?.trim();
  if (!currentB64) throw new Error(`${currentName} is not set`);
  const currentKey = parseKey(currentB64, currentName);
  const current = { id: keyId(currentKey), key: currentKey };

  const retired = previousRaw?.trim();
  const seen = new Set<string>([current.id]);
  const previous: KeyEntry[] = [];
  if (retired) {
    retired.split(PREVIOUS_KEYS_SEPARATOR).forEach((entry, index) => {
      const name = `${previousName} entry ${index + 1}`;
      const trimmed = entry.trim();
      if (!trimmed) throw new Error(`${name} is empty`);
      const key = parseKey(trimmed, name);
      const id = keyId(key);
      // Equal ids mean equal keys (or a 64-bit collision): either way a kid
      // lookup would be ambiguous, so refuse rather than guess.
      if (seen.has(id)) throw new Error(`${name} duplicates another key in the keyring`);
      seen.add(id);
      previous.push({ id, key });
    });
  }
  return { current, previous };
}

function loadKeyring(): Keyring {
  return parseKeyring(
    process.env.CREDENTIAL_ENCRYPTION_KEY,
    process.env.CREDENTIAL_ENCRYPTION_KEYS_PREVIOUS,
    "CREDENTIAL_ENCRYPTION_KEY",
    "CREDENTIAL_ENCRYPTION_KEYS_PREVIOUS",
  );
}

function loadByoKeyring(): Keyring {
  return parseKeyring(
    process.env.CNA_BYO_KEY_ENCRYPTION_KEY,
    process.env.CNA_BYO_KEY_ENCRYPTION_KEYS_PREVIOUS,
    "CNA_BYO_KEY_ENCRYPTION_KEY",
    "CNA_BYO_KEY_ENCRYPTION_KEYS_PREVIOUS",
  );
}

/**
 * The key id of CREDENTIAL_ENCRYPTION_KEY. Validates the whole keyring, so it
 * doubles as a fail-closed configuration check.
 */
export function currentKeyId(): string {
  return loadKeyring().current.id;
}

type ParsedCiphertext = {
  kid: string | null; // null = legacy (no header)
  iv: Buffer;
  tag: Buffer;
  data: Buffer;
};

function parseCiphertext(ciphertext: string): ParsedCiphertext {
  const parts = ciphertext.split(":");
  let kid: string | null = null;
  let segments: string[];
  if (parts.length === 5 && parts[0] === CIPHERTEXT_VERSION) {
    kid = parts[1];
    if (!KEY_ID_PATTERN.test(kid)) throw new Error("Invalid ciphertext format");
    segments = parts.slice(2);
  } else if (parts.length === 3) {
    segments = parts;
  } else {
    throw new Error("Invalid ciphertext format");
  }
  const [ivB64, tagB64, dataB64] = segments;
  const iv = decodeBase64(ivB64, "Invalid ciphertext encoding");
  const tag = decodeBase64(tagB64, "Invalid ciphertext encoding");
  const data = decodeBase64(dataB64, "Invalid ciphertext encoding");
  if (iv.length !== IV_BYTES || tag.length !== TAG_BYTES)
    throw new Error("Invalid ciphertext format");
  return { kid, iv, tag, data };
}

function headerFor(kid: string): Buffer {
  return Buffer.from(`${CIPHERTEXT_VERSION}:${kid}`, "utf8");
}

function open(key: Buffer, parsed: ParsedCiphertext, aad: Buffer | null): string | null {
  try {
    const decipher = createDecipheriv(ALGO, key, parsed.iv);
    if (aad) decipher.setAAD(aad);
    decipher.setAuthTag(parsed.tag);
    return Buffer.concat([decipher.update(parsed.data), decipher.final()]).toString("utf8");
  } catch {
    return null;
  }
}

/**
 * Encrypt under the current key in an explicit format. Production code calls
 * encrypt(); this exists so the Phase 2 (v2) writer stays exercised by tests.
 */
export function encryptAs(format: CiphertextWriteFormat, plaintext: string): string {
  return seal(format, plaintext, loadKeyring().current);
}

function seal(format: CiphertextWriteFormat, plaintext: string, current: KeyEntry): string {
  const iv = randomBytes(IV_BYTES);
  const cipher = createCipheriv(ALGO, current.key, iv);
  if (format === "v2") cipher.setAAD(headerFor(current.id));
  const encrypted = Buffer.concat([cipher.update(plaintext, "utf8"), cipher.final()]);
  const body = [iv, cipher.getAuthTag(), encrypted].map((part) => part.toString("base64"));
  return (format === "v2" ? [CIPHERTEXT_VERSION, current.id, ...body] : body).join(":");
}

/**
 * Encrypt a plaintext string with AES-256-GCM under the current key, in
 * CIPHERTEXT_WRITE_FORMAT (Phase 2: "v2:<kid>:ivB64:tagB64:ciphertextB64").
 */
export function encrypt(plaintext: string): string {
  return encryptAs(CIPHERTEXT_WRITE_FORMAT, plaintext);
}

/**
 * Decrypt a v2 or legacy value. Throws if no key in the keyring
 * authenticates it.
 */
export function decrypt(ciphertext: string): string {
  return decryptWith(parseCiphertext(ciphertext), loadKeyring());
}

function decryptWith(parsed: ParsedCiphertext, keyring: Keyring): string {
  const all = [keyring.current, ...keyring.previous];
  if (parsed.kid !== null) {
    const entry = all.find((candidate) => candidate.id === parsed.kid);
    // The kid is validated hex and non-secret; the keyring's ids are not listed.
    if (!entry) throw new Error(`Ciphertext key id ${parsed.kid} is not in the keyring`);
    const plaintext = open(entry.key, parsed, headerFor(parsed.kid));
    if (plaintext === null) throw new Error(TAMPERED);
    return plaintext;
  }
  for (const entry of all) {
    const plaintext = open(entry.key, parsed, null);
    if (plaintext !== null) return plaintext;
  }
  throw new Error(TAMPERED);
}

/**
 * True when the re-encrypt job should rewrite a stored value for a given
 * write format:
 *   - v2 under a kid other than the current key's            → true
 *   - legacy that the current key does not open              → true
 *   - legacy that the current key opens                      → only when
 *     writing v2 (Phase 2); in Phase 1 it is left untouched
 * Throws on a malformed value or keyring.
 */
export function needsReencryptionFor(format: CiphertextWriteFormat, ciphertext: string): boolean {
  return needsReencryptionWith(format, parseCiphertext(ciphertext), loadKeyring().current);
}

function needsReencryptionWith(
  format: CiphertextWriteFormat,
  parsed: ParsedCiphertext,
  current: KeyEntry,
): boolean {
  if (parsed.kid !== null) return parsed.kid !== current.id;
  if (open(current.key, parsed, null) === null) return true;
  return format === "v2";
}

/** needsReencryptionFor() for the format this release writes. */
export function needsReencryption(ciphertext: string): boolean {
  return needsReencryptionFor(CIPHERTEXT_WRITE_FORMAT, ciphertext);
}

/** BYO runtime and normal rotation never consult the cloud keyring. */
export const byoCipher = {
  currentKeyId: () => loadByoKeyring().current.id,
  decrypt: (ciphertext: string) => decryptWith(parseCiphertext(ciphertext), loadByoKeyring()),
  encrypt: (plaintext: string) => seal(CIPHERTEXT_WRITE_FORMAT, plaintext, loadByoKeyring().current),
  needsReencryption: (ciphertext: string) =>
    needsReencryptionWith(CIPHERTEXT_WRITE_FORMAT, parseCiphertext(ciphertext), loadByoKeyring().current),
};

function loadDisjointKeyrings() {
  const destination = loadByoKeyring();
  const source = loadKeyring();
  const sourceIds = new Set([source.current, ...source.previous].map((entry) => entry.id));
  if ([destination.current, ...destination.previous].some((entry) => sourceIds.has(entry.id))) {
    throw new Error("Cloud and BYO keyrings must not overlap");
  }
  return { destination, source };
}

/** Trusted web-side preflight: validate both rings without encrypting or opening anything. */
export function validateSeparateKeyrings(): void {
  loadDisjointKeyrings();
}

/** Only the explicitly selected BYO cutover command calls this. */
export function createByoMigrationCipher() {
  const { destination, source } = loadDisjointKeyrings();
  return {
    currentKeyId: () => destination.current.id,
    decrypt(ciphertext: string) {
      const parsed = parseCiphertext(ciphertext);
      try {
        return decryptWith(parsed, destination);
      } catch {
        return decryptWith(parsed, source);
      }
    },
    encrypt: (plaintext: string) => seal(CIPHERTEXT_WRITE_FORMAT, plaintext, destination.current),
    needsReencryption: (ciphertext: string) =>
      needsReencryptionWith(CIPHERTEXT_WRITE_FORMAT, parseCiphertext(ciphertext), destination.current),
  };
}
