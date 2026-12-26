/**
 * The portal access token (board CORE #260).
 *
 * WHY THIS EXISTS
 * ---------------
 * A deployed appliance may need its delivery portal reachable for up to 30
 * days. Neither cloud can serve a 30-day object URL: an Azure user delegation
 * SAS cannot outlive its delegation key, which Azure caps at 7 days, and an S3
 * pre-signed URL stops working when the credentials that signed it expire —
 * ~6 hours for the appliance's ECS task role, 7 days as the SigV4 maximum even
 * for a long-term key. CloudFront signed URLs would solve it on AWS and have
 * no counterpart on Azure Front Door, so they would have split the platform in
 * two.
 *
 * So the link does not point at storage. It points at the appliance, which is
 * already internet-reachable through its CDN, and carries a token this module
 * signs. The appliance validates the token and only then mints a short-lived
 * SAS or pre-signed URL and redirects. **The link lives 30 days; the object
 * credential lives minutes.**
 *
 * WHAT THE TOKEN IS
 * -----------------
 * `v1.<payload>.<signature>`, both parts base64url.
 *
 * The payload is compact JSON: `{"jti":…,"eng":…,"exp":…}` — the
 * `PortalAccessToken.id` it belongs to, the engagement it was issued for, and
 * a Unix-seconds expiry. **It is signed, not encrypted**, so treat every field
 * as readable by whoever holds the link. Nothing secret goes in it: no storage
 * account, no bucket, no object name, no key material. An engagement id and a
 * cuid are already visible to the person the link was given to.
 *
 * The signature is HMAC-SHA256 over the exact string `v1.<payload>` — the
 * version tag is inside the signed material, so a later `v2` with different
 * semantics cannot be produced by relabelling a `v1` token.
 *
 * WHAT SIGNS IT
 * -------------
 * A key derived with HKDF-SHA256 from `CREDENTIAL_ENCRYPTION_KEY`, the 32-byte
 * value the appliance's Terraform already injects into the web container.
 * **No new environment variable**, which matters: a new one would be a change
 * to the runtime environment contract (`CLAUDE.md` item 4) and would have to
 * land in both appliances before this could ship.
 *
 * Derivation rather than direct use is domain separation, and it is not
 * decorative. `lib/crypto.ts` uses the same root key for AES-256-GCM over BYO
 * AI provider keys. Using one key as both an AEAD key and a MAC key is the
 * classic key-reuse mistake; with HKDF and a distinct `info` label, the portal
 * signing key cannot decrypt a stored credential and the credential key cannot
 * forge a portal token, even though one secret backs both.
 *
 * KEY ROTATION (CORE #165). Signing and verification use the CURRENT
 * `CREDENTIAL_ENCRYPTION_KEY` only; `CREDENTIAL_ENCRYPTION_KEYS_PREVIOUS` is
 * deliberately ignored here. A retired key is kept so stored credentials stay
 * readable until re-encrypted, not so that links it signed stay valid: a key
 * that was rotated out (possibly because it leaked) must not keep minting or
 * honouring portal access. Consequence: rotating the key invalidates every
 * outstanding portal link at deploy time — verification fails as
 * `bad-signature` — and an admin must reissue the ones still needed.
 *
 * WHAT A HOLDER OF THE LINK CAN REACH
 * -----------------------------------
 * Exactly the objects under one engagement's `portal-<id>` storage scope, read
 * only, and only while the token is unexpired and unrevoked. The token grants
 * nothing else: it is not a session, it authenticates no user, and no route
 * outside `/api/portal/*` consults it.
 *
 * WHAT STOPS IT
 * -------------
 * Expiry is carried in the signed payload AND recorded on the row, and both
 * are checked. Revocation is the row's `revokedAt`, checked on every exchange —
 * this is the one property no pre-signed URL, SAS or CloudFront signed URL can
 * offer, and it is the main reason this design was chosen.
 *
 * This module is deliberately pure: it signs, parses and verifies, and never
 * touches the database. `lib/portal-access.ts` is where a parsed token meets
 * its row. That split is what lets the signature rules be tested without a
 * database, and it keeps the revocation check somewhere it cannot be forgotten
 * by a caller that only imported the verifier.
 */

import { createHmac, hkdfSync, timingSafeEqual } from "node:crypto";

