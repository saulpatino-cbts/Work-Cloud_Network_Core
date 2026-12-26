import { createHmac, hkdfSync } from "node:crypto";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { encrypt } from "./crypto";
import {
  boundPortalTtlHours,
  MAX_PORTAL_TOKEN_LENGTH,
  parsePortalToken,
  portalLinkBase,
  portalTokenKey,
  portalSigningKeyId,
  portalLinkStatus,
  portalTokenNeedsRepublish,
  PORTAL_BASE_URL_UNAVAILABLE,
  PORTAL_TOKEN_DEFAULT_TTL_HOURS,
  PORTAL_TOKEN_KEY_INFO,
  PORTAL_TOKEN_MAX_TTL_HOURS,
  PORTAL_TOKEN_VERSION,
  signPortalToken,
  tokenExpirySeconds,
} from "./portal-token";

/**
 * Board CORE #260. A portal link is a bearer credential that may live 30 days,
 * so the three ways it must fail are the subject of this file: an EXPIRED
 * token, a TAMPERED token and a token signed with the WRONG KEY. Revocation —
 * the fourth, and the reason this design was chosen — needs the database and
 * is proved in `portal-access.test.ts`.
 *
 * The key here is 32 deterministic bytes, not a credential: it exists so the
 * signing path runs, and every assertion is about structure, not secrecy.
 */
const TEST_KEY = Buffer.alloc(32, 7).toString("base64");
const OTHER_KEY = Buffer.alloc(32, 9).toString("base64");

const HOUR_MS = 3600 * 1000;
function inHours(hours: number): Date {
  return new Date(Date.now() + hours * HOUR_MS);
}

beforeEach(() => {
  vi.stubEnv("CREDENTIAL_ENCRYPTION_KEY", TEST_KEY);
  vi.stubEnv("NEXTAUTH_URL", "https://appliance.invalid");
});
afterEach(() => vi.unstubAllEnvs());

describe("portal token signing key", () => {
  it("is derived from CREDENTIAL_ENCRYPTION_KEY and is not that key", () => {
    const root = Buffer.from(TEST_KEY, "base64");
    const derived = portalTokenKey();
    expect(derived).toHaveLength(32);
    expect(derived.equals(root)).toBe(false);
    expect(
      derived.equals(
        Buffer.from(hkdfSync("sha256", root, Buffer.alloc(0), PORTAL_TOKEN_KEY_INFO, 32)),
      ),
    ).toBe(true);
  });

  it("is domain-separated from the credential encryption that shares the root", () => {
    // Both the AES key in lib/crypto.ts and this MAC key come from one secret.
    // Using one key for both would be the classic key-reuse mistake; the HKDF
    // `info` label is what makes them unrelated. Nothing here decrypts — the
    // point is that the two derivations do not produce the same bytes.
    const root = Buffer.from(TEST_KEY, "base64");
    expect(portalTokenKey().equals(root)).toBe(false);
    // And the credential path still works with the same root, unaffected.
    expect(encrypt("probe").split(":")).toHaveLength(3);
  });

  it("refuses to sign without a usable key rather than falling back", () => {
    vi.stubEnv("CREDENTIAL_ENCRYPTION_KEY", "");
    expect(() => portalTokenKey()).toThrow(/not set/);
    vi.stubEnv("CREDENTIAL_ENCRYPTION_KEY", Buffer.alloc(16).toString("base64"));
    expect(() => portalTokenKey()).toThrow(/32 bytes/);
  });

  it("refuses a key that is not strictly base64, exactly as lib/crypto.ts does", () => {
    // Node's base64 decoder drops characters it does not recognise, so a
    // typo'd key decodes to *something*. Without the round-trip check this
    // module would sign with a secret the sibling reader of the same variable
    // does not agree on, and the operator would never be told.
    const valid = Buffer.alloc(32, 9).toString("base64");
    vi.stubEnv("CREDENTIAL_ENCRYPTION_KEY", `${valid.slice(0, -2)}*!${valid.slice(-2)}`);
    expect(() => portalTokenKey()).toThrow(/valid base64/);
  });
});

