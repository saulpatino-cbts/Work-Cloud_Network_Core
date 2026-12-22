import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/**
 * Board CORE #260 — the appliance's side of a 30-day client portal link.
 *
 * What this file proves, because these are the properties the design was
 * chosen for and the ones that would silently rot:
 *
 *   * a REVOKED token is refused — the capability no signed URL has;
 *   * an EXPIRED token is refused, by the row as well as by the signature;
 *   * a TAMPERED token is refused;
 *   * a token cannot be aimed outside its own engagement's storage scope;
 *   * every refusal is the SAME refusal, so nothing can be probed;
 *   * the minted URL and the token never reach an audit row or a log line.
 */

const mocks = vi.hoisted(() => ({
  findUnique: vi.fn(),
  update: vi.fn(),
  recordAuditEvent: vi.fn(),
  generatePortalObjectUrl: vi.fn(),
  checkRateLimit: vi.fn(),
}));

vi.mock("@/lib/prisma", () => ({
  prisma: { portalAccessToken: { findUnique: mocks.findUnique, update: mocks.update } },
}));
vi.mock("@/lib/audit", () => ({ recordAuditEvent: mocks.recordAuditEvent }));
vi.mock("@/lib/blob", () => ({
  generatePortalObjectUrl: mocks.generatePortalObjectUrl,
  // Not mocked away to a stub: the real rule is what the scope reconciliation
  // has to agree with, and a stub would make that check pass vacuously.
  portalScope: (engagementId: string) => `portal-${engagementId}`,
}));
vi.mock("@/lib/rate-limit", () => ({ checkRateLimit: mocks.checkRateLimit }));

import { exchangePortalToken } from "./portal-access";
import {
  PORTAL_AUDIT_RATE_ACTION,
  PORTAL_EXCHANGE_RATE_ACTION,
  PORTAL_NOT_AVAILABLE,
  servePortalObject,
} from "./portal-route";
import { signPortalToken, tokenExpirySeconds } from "./portal-token";

const TEST_KEY = Buffer.alloc(32, 7).toString("base64");
const MINTED = "https://storage.invalid/portal-eng-a/index.html?sig=short-lived";
const HOUR_MS = 3600 * 1000;

function liveRow(over: Record<string, unknown> = {}) {
  return {
    id: "tok1",
    engagementId: "eng-a",
    scope: "portal-eng-a",
    indexObject: "index.html",
    expiresAt: new Date(Date.now() + 24 * HOUR_MS),
    revokedAt: null,
    ...over,
  };
}

function token(over: { jti?: string; engagementId?: string; expiresAt?: Date } = {}) {
  return signPortalToken({
    jti: over.jti ?? "tok1",
    engagementId: over.engagementId ?? "eng-a",
    expiresAt: over.expiresAt ?? tokenExpirySeconds(new Date(Date.now() + 24 * HOUR_MS)),
  });
}

beforeEach(() => {
  vi.resetAllMocks();
  vi.stubEnv("CREDENTIAL_ENCRYPTION_KEY", TEST_KEY);
  mocks.findUnique.mockResolvedValue(liveRow());
  mocks.update.mockResolvedValue({});
  mocks.recordAuditEvent.mockResolvedValue(true);
  mocks.generatePortalObjectUrl.mockResolvedValue(MINTED);
  // Two budgets share this function, keyed by action name: the exchange
  // itself and the audit row it writes. Open by default; each test that cares
  // closes the one it is about.
  mocks.checkRateLimit.mockResolvedValue(true);
  vi.spyOn(console, "error").mockImplementation(() => {});
});
afterEach(() => { vi.unstubAllEnvs(); vi.restoreAllMocks(); });

describe("exchanging a valid token", () => {
  it("mints a short-lived URL for the publisher's index and redirects", async () => {
    const response = await servePortalObject(token(), null);
    expect(response.status).toBe(302);
    expect(response.headers.get("location")).toBe(MINTED);
    // The caller chose no object: the index name comes off the row.
    expect(mocks.generatePortalObjectUrl).toHaveBeenCalledWith("eng-a", "index.html");
  });

  it("mints for a named deliverable inside the same engagement", async () => {
    await servePortalObject(token(), "report.html");
    expect(mocks.generatePortalObjectUrl).toHaveBeenCalledWith("eng-a", "report.html");
  });

  it("never lets the redirect or the token be cached or referred onward", async () => {
    const response = await servePortalObject(token(), null);
    // The page the client is on contains the token; the target IS a credential.
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(response.headers.get("referrer-policy")).toBe("no-referrer");
  });

  it("records the access without the token or the minted URL", async () => {
    await servePortalObject(token(), "report.html");
    expect(mocks.recordAuditEvent).toHaveBeenCalledTimes(1);
    const event = mocks.recordAuditEvent.mock.calls[0][0];
    expect(event).toMatchObject({
      action: "portal.access.use", outcome: "success",
      engagementId: "eng-a", targetType: "PortalAccessToken",
      targetId: "tok1", targetLabel: "report.html",
    });
    const serialized = JSON.stringify(event);
    expect(serialized).not.toContain(MINTED);
    expect(serialized).not.toContain("v1.");
  });

  it("counts the use without letting a counter failure break the download", async () => {
    mocks.update.mockRejectedValue(new Error("db down"));
    const response = await servePortalObject(token(), null);
    expect(response.status).toBe(302);
    expect(mocks.update).toHaveBeenCalledWith({
      where: { id: "tok1" },
      data: { lastUsedAt: expect.any(Date), useCount: { increment: 1 } },
    });
  });
});