/** The only token version this build issues or accepts. */
export const PORTAL_TOKEN_VERSION = "v1";

/**
 * HKDF `info` label. Changing it invalidates every outstanding token, so it is
 * versioned alongside the token format rather than edited in place.
 */
export const PORTAL_TOKEN_KEY_INFO = "cna:portal-access-token:v1";

/**
 * Ceiling on a portal link's life. The same 30 days
 * `cna.delivery_portal.access_manager.APPLIANCE_LINK_MAX_TTL_HOURS` enforces
 * on the publishing side; stated in both because each tier refuses
 * independently rather than trusting the other.
 */
export const PORTAL_TOKEN_MAX_TTL_HOURS = 30 * 24;

/** Default when a caller names no lifetime — the historical portal TTL. */
export const PORTAL_TOKEN_DEFAULT_TTL_HOURS = 7 * 24;

/**
 * Longest token string parsed at all. A token is well under 300 characters;
 * the bound stops an unauthenticated caller spending the appliance's CPU on
 * base64 and JSON for a megabyte of path segment.
 */
export const MAX_PORTAL_TOKEN_LENGTH = 1024;

/** Path the appliance serves portal links under. Matches `app/api/portal`. */
export const PORTAL_ROUTE_PREFIX = "/api/portal";

/**
 * Message shown when the appliance cannot say what its own public URL is.
 * Exported so the action and its test name one string.
 */
export const PORTAL_BASE_URL_UNAVAILABLE =
  "This appliance's public URL is not configured, so a client portal link cannot be built.";

/**
 * The link base for `token`: the appliance's public origin plus this token's
 * route.
 *
 * Taken from `NEXTAUTH_URL`, which the appliances' Terraform already sets to
 * the Front Door / CloudFront host — **no new environment variable**, and so
 * no change to the runtime environment contract. Deliberately NOT derived from
 * the request's `Host` header: a portal link is minted once and baked into a
 * document that lives 30 days, and a header an upstream caller influences must
 * not decide where every client is sent back to.
 *
 * HTTPS is required. Over http the token travels in a URL path in clear text,
 * and the token is a bearer credential for the whole publication. Local
 * development therefore cannot publish an appliance-mediated portal, which is
 * correct: portal publishing needs cloud storage it does not have either.
 */
export function portalLinkBase(token: string): string {
  const configured = process.env.NEXTAUTH_URL?.trim();
  if (!configured) throw new Error(PORTAL_BASE_URL_UNAVAILABLE);
  let origin: string;
  try {
    const url = new URL(configured);
    if (url.protocol !== "https:") throw new Error(PORTAL_BASE_URL_UNAVAILABLE);
    origin = url.origin;
  } catch {
    throw new Error(PORTAL_BASE_URL_UNAVAILABLE);
  }
  return `${origin}${PORTAL_ROUTE_PREFIX}/${token}`;
}

/** Why a token was refused. Never surfaced to the caller — see the route. */
export type PortalTokenFailure =
  | "malformed"
  | "bad-signature"
  | "expired";

export interface PortalTokenClaims {
  /** `PortalAccessToken.id`. */
  readonly jti: string;
  /** The engagement the token was issued for. */
  readonly engagementId: string;
  /** Expiry, as a Date. */
  readonly expiresAt: Date;
}

export type PortalTokenParse =
  | { readonly ok: true; readonly claims: PortalTokenClaims }
  | { readonly ok: false; readonly reason: PortalTokenFailure };

interface TokenPayload {
  jti: string;
  eng: string;
  exp: number;
}

const BASE64_URL = /^[A-Za-z0-9_-]+$/;
/** cuid/cuid2-ish ids, bounded. Both `jti` and `eng` are generated ids. */
const TOKEN_ID = /^[A-Za-z0-9_-]{1,64}$/;

function base64UrlEncode(buffer: Buffer): string {
  return buffer.toString("base64url");
}

/**
 * Decodes base64url, rejecting anything that does not round-trip.
 *
 * `Buffer.from(…, "base64url")` is lenient: it ignores characters it does not
 * recognise. Without the round-trip check two different strings would verify
 * against one signature, and a token could be mutated without detection.
 */
