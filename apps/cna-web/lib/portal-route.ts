/**
 * Serving one appliance-mediated portal request (board CORE #260).
 *
 * Both portal routes — the page itself and one deliverable — are this function
 * with a different object name. They are deliberately not two
 * implementations: the security decisions (uniform refusal, no referrer, no
 * caching, what gets audited) must be identical, and two copies drift.
 *
 * THE CALLER IS UNAUTHENTICATED AND EXTERNAL. There is no session, no
 * membership and no role. The only thing presented is a bearer token in the
 * URL path. Three consequences shape everything below:
 *
 *   1. **One refusal.** Every failure returns the same 404 with the same
 *      body. "No such token", "revoked", "expired" and "wrong engagement" are
 *      indistinguishable, because the difference would be an oracle for
 *      probing which engagements exist and which links are still live.
 *
 *   2. **No referrer, ever.** The URL the client is on CONTAINS THE TOKEN, and
 *      the URL it is redirected to IS a short-lived object credential.
 *      `Referrer-Policy: no-referrer` stops the first from reaching cloud
 *      storage in a `Referer` header and stops the second from reaching
 *      anywhere a portal page might link.
 *
 *   3. **Nothing is cached.** `no-store` on the redirect: a CDN or proxy that
 *      cached a 302 would hand one client's minted credential to the next
 *      caller, and keep serving it after the token was revoked. The
 *      appliances' CDN behaviours already disable caching, but this response
 *      states it itself rather than depending on that.
 *
 * NEITHER THE TOKEN NOR THE MINTED URL IS EVER LOGGED OR RETURNED. Not in an
 * audit row, not in a console line, not in an error. The audit row names the
 * token's id — the database row an operator can revoke — and the object, which
 * are the two things an incident actually needs.
 */

import { NextResponse } from "next/server";

import { recordAuditEvent } from "@/lib/audit";
import { exchangePortalToken, type PortalAccessDenied } from "@/lib/portal-access";
import { parsePortalToken } from "@/lib/portal-token";
import { checkRateLimit } from "@/lib/rate-limit";

/** The single body every refusal returns. */
export const PORTAL_NOT_AVAILABLE = "This delivery portal link is not available.";

/**
 * Audit namespace and budget for portal exchanges.
 *
 * An audit row is written for an authentic token's every use and every
 * refusal, which is the access record a 30-day external bearer link is worth.
 * But "write a row per request" from an endpoint anyone holding a link can
 * call is remote table growth, so the writes — NOT the requests — are bounded
 * per token per window. A portal page with many deliverables issues a burst of
 * legitimate requests, so the budget is far above that burst; a caller who
 * exceeds it is still served, and only the duplicate row is dropped.
 */
export const PORTAL_AUDIT_RATE_ACTION = "portal-access-audit";
export const PORTAL_AUDIT_RATE_LIMIT = 120;
export const PORTAL_AUDIT_RATE_WINDOW_MS = 5 * 60 * 1000;

/**
 * Budget for the EXCHANGE itself, not just its audit row.
 *
 * Every request that gets past the signature costs a database read and, on a
 * success, a call to the cloud to mint a credential — `getUserDelegationKey`
 * on Azure, a signer on AWS. A 30-day link is held by someone outside the
 * organisation with no session and no rate limiter of their own in front of
 * it, so a leaked link is also a way to make the appliance do unbounded paid
 * work against its own cloud control plane.
 *
 * The budget is keyed on the token id out of the SIGNED payload, which is the
 * property that makes it safe: a caller cannot invent keys without the
 * signing key, so the limiter's key space is bounded by the tokens this
 * appliance actually issued, and one leaked link cannot exhaust the cap for
 * the others. Unsigned junk never reaches the limiter at all — it is refused
 * before this point and costs nothing but the HMAC.
 *
 * The limit is well above a real portal page opening every deliverable at
 * once, and the window is short, so a client who hits it retries into an open
 * budget seconds later. The limiter is per process, as the whole module is:
 * with several web tasks running, the effective ceiling is this number times
 * the task count. That is a bound on the damage, not an exact quota, and it
 * is the right trade for a check that must not itself need the database.
 */
export const PORTAL_EXCHANGE_RATE_ACTION = "portal-access-exchange";
export const PORTAL_EXCHANGE_RATE_LIMIT = 60;
export const PORTAL_EXCHANGE_RATE_WINDOW_MS = 60 * 1000;