describe("refusals", () => {
  async function expectRefused(raw: string, object: string | null = null) {
    const response = await servePortalObject(raw, object);
    expect(response.status).toBe(404);
    expect(await response.text()).toBe(PORTAL_NOT_AVAILABLE);
    expect(mocks.generatePortalObjectUrl).not.toHaveBeenCalled();
    return response;
  }

  it("REFUSES A REVOKED TOKEN — the reason this design was chosen", async () => {
    mocks.findUnique.mockResolvedValue(liveRow({ revokedAt: new Date() }));
    await expectRefused(token());
    expect(mocks.recordAuditEvent).toHaveBeenCalledWith(
      expect.objectContaining({
        action: "portal.access.use", outcome: "failure",
        metadata: { reason: "revoked" },
      }),
    );
  });

  it("REFUSES AN EXPIRED TOKEN even when the signature is still inside its own exp", async () => {
    // The row is authoritative too: an operator who shortened it must win.
    mocks.findUnique.mockResolvedValue(
      liveRow({ expiresAt: new Date(Date.now() - HOUR_MS) }),
    );
    await expectRefused(token());
    expect(await exchangePortalToken(token(), null)).toEqual({ ok: false, reason: "expired" });
  });

  it("REFUSES AN EXPIRED TOKEN by its signed expiry, without reaching the database", async () => {
    const stale = token({ expiresAt: new Date(Date.now() - HOUR_MS) });
    await expectRefused(stale);
    expect(mocks.findUnique).not.toHaveBeenCalled();
  });

  it("REFUSES A TAMPERED TOKEN, and does not even look it up", async () => {
    const [version, payload, signature] = token().split(".");
    const claims = JSON.parse(Buffer.from(payload, "base64url").toString("utf8"));
    claims.eng = "eng-b";
    const forged = Buffer.from(JSON.stringify(claims), "utf8").toString("base64url");
    await expectRefused(`${version}.${forged}.${signature}`);
    expect(mocks.findUnique).not.toHaveBeenCalled();
    // Unauthentic: auditing it would let an anonymous caller grow the table.
    expect(mocks.recordAuditEvent).not.toHaveBeenCalled();
  });

  it("refuses a token whose row names a different engagement", async () => {
    mocks.findUnique.mockResolvedValue(liveRow({ engagementId: "eng-b" }));
    await expectRefused(token());
  });

  it("refuses a row whose recorded scope is not the one the signer would address", async () => {
    // The column is a reconciliation, not decoration: a row pointing at a
    // scope the minting path would never build must not be served.
    mocks.findUnique.mockResolvedValue(liveRow({ scope: "portal-eng-b" }));
    await expectRefused(token());
    expect(await exchangePortalToken(token(), null)).toEqual({
      ok: false,
      reason: "scope-mismatch",
    });
  });

  it("refuses a token with no row at all", async () => {
    mocks.findUnique.mockResolvedValue(null);
    await expectRefused(token());
  });

  it("refuses an object the scope rules reject, and never signs it", async () => {
    mocks.generatePortalObjectUrl.mockRejectedValue(new Error("Invalid portal object name"));
    const response = await servePortalObject(token(), "../../other/secret");
    expect(response.status).toBe(404);
    // Confinement is the signer's job; the route just must not leak the reason.
    expect(await response.text()).toBe(PORTAL_NOT_AVAILABLE);
  });

  it("gives the same answer to every refusal, so nothing can be probed", async () => {
    const bodies = new Set<string>();
    const statuses = new Set<number>();
    const cases: Array<() => void> = [
      () => mocks.findUnique.mockResolvedValue(null),
      () => mocks.findUnique.mockResolvedValue(liveRow({ revokedAt: new Date() })),
      () => mocks.findUnique.mockResolvedValue(liveRow({ engagementId: "eng-b" })),
      () => mocks.findUnique.mockResolvedValue(
        liveRow({ expiresAt: new Date(Date.now() - HOUR_MS) }),
      ),
    ];
    for (const prepare of cases) {
      prepare();
      const response = await servePortalObject(token(), null);
      statuses.add(response.status);
      bodies.add(await response.text());
    }
    // …and a token that was never issued by this appliance at all.
    const response = await servePortalObject("v1.bm90.YWJj", null);
    statuses.add(response.status);
    bodies.add(await response.text());
    expect([...statuses]).toEqual([404]);
    expect([...bodies]).toEqual([PORTAL_NOT_AVAILABLE]);
  });

  it("survives a storage or database outage without leaking its detail", async () => {
    mocks.findUnique.mockRejectedValue(new Error(`boom ${MINTED}`));
    const response = await servePortalObject(token(), null);
    expect(response.status).toBe(404);
    const logged = (console.error as unknown as { mock: { calls: string[][] } }).mock.calls
      .flat().join(" ");
    expect(logged).not.toContain(MINTED);
    expect(logged).toContain("Error");
  });
});