function base64UrlDecode(value: string): Buffer | null {
  if (!BASE64_URL.test(value)) return null;
  const decoded = Buffer.from(value, "base64url");
  return base64UrlEncode(decoded) === value ? decoded : null;
}

/**
 * The HMAC key for portal tokens.
 *
 * Throws when `CREDENTIAL_ENCRYPTION_KEY` is absent or malformed, which is the
 * right failure: an appliance that cannot sign must not fall back to an
 * unsigned or weakly keyed link.
 */
export function portalTokenKey(): Buffer {
  const b64 = process.env.CREDENTIAL_ENCRYPTION_KEY?.trim();
  if (!b64) throw new Error("CREDENTIAL_ENCRYPTION_KEY is not set");
  const root = Buffer.from(b64, "base64");
  // Strict, exactly as `lib/crypto.ts` parses the same variable: Node's
  // base64 decoder silently drops characters it does not recognise, so a
  // typo'd key would otherwise decode to *some* bytes and sign tokens with a
  // secret neither the operator nor the sibling module believes is in use.
  // Round-tripping makes the two readers of this variable agree or fail.
  if (root.toString("base64") !== b64) {
    throw new Error("CREDENTIAL_ENCRYPTION_KEY must be valid base64");
  }
  if (root.length !== 32) {
    throw new Error("CREDENTIAL_ENCRYPTION_KEY must decode to exactly 32 bytes");
  }
  // Empty salt: the root key is already a full-entropy 32-byte secret, so HKDF
  // is here for domain separation via `info`, not for entropy extraction.
  return Buffer.from(hkdfSync("sha256", root, Buffer.alloc(0), PORTAL_TOKEN_KEY_INFO, 32));
}

/**
 * HKDF `info` label for the portal signing key's fingerprint. Distinct from
 * every other label derived from the root key, so the id reveals nothing
 * usable about the signing key or the credential key.
 */
export const PORTAL_SIGNING_KEY_ID_INFO = "cna:portal-access-token-key-id:v1";

/**
 * Non-secret fingerprint (16 hex characters) of the key that signs portal
 * tokens now. Stored on each `PortalAccessToken` row so the publish panel can
 * tell when a key switch has invalidated the live link (board CORE #308).
 * Throws exactly when `portalTokenKey()` would.
 */
export function portalSigningKeyId(): string {
  return Buffer.from(
    hkdfSync("sha256", portalTokenKey(), Buffer.alloc(0), PORTAL_SIGNING_KEY_ID_INFO, 8),
  ).toString("hex");
}

/**
 * Whether a live token was signed by a key other than the current one, and so
 * no longer verifies. `null` (issued before the signer was recorded) and an
 * unreadable current key both answer `false`: the panel only claims what it
 * can prove.
 */
export function portalTokenNeedsRepublish(signingKeyId: string | null): boolean {
  if (signingKeyId === null) return false;
  try {
    return signingKeyId !== portalSigningKeyId();
  } catch {
    return false;
  }
}

/** The latest portal publication, as the panel reads it. */
export interface PortalPublicationRow {
  createdAt: Date;
  expiresAt: Date;
}

/** The newest PortalAccessToken row for the engagement, if any. */
export interface PortalTokenRow {
  issuedAt: Date;
  expiresAt: Date;
  revokedAt: Date | null;
  signingKeyId: string | null;
}

/**
 * What the panel shows for the latest publication (CORE #308).
 *
 * A web publish writes its token only after the API has recorded the
 * publication, so the newest token backs that publication's link exactly when
 * it was issued at or after the row. A later direct (storage-signed)
 * publication has no token: an older token must not mark it as needing a
 * republish. When the token backs the link, the link dies at the token's
 * expiry, which is set before the upload and so can precede the publication's.
 */
export function portalLinkStatus(
  publication: PortalPublicationRow | null,
  token: PortalTokenRow | null,
  now: Date,
): { expiresAt: Date | null; republishNeeded: boolean } {
  if (!publication) return { expiresAt: null, republishNeeded: false };
  if (!token || token.issuedAt < publication.createdAt) {
    return { expiresAt: publication.expiresAt, republishNeeded: false };
  }
  const expiresAt = token.expiresAt < publication.expiresAt ? token.expiresAt : publication.expiresAt;
  const live = token.revokedAt === null && expiresAt > now;
  return { expiresAt, republishNeeded: live && portalTokenNeedsRepublish(token.signingKeyId) };
}