/**
 * Refusals that are never audited, because they cost no database work and an
 * unauthenticated caller can produce them without limit. A token that fails
 * its signature was not issued by this appliance, so there is no access to
 * record — only scanner noise, which would be the table-growth vector the
 * budget above exists to close.
 */
const UNAUDITED: ReadonlySet<PortalAccessDenied> = new Set<PortalAccessDenied>([
  "malformed",
  "bad-signature",
]);

function refuse(): NextResponse {
  return new NextResponse(PORTAL_NOT_AVAILABLE, {
    status: 404,
    headers: {
      "Cache-Control": "private, no-store",
      "Referrer-Policy": "no-referrer",
      "Content-Type": "text/plain; charset=utf-8",
      "X-Content-Type-Options": "nosniff",
    },
  });
}

/**
 * Records one exchange, success or refusal, unless it is unauditable noise or
 * over this token's window budget. Never throws: `recordAuditEvent` resolves
 * `false` rather than rejecting, and an audit failure must not turn a working
 * download into an error.
 */
async function auditExchange(
  tokenId: string | null,
  engagementId: string | null,
  objectName: string | null,
  outcome: "success" | "failure",
  reason: PortalAccessDenied | null,
): Promise<void> {
  if (tokenId === null) return;
  if (!(await checkRateLimit(
    tokenId,
    PORTAL_AUDIT_RATE_ACTION,
    PORTAL_AUDIT_RATE_LIMIT,
    PORTAL_AUDIT_RATE_WINDOW_MS,
  ))) {
    return;
  }
  await recordAuditEvent({
    action: "portal.access.use",
    outcome,
    engagementId,
    targetType: "PortalAccessToken",
    targetId: tokenId,
    // The object NAME, which the publisher chose from a deliverable title.
    // Never the minted URL and never the token.
    targetLabel: objectName,
    metadata: reason === null ? undefined : { reason },
  });
}

/**
 * Validate a presented portal token and redirect to a freshly minted,
 * short-lived object URL on whichever cloud this appliance runs.
 *
 * `objectName` is `null` for the portal page itself.
 */
export async function servePortalObject(
  rawToken: string,
  objectName: string | null,
): Promise<NextResponse> {
  try {
    return await exchangeOrRefuse(rawToken, objectName);
  } catch (error) {
    // A database or storage failure, or an appliance whose signing key is
    // misconfigured. Log the error NAME only: an exception message from the
    // storage SDK can carry the signed URL it was building, and a Prisma
    // error renders the `where` clause that holds the token id.
    const name = error instanceof Error ? error.name : "unknown error";
    console.error(`[portal] exchange failed: ${name}`);
    return refuse();
  }
}

/**
 * The decision itself. Separate from `servePortalObject` only so that the one
 * `catch` above covers every step — including `parsePortalToken`, which
 * derives a key from `CREDENTIAL_ENCRYPTION_KEY` and throws on an appliance
 * that was deployed without one. A misconfigured appliance must give an
 * external caller the same uniform 404 as any other failure, never a 500 that
 * says the deployment is broken.
 */
async function exchangeOrRefuse(
  rawToken: string,
  objectName: string | null,
): Promise<NextResponse> {
  // Parsed here only to learn the token id, for the audit row and the
  // exchange budget. The authoritative decision, including revocation, is
  // `exchangePortalToken`.
  const parsed = parsePortalToken(rawToken);
  const tokenId = parsed.ok ? parsed.claims.jti : null;

  if (
    tokenId !== null &&
    !(await checkRateLimit(
      tokenId,
      PORTAL_EXCHANGE_RATE_ACTION,
      PORTAL_EXCHANGE_RATE_LIMIT,
      PORTAL_EXCHANGE_RATE_WINDOW_MS,
    ))
  ) {
    // Over budget. The same 404 as everything else — a distinct 429 would
    // confirm to a prober that this token id names a real, live link.
    return refuse();
  }

  const result = await exchangePortalToken(rawToken, objectName);

  if (!result.ok) {
    if (!UNAUDITED.has(result.reason)) {
      await auditExchange(
        tokenId,
        parsed.ok ? parsed.claims.engagementId : null,
        objectName,
        "failure",
        result.reason,
      );
    }
    return refuse();
  }

  await auditExchange(result.tokenId, result.engagementId, result.objectName, "success", null);

  return NextResponse.redirect(result.url, {
    status: 302,
    headers: {
      "Cache-Control": "private, no-store",
      "Referrer-Policy": "no-referrer",
    },
  });
}