describe("budgets", () => {
  /** Closes one of the two budgets and leaves the other open. */
  function spend(action: string) {
    mocks.checkRateLimit.mockImplementation(async (_key: string, used: string) => used !== action);
  }

  it("still serves the object when this token's audit budget is spent", async () => {
    spend(PORTAL_AUDIT_RATE_ACTION);
    const response = await servePortalObject(token(), null);
    expect(response.status).toBe(302);
    expect(mocks.recordAuditEvent).not.toHaveBeenCalled();
  });

  it("budgets per token, not globally", async () => {
    await servePortalObject(token(), null);
    for (const action of [PORTAL_EXCHANGE_RATE_ACTION, PORTAL_AUDIT_RATE_ACTION]) {
      expect(mocks.checkRateLimit).toHaveBeenCalledWith(
        "tok1", action, expect.any(Number), expect.any(Number),
      );
    }
  });

  it("STOPS A LEAKED LINK FROM DRIVING UNBOUNDED PAID MINTING", async () => {
    // A 30-day link is held outside the organisation with no session in front
    // of it. Over budget, the exchange does not reach the database and does
    // not ask the cloud for a credential.
    spend(PORTAL_EXCHANGE_RATE_ACTION);
    const response = await servePortalObject(token(), null);
    expect(response.status).toBe(404);
    expect(await response.text()).toBe(PORTAL_NOT_AVAILABLE);
    expect(mocks.findUnique).not.toHaveBeenCalled();
    expect(mocks.generatePortalObjectUrl).not.toHaveBeenCalled();
  });

  it("charges the budget to the signed token id, which a caller cannot invent", async () => {
    spend(PORTAL_EXCHANGE_RATE_ACTION);
    await servePortalObject(token(), null);
    expect(mocks.checkRateLimit).toHaveBeenCalledWith(
      "tok1", PORTAL_EXCHANGE_RATE_ACTION, expect.any(Number), expect.any(Number),
    );
    // Unsigned junk never reaches the limiter, so its key space cannot be
    // churned to fill the cap and lock out real links.
    mocks.checkRateLimit.mockClear();
    await servePortalObject("v1.bm90.YWJj", null);
    expect(mocks.checkRateLimit).not.toHaveBeenCalled();
  });
});

