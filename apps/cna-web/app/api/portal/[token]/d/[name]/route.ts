/**
 * One deliverable inside a delivery portal (board CORE #260).
 *
 * `GET /api/portal/<token>/d/<name>` — the links the generated portal page
 * carries. The same token that opened the page opens its deliverables, and
 * each request mints its own short-lived object credential.
 *
 * `name` is a single decoded path segment supplied by the caller, so it is
 * untrusted. It is confined twice: `generatePortalObjectUrl` refuses anything
 * that is not a plain object name, and it builds the reference from the
 * token's own `portal-<engagement>` scope rather than from anything presented
 * here. A token for one engagement therefore cannot address another's
 * objects, whatever the name is spelled as.
 */

import { servePortalObject } from "@/lib/portal-route";

export async function GET(
  _req: Request,
  { params }: { params: Promise<{ token: string; name: string }> },
) {
  const { token, name } = await params;
  return servePortalObject(token, name);
}
