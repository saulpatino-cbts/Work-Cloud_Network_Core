/**
 * The delivery portal page, reached by an external client (board CORE #260).
 *
 * `GET /api/portal/<token>` — validates the token and redirects to a freshly
 * minted, short-lived URL for the portal page in the engagement's storage
 * scope. The client never learns which cloud, bucket or container that is.
 *
 * Deliberately under `/api`, which `middleware.ts` excludes from its matcher:
 * the caller has no session and must not be bounced to `/auth/signin`.
 *
 * The object name is NOT a parameter here. The page's name is whatever the
 * publisher recorded on the token row, so an external caller cannot aim this
 * route at another object by spelling one.
 */

import { servePortalObject } from "@/lib/portal-route";

export async function GET(
  _req: Request,
  { params }: { params: Promise<{ token: string }> },
) {
  const { token } = await params;
  return servePortalObject(token, null);
}