describe("Referrer-Policy: no-referrer on EVERY portal response (CORE #320)", () => {
  // The URL a portal response answers CONTAINS THE TOKEN. Any response under
  // /api/portal/* that lets the browser fall back to its default policy would
  // send that URL in `Referer` to the next same-origin request, where the
  // edge's WAF and access logs record it. So every path is pinned here, not
  // only the success redirect.
  async function expectNoReferrer(raw: string, object: string | null = null) {
    const response = await servePortalObject(raw, object);
    expect(response.headers.get("referrer-policy")).toBe("no-referrer");
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    return response;
  }

  it("on the success redirect, page and deliverable", async () => {
    expect((await expectNoReferrer(token(), null)).status).toBe(302);
    expect((await expectNoReferrer(token(), "report.html")).status).toBe(302);
  });

  it.each<[string, () => string]>([
    ["revoked", () => { mocks.findUnique.mockResolvedValue(liveRow({ revokedAt: new Date() })); return token(); }],
    ["expired by its row", () => {
      mocks.findUnique.mockResolvedValue(liveRow({ expiresAt: new Date(Date.now() - HOUR_MS) }));
      return token();
    }],
    ["expired by its signature", () => token({ expiresAt: new Date(Date.now() - HOUR_MS) })],
    ["not found", () => { mocks.findUnique.mockResolvedValue(null); return token(); }],
    ["wrong engagement", () => { mocks.findUnique.mockResolvedValue(liveRow({ engagementId: "eng-b" })); return token(); }],
    ["scope mismatch", () => { mocks.findUnique.mockResolvedValue(liveRow({ scope: "portal-eng-b" })); return token(); }],
    ["malformed", () => "not-a-token"],
    ["empty", () => ""],
    ["over-long", () => "v1." + "a".repeat(5000)],
    ["bad signature", () => "v1.bm90.YWJj"],
    ["over the exchange budget", () => {
      mocks.checkRateLimit.mockImplementation(
        async (_key: string, action: string) => action !== PORTAL_EXCHANGE_RATE_ACTION,
      );
      return token();
    }],
    ["a database outage", () => { mocks.findUnique.mockRejectedValue(new Error("db down")); return token(); }],
    ["a storage signer failure", () => {
      mocks.generatePortalObjectUrl.mockRejectedValue(new Error("signer down"));
      return token();
    }],
    ["a missing signing key", () => {
      const raw = token();
      vi.stubEnv("CREDENTIAL_ENCRYPTION_KEY", "");
      return raw;
    }],
  ])("on the refusal for %s", async (_case, prepare) => {
    const raw = prepare();
    const response = await expectNoReferrer(raw, null);
    expect(response.status).toBe(404);
    expect(await response.text()).toBe(PORTAL_NOT_AVAILABLE);
  });

  it("on both route handlers, through the files Next.js actually serves", async () => {
    const page = await import("../app/api/portal/[token]/route");
    const deliverable = await import("../app/api/portal/[token]/d/[name]/route");
    const request = new Request("https://cna.invalid/api/portal/x");
    for (const raw of [token(), "not-a-token"]) {
      const responses = [
        await page.GET(request, { params: Promise.resolve({ token: raw }) }),
        await deliverable.GET(request, { params: Promise.resolve({ token: raw, name: "report.html" }) }),
      ];
      for (const response of responses) {
        expect(response.headers.get("referrer-policy")).toBe("no-referrer");
      }
    }
  });

  it("on what Next.js answers itself: next.config pins no-referrer for /api/portal/*, last", async () => {
    // 405 for another method, 404 for an unmatched sub-path and framework
    // error pages are not built by `servePortalObject`; only next.config's
    // header rules reach them. When two rules set one key the later wins, so
    // the portal rule must be the last that sets Referrer-Policy.
    const { default: config } = await import("../next.config");
    const rules = (await config.headers?.()) ?? [];
    const setting = rules.filter((rule) =>
      rule.headers.some((h) => h.key.toLowerCase() === "referrer-policy"),
    );
    const last = setting[setting.length - 1];
    expect(last.source).toBe("/api/portal/:path*");
    expect(last.headers).toContainEqual({ key: "Referrer-Policy", value: "no-referrer" });
  });

  it("on a trailing slash: Next's header-less built-in 308 is off and re-declared without /api/portal", async () => {
    // Every config redirect is sent with no header rule applied, so the portal's
    // trailing-slash redirect is left to middleware.ts (middleware.test.ts).
    const { getPathMatch } = await import("next/dist/shared/lib/router/utils/path-match");
    const { modifyRouteRegex } = await import("next/dist/lib/redirect-status");
    const { default: config } = await import("../next.config");
    expect(config.skipTrailingSlashRedirect).toBe(true);
    const redirects = (await config.redirects?.()) ?? [];
    expect(redirects).toHaveLength(1);
    const [rule] = redirects;
    expect(rule).toMatchObject({ destination: "/:path", permanent: true });
    // Compiled as Next.js compiles a custom redirect (router-utils/filesystem.js).
    const match = getPathMatch(rule.source, {
      strict: true,
      removeUnnamedParams: true,
      regexModifier: (regex: string) => modifyRouteRegex(regex, ["/_next"]),
    });

    for (const [path, rest] of [
      ["/dashboard/", "dashboard"],
      ["/a/b/c/", "a/b/c"],
      ["/a/b/c%20d/", "a/b/c%20d"],
      ["/x.txt/", "x.txt"],
      ["/api/health/", "api/health"],
      ["/api/", "api"],
      ["/api/portalx/", "api/portalx"],
    ]) {
      expect(match(path)).toEqual({ path: rest });
    }
    for (const path of [
      "/", "/dashboard", "/api/portal/", "/api/portal/tok/", "/api/portal/tok/d/a.html/",
      "/API/Portal/tok/", "/api/PORTAL/",
      // Escapes in the first two segments go to the middleware, which decodes.
      "/api/porta%6C/tok/", "/api%2Fportal%2Ftok/", "/%61pi/portal/tok/", "/a%20b/",
      // Next.js keeps custom redirects off its own assets.
      "/_next/static/x/",
    ]) {
      expect(match(path), path).toBe(false);
    }
  });
});