describe("signing key id (CORE #308)", () => {
  it("is a stable 16-hex fingerprint that differs per key", () => {
    const id = portalSigningKeyId();
    expect(id).toMatch(/^[0-9a-f]{16}$/);
    expect(portalSigningKeyId()).toBe(id);
    vi.stubEnv("CREDENTIAL_ENCRYPTION_KEY", OTHER_KEY);
    expect(portalSigningKeyId()).not.toBe(id);
  });

  it("flags a live token signed by a retired key, and only that", () => {
    const oldId = portalSigningKeyId();
    expect(portalTokenNeedsRepublish(oldId)).toBe(false);
    vi.stubEnv("CREDENTIAL_ENCRYPTION_KEY", OTHER_KEY);
    expect(portalTokenNeedsRepublish(oldId)).toBe(true);
    // Issued before the signer was recorded: unknown, so not claimed.
    expect(portalTokenNeedsRepublish(null)).toBe(false);
    // No usable key: the panel does not guess either way.
    vi.stubEnv("CREDENTIAL_ENCRYPTION_KEY", "");
    expect(portalTokenNeedsRepublish(oldId)).toBe(false);
  });

  it("judges only the publication the newest token backs, at the token's expiry", () => {
    const now = new Date();
    const oldId = portalSigningKeyId();
    vi.stubEnv("CREDENTIAL_ENCRYPTION_KEY", OTHER_KEY);
    const publication = { createdAt: inHours(-2), expiresAt: inHours(48) };
    const token = { issuedAt: inHours(-1), expiresAt: inHours(24), revokedAt: null, signingKeyId: oldId };

    // The token backs the publication: its retired signer flags it, its expiry rules.
    expect(portalLinkStatus(publication, token, now)).toEqual({ expiresAt: token.expiresAt, republishNeeded: true });
    // Token expired before the publication row: shown expired, never "live" again.
    const expired = { ...token, expiresAt: inHours(-0.5) };
    expect(portalLinkStatus(publication, expired, now)).toEqual({ expiresAt: expired.expiresAt, republishNeeded: false });
    // Withdrawn: nothing to republish.
    expect(portalLinkStatus(publication, { ...token, revokedAt: now }, now).republishNeeded).toBe(false);
    // A later direct (storage-signed) publication has no token; the older one does not judge it.
    const direct = { createdAt: inHours(-0.25), expiresAt: inHours(12) };
    expect(portalLinkStatus(direct, token, now)).toEqual({ expiresAt: direct.expiresAt, republishNeeded: false });
    expect(portalLinkStatus(null, token, now)).toEqual({ expiresAt: null, republishNeeded: false });
  });
});

describe("minting", () => {
  it("produces a versioned three-part token", () => {
    const token = signPortalToken({ jti: "tok1", engagementId: "eng1", expiresAt: inHours(1) });
    const parts = token.split(".");
    expect(parts).toHaveLength(3);
    expect(parts[0]).toBe(PORTAL_TOKEN_VERSION);
  });

  it("carries only the ids and the expiry — nothing about storage", () => {
    const expiresAt = inHours(24);
    const token = signPortalToken({ jti: "tok1", engagementId: "eng1", expiresAt });
    const payload = JSON.parse(
      Buffer.from(token.split(".")[1], "base64url").toString("utf8"),
    ) as Record<string, unknown>;
    expect(Object.keys(payload).sort()).toEqual(["eng", "exp", "jti"]);
    expect(payload.exp).toBe(Math.floor(expiresAt.getTime() / 1000));
  });

  it("bounds a requested lifetime to 30 days and never widens it", () => {
    expect(boundPortalTtlHours(24)).toBe(24);
    expect(boundPortalTtlHours(24 * 365)).toBe(PORTAL_TOKEN_MAX_TTL_HOURS);
    expect(PORTAL_TOKEN_MAX_TTL_HOURS).toBe(30 * 24);
    // Nonsense falls back to the default rather than to "unbounded".
    expect(boundPortalTtlHours(0)).toBe(PORTAL_TOKEN_DEFAULT_TTL_HOURS);
    expect(boundPortalTtlHours(-5)).toBe(PORTAL_TOKEN_DEFAULT_TTL_HOURS);
    expect(boundPortalTtlHours(Number.NaN)).toBe(PORTAL_TOKEN_DEFAULT_TTL_HOURS);
  });

  it("truncates expiry to whole seconds so the row and the token agree", () => {
    const ragged = new Date(1_800_000_000_123);
    expect(tokenExpirySeconds(ragged).getTime()).toBe(1_800_000_000_000);
  });
});