function sign(signingInput: string): Buffer {
  return createHmac("sha256", portalTokenKey()).update(signingInput, "utf8").digest();
}

/** Clamp a requested lifetime to the token ceiling. Never widens it. */
export function boundPortalTtlHours(ttlHours: number): number {
  if (!Number.isFinite(ttlHours) || ttlHours <= 0) return PORTAL_TOKEN_DEFAULT_TTL_HOURS;
  return Math.min(Math.floor(ttlHours), PORTAL_TOKEN_MAX_TTL_HOURS);
}

/**
 * Mint a token for an existing `PortalAccessToken` row.
 *
 * `expiresAt` is truncated to whole seconds so the signed `exp` and the stored
 * `expiresAt` cannot disagree by a fraction and make a token that the
 * signature accepts and the row refuses (or the reverse).
 */
export function signPortalToken(claims: {
  jti: string;
  engagementId: string;
  expiresAt: Date;
}): string {
  if (!TOKEN_ID.test(claims.jti) || !TOKEN_ID.test(claims.engagementId)) {
    throw new Error("Portal token ids must be short identifier strings");
  }
  const exp = Math.floor(claims.expiresAt.getTime() / 1000);
  if (!Number.isSafeInteger(exp) || exp <= 0) {
    throw new Error("Portal token expiry is not a valid time");
  }
  const payload: TokenPayload = { jti: claims.jti, eng: claims.engagementId, exp };
  const encoded = base64UrlEncode(Buffer.from(JSON.stringify(payload), "utf8"));
  const signingInput = `${PORTAL_TOKEN_VERSION}.${encoded}`;
  return `${signingInput}.${base64UrlEncode(sign(signingInput))}`;
}

/** The whole-second expiry a token minted for `expiresAt` will carry. */
export function tokenExpirySeconds(expiresAt: Date): Date {
  return new Date(Math.floor(expiresAt.getTime() / 1000) * 1000);
}

/**
 * Verify a token's signature and expiry. Does NOT check revocation — that
 * needs the database, and lives in `lib/portal-access.ts`.
 *
 * `now` is injectable for tests; production callers pass nothing.
 */
export function parsePortalToken(raw: string, now: Date = new Date()): PortalTokenParse {
  if (typeof raw !== "string" || raw.length === 0 || raw.length > MAX_PORTAL_TOKEN_LENGTH) {
    return { ok: false, reason: "malformed" };
  }
  const parts = raw.split(".");
  if (parts.length !== 3) return { ok: false, reason: "malformed" };
  const [version, encodedPayload, encodedSignature] = parts;
  if (version !== PORTAL_TOKEN_VERSION) return { ok: false, reason: "malformed" };

  const payloadBytes = base64UrlDecode(encodedPayload);
  const signature = base64UrlDecode(encodedSignature);
  if (!payloadBytes || !signature) return { ok: false, reason: "malformed" };

  // Signature first, before the payload is parsed: nothing an unauthenticated
  // caller supplies should reach JSON.parse until it has been authenticated.
  const expected = sign(`${version}.${encodedPayload}`);
  if (signature.length !== expected.length || !timingSafeEqual(signature, expected)) {
    return { ok: false, reason: "bad-signature" };
  }

  let payload: unknown;
  try {
    payload = JSON.parse(payloadBytes.toString("utf8"));
  } catch {
    return { ok: false, reason: "malformed" };
  }
  if (typeof payload !== "object" || payload === null) {
    return { ok: false, reason: "malformed" };
  }
  const { jti, eng, exp } = payload as Partial<TokenPayload>;
  if (
    typeof jti !== "string" || !TOKEN_ID.test(jti) ||
    typeof eng !== "string" || !TOKEN_ID.test(eng) ||
    typeof exp !== "number" || !Number.isSafeInteger(exp) || exp <= 0
  ) {
    return { ok: false, reason: "malformed" };
  }

  const expiresAt = new Date(exp * 1000);
  if (now.getTime() >= expiresAt.getTime()) return { ok: false, reason: "expired" };

  return { ok: true, claims: { jti, engagementId: eng, expiresAt } };
}
