/**
 * Exchanging a portal access token for a short-lived object URL (CORE #260).
 *
 * `lib/portal-token.ts` decides whether a token is authentic and unexpired.
 * This module decides whether it is still ALLOWED, which needs the database,
 * and then mints the object credential. The two are separate so that the
 * signature rules can be tested without a database and — more importantly —
 * so the revocation check has one home. A caller that imported only the
 * verifier would have a token that is cryptographically perfect and withdrawn
 * three weeks ago.
 *
 * Every refusal is the same refusal to the caller. The route maps every
 * `PortalAccessDenied` to one 404 with one body: an unauthenticated holder of
 * a link must not be able to tell "no such token" from "revoked" from "wrong
 * engagement", because that difference is an oracle for probing which
 * engagements exist and which links are still live.
 */

import { prisma } from "@/lib/prisma";
import { generatePortalObjectUrl, portalScope } from "@/lib/blob";
import { parsePortalToken } from "@/lib/portal-token";

/**
 * Why an exchange was refused. For the appliance's own audit trail and logs,
 * never for the response body.
 */
export type PortalAccessDenied =
  | "malformed"
  | "bad-signature"
  | "expired"
  | "unknown-token"
  | "revoked"
  | "engagement-mismatch"
  | "scope-mismatch"
  | "object-not-permitted";

export type PortalAccessResult =
  | {
      readonly ok: true;
      readonly url: string;
      readonly tokenId: string;
      readonly engagementId: string;
      readonly objectName: string;
    }
  | { readonly ok: false; readonly reason: PortalAccessDenied };

/**
 * Validate `rawToken` and mint a short-lived URL for one portal object.
 *
 * `requestedObject` is `null` for the portal page itself, in which case the
 * object is whatever the publisher recorded as `indexObject`. A caller never
 * chooses the index name, and a requested name is confined to the token's own
 * `portal-<engagement>` scope by `generatePortalObjectUrl`.
 */
export async function exchangePortalToken(
  rawToken: string,
  requestedObject: string | null,
): Promise<PortalAccessResult> {
  const parsed = parsePortalToken(rawToken);
  if (!parsed.ok) return { ok: false, reason: parsed.reason };

  const row = await prisma.portalAccessToken.findUnique({
    where: { id: parsed.claims.jti },
    select: {
      id: true,
      engagementId: true,
      scope: true,
      indexObject: true,
      expiresAt: true,
      revokedAt: true,
    },
  });
  if (!row) return { ok: false, reason: "unknown-token" };

  // The signed payload names an engagement and so does the row. They are
  // written together and can only diverge if one of them was tampered with,
  // so a mismatch is refused rather than resolved in favour of either.
  if (row.engagementId !== parsed.claims.engagementId) {
    return { ok: false, reason: "engagement-mismatch" };
  }
  // The scope the publisher actually wrote into, as the API reported it.
  // `generatePortalObjectUrl` derives the scope from the engagement id rather
  // than trusting this column, so the check is a reconciliation: if the two
  // ever disagree, the row points at storage the minting path would not
  // address, and serving it would hand the client either nothing or — worse —
  // an object from a scope nobody intended. Refused rather than reconciled,
  // because there is no safe way to pick a winner.
  if (row.scope !== portalScope(row.engagementId)) {
    return { ok: false, reason: "scope-mismatch" };
  }
  if (row.revokedAt !== null) return { ok: false, reason: "revoked" };
  // Checked again against the row, not only against the signed `exp`: the row
  // is what an operator can see and shorten, and a token whose signature
  // outlives its record must not be honoured.
  if (row.expiresAt.getTime() <= Date.now()) return { ok: false, reason: "expired" };

  const objectName = requestedObject ?? row.indexObject;
  let url: string;
  try {
    url = await generatePortalObjectUrl(row.engagementId, objectName);
  } catch {
    // A name the scope rules refuse, or storage that is not configured. Both
    // are "this link cannot serve that", and neither detail goes to the caller.
    return { ok: false, reason: "object-not-permitted" };
  }

  // Best effort, and deliberately not awaited into the failure path: losing a
  // usage counter must not turn a working download into an error. The
  // authoritative record of this exchange is the `portal.access.use` audit
  // event the route writes.
  await prisma.portalAccessToken
    .update({
      where: { id: row.id },
      data: { lastUsedAt: new Date(), useCount: { increment: 1 } },
    })
    .catch(() => undefined);

  return {
    ok: true,
    url,
    tokenId: row.id,
    engagementId: row.engagementId,
    objectName,
  };
}