describe("verification", () => {
  it("accepts a token it has just minted", () => {
    const expiresAt = tokenExpirySeconds(inHours(1));
    const token = signPortalToken({ jti: "tok1", engagementId: "eng1", expiresAt });
    const parsed = parsePortalToken(token);
    expect(parsed.ok).toBe(true);
    if (!parsed.ok) return;
    expect(parsed.claims).toEqual({ jti: "tok1", engagementId: "eng1", expiresAt });
  });

  it("REFUSES AN EXPIRED TOKEN", () => {
    const token = signPortalToken({ jti: "tok1", engagementId: "eng1", expiresAt: inHours(1) });
    // Still good now…
    expect(parsePortalToken(token).ok).toBe(true);
    // …and refused once its own expiry has passed, signature untouched.
    const later = new Date(Date.now() + 2 * HOUR_MS);
    expect(parsePortalToken(token, later)).toEqual({ ok: false, reason: "expired" });
  });

  it("refuses a token at the exact instant it expires", () => {
    const expiresAt = tokenExpirySeconds(inHours(1));
    const token = signPortalToken({ jti: "tok1", engagementId: "eng1", expiresAt });
    expect(parsePortalToken(token, expiresAt)).toEqual({ ok: false, reason: "expired" });
  });

  it("REFUSES A TAMPERED TOKEN — payload edited to extend its own life", () => {
    const token = signPortalToken({ jti: "tok1", engagementId: "eng1", expiresAt: inHours(1) });
    const [version, payload, signature] = token.split(".");
    const claims = JSON.parse(Buffer.from(payload, "base64url").toString("utf8"));
    claims.exp += 10 * 365 * 24 * 3600;
    const forged = Buffer.from(JSON.stringify(claims), "utf8").toString("base64url");
    expect(parsePortalToken(`${version}.${forged}.${signature}`)).toEqual({
      ok: false, reason: "bad-signature",
    });
  });

  it("REFUSES A TAMPERED TOKEN — engagement swapped to another one", () => {
    const token = signPortalToken({ jti: "tok1", engagementId: "eng1", expiresAt: inHours(1) });
    const [version, payload, signature] = token.split(".");
    const claims = JSON.parse(Buffer.from(payload, "base64url").toString("utf8"));
    claims.eng = "eng2";
    const forged = Buffer.from(JSON.stringify(claims), "utf8").toString("base64url");
    expect(parsePortalToken(`${version}.${forged}.${signature}`)).toEqual({
      ok: false, reason: "bad-signature",
    });
  });

  it("refuses a token signed with a different appliance's key", () => {
    const token = signPortalToken({ jti: "tok1", engagementId: "eng1", expiresAt: inHours(1) });
    vi.stubEnv("CREDENTIAL_ENCRYPTION_KEY", OTHER_KEY);
    expect(parsePortalToken(token)).toEqual({ ok: false, reason: "bad-signature" });
  });

  it("signs with the CURRENT key only: rotation invalidates outstanding links (CORE #165)", () => {
    const token = signPortalToken({ jti: "tok1", engagementId: "eng1", expiresAt: inHours(1) });
    // Rotate: new current key, the old one moved to the decrypt-only list.
    vi.stubEnv("CREDENTIAL_ENCRYPTION_KEY", OTHER_KEY);
    vi.stubEnv("CREDENTIAL_ENCRYPTION_KEYS_PREVIOUS", TEST_KEY);
    expect(parsePortalToken(token)).toEqual({ ok: false, reason: "bad-signature" });
  });

  it("refuses a signature made over the payload with the ROOT key", () => {
    // What an attacker who learned CREDENTIAL_ENCRYPTION_KEY's use elsewhere
    // might try without knowing the derivation.
    const expiresAt = tokenExpirySeconds(inHours(1));
    const payload = Buffer.from(
      JSON.stringify({ jti: "tok1", eng: "eng1", exp: expiresAt.getTime() / 1000 }),
      "utf8",
    ).toString("base64url");
    const input = `${PORTAL_TOKEN_VERSION}.${payload}`;
    const naive = createHmac("sha256", Buffer.from(TEST_KEY, "base64"))
      .update(input, "utf8").digest().toString("base64url");
    expect(parsePortalToken(`${input}.${naive}`)).toEqual({ ok: false, reason: "bad-signature" });
  });

  it("refuses a relabelled version, because the version is signed material", () => {
    const token = signPortalToken({ jti: "tok1", engagementId: "eng1", expiresAt: inHours(1) });
    const [, payload, signature] = token.split(".");
    expect(parsePortalToken(`v2.${payload}.${signature}`)).toEqual({
      ok: false, reason: "malformed",
    });
  });

  it.each([
    ["empty", ""],
    ["no separators", "notatoken"],
    ["two parts", "v1.abc"],
    ["four parts", "v1.a.b.c"],
    ["non-base64url payload", "v1.not*base64.sig"],
    ["non-base64url signature", "v1.YWJj.not*base64"],
  ])("refuses a %s token as malformed", (_label, raw) => {
    expect(parsePortalToken(raw)).toEqual({ ok: false, reason: "malformed" });
  });

  it("refuses an oversized token without parsing it", () => {
    const huge = `v1.${"A".repeat(MAX_PORTAL_TOKEN_LENGTH)}.AAAA`;
    expect(parsePortalToken(huge)).toEqual({ ok: false, reason: "malformed" });
  });

  it("refuses base64url that does not round-trip, so one signature has one token", () => {
    const token = signPortalToken({ jti: "tok1", engagementId: "eng1", expiresAt: inHours(1) });
    const [version, payload, signature] = token.split(".");
    // A trailing "=" decodes to the same bytes under a lenient decoder; the
    // round-trip check is what stops two spellings sharing one signature.
    expect(parsePortalToken(`${version}.${payload}=.${signature}`).ok).toBe(false);
  });

  it("refuses an authentic signature over a payload of the wrong shape", () => {
    // Signed by this appliance, so the signature passes — the claim checks are
    // what must refuse it.
    for (const claims of [
      { jti: "tok1", eng: "eng1" },
      { jti: "tok1", eng: "eng1", exp: "soon" },
      { jti: "", eng: "eng1", exp: 2_000_000_000 },
      { jti: "tok1", eng: "../other", exp: 2_000_000_000 },
    ]) {
      const payload = Buffer.from(JSON.stringify(claims), "utf8").toString("base64url");
      const input = `${PORTAL_TOKEN_VERSION}.${payload}`;
      const signature = createHmac("sha256", portalTokenKey())
        .update(input, "utf8").digest().toString("base64url");
      expect(parsePortalToken(`${input}.${signature}`)).toEqual({
        ok: false, reason: "malformed",
      });
    }
  });
});

describe("link base", () => {
  it("addresses the appliance's own https origin under the portal route", () => {
    expect(portalLinkBase("tok")).toBe("https://appliance.invalid/api/portal/tok");
  });

  it("refuses a non-https or missing public origin rather than leaking the token", () => {
    for (const value of ["http://localhost:3000", "", "not a url"]) {
      vi.stubEnv("NEXTAUTH_URL", value);
      expect(() => portalLinkBase("tok")).toThrow(PORTAL_BASE_URL_UNAVAILABLE);
    }
  });
});
