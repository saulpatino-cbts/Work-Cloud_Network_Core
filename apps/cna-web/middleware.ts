import { NextResponse } from "next/server";
import type { NextRequest } from "next/server";

import { DRAWIO_BASE_PATH } from "@/lib/drawio-embed";

// Auth.js v5 with PrismaAdapter (database sessions) cannot run in Edge Runtime.
// Importing `auth` from "@/lib/auth" here would instantiate PrismaClient in
// Edge Runtime, which is unsupported and causes UnknownAction errors.
//
// Pattern: use a lightweight cookie-presence check here (UX redirect only).
// Real session validation (DB lookup) happens in server components via auth()
// running in Node.js runtime. The middleware is NOT the security gate — server
// components are. This matches the Auth.js v5 recommended pattern for
// database-session adapters.
/**
 * Content-Security-Policy for the self-hosted draw.io editor (CORE #183).
 *
 * The editor is a third-party application we serve ourselves, so it gets its
 * own policy rather than the app's. Every directive resolves to this origin
 * and nothing else: there is no host source anywhere in it, which is what
 * turns "the bundle does not call out" from an observation about one release
 * into an enforced property of every release we ever ship.
 *
 * `frame-ancestors 'self'` rather than `'none'`, because the editor is framed
 * by the diagram page. `style-src` needs `'unsafe-inline'`: mxGraph styles
 * shapes through the `style` attribute. `script-src` deliberately does NOT
 * carry `'unsafe-inline'` or `'unsafe-eval'` — draw.io 32.8.3 was observed
 * booting, loading a topology and exporting SVG under exactly this policy with
 * no violation reported.
 */
const DRAWIO_CSP = [
  "default-src 'none'",
  "script-src 'self'",
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data: blob:",
  "font-src 'self' data:",
  "connect-src 'self' data: blob:",
  "media-src 'self' data: blob:",
  "worker-src 'self' blob:",
  "frame-src 'self' data: blob:",
  "frame-ancestors 'self'",
  "base-uri 'none'",
  "form-action 'none'",
  "object-src 'none'",
].join("; ");

/**
 * Delivery-portal paths (CORE #320), matched case-insensitively against the
 * raw path and the path it decodes to.
 */
const PORTAL_PATH = /^\/api\/portal(?:\/|$)/i;
/**
 * A `%` escape in the first two path segments. `next.config.ts` leaves the
 * trailing-slash redirect of these paths to the middleware, which can see
 * whether they decode to a portal path.
 */
const ESCAPED_HEAD = /^\/(?:[^/]*%|[^/]*\/[^/]*%)/;

function isPortalPath(pathname: string): boolean {
  if (PORTAL_PATH.test(pathname)) return true;
  try {
    return PORTAL_PATH.test(decodeURIComponent(pathname));
  } catch {
    return false;
  }
}

export function middleware(req: NextRequest) {
  // A portal URL carries a bearer token, so every response under it says
  // `no-referrer` — including the 308 to its canonical, slashless form, which
  // `next.config.ts` takes away from Next.js's header-less built-in redirect.
  // Read the raw URL: `nextUrl` may normalise the trailing slash away.
  const url = new URL(req.url);
  const portal = isPortalPath(url.pathname);
  if (url.pathname !== "/" && url.pathname.endsWith("/") && (portal || ESCAPED_HEAD.test(url.pathname))) {
    url.pathname = url.pathname.slice(0, -1);
    const redirect = NextResponse.redirect(url, 308);
    if (portal) redirect.headers.set("Referrer-Policy", "no-referrer");
    return redirect;
  }
  // Any other portal request is the route handler's; the page CSP, nonce and
  // session redirect below are not for it. The header is set here too, for an
  // escaped form (`/api/porta%6C/<token>`) that no route or header rule
  // matches and Next.js answers with its own 404.
  if (portal) {
    const response = NextResponse.next();
    response.headers.set("Referrer-Policy", "no-referrer");
    return response;
  }

  // The draw.io bundle is static third-party content with its own policy, and
  // it needs neither the nonce nor the session redirect below.
  if (
    req.nextUrl.pathname === DRAWIO_BASE_PATH ||
    req.nextUrl.pathname.startsWith(`${DRAWIO_BASE_PATH}/`)
  ) {
    const drawioResponse = NextResponse.next();
    drawioResponse.headers.set("Content-Security-Policy", DRAWIO_CSP);
    return drawioResponse;
  }

  // OWA-01: Generate a unique nonce for script elements
  const nonce = Buffer.from(crypto.randomUUID()).toString("base64");
  const isProd = process.env.NODE_ENV === "production";
  const scriptCsp = isProd ? `'nonce-${nonce}'` : `'unsafe-inline' 'unsafe-eval'`;

  const cspHeader = `
    default-src 'self';
    script-src 'self' ${scriptCsp};
    style-src 'self' 'unsafe-inline';
    img-src 'self' data:;
    font-src 'self';
    connect-src 'self' https://login.microsoftonline.com https://*.openai.azure.com;
    frame-src 'self';
    frame-ancestors 'none';
    object-src 'none';
    upgrade-insecure-requests;
  `.replace(/\s{2,}/g, " ").trim();

  // Pass nonce to Next.js components via request headers
  const requestHeaders = new Headers(req.headers);
  requestHeaders.set("x-nonce", nonce);
  requestHeaders.set("Content-Security-Policy", cspHeader);

  const isDashboard = req.nextUrl.pathname.startsWith("/dashboard");
  if (isDashboard) {
    // Auth.js v5 sets __Secure-authjs.session-token in HTTPS contexts (AFD).
    // OWA-04: The non-Secure prefix fallback is restricted to non-production to prevent
    // a forged or expired non-Secure cookie from bypassing the redirect guard in production.
    // Real session validation (DB lookup) always happens in server components regardless.
    const hasSession =
      req.cookies.has("__Secure-authjs.session-token") ||
      (process.env.NODE_ENV !== "production" &&
        req.cookies.has("authjs.session-token"));

    if (!hasSession) {
      const signinUrl = new URL("/auth/signin", req.url);
      return NextResponse.redirect(signinUrl);
    }
  }

  const response = NextResponse.next({
    request: {
      headers: requestHeaders,
    },
  });
  response.headers.set("Content-Security-Policy", cspHeader);
  return response;
}

export const config = {
  // Match all routes except API, Next.js internals, and static assets — plus
  // the delivery portal (CORE #320). Next.js matches these case-sensitively
  // (raw path, then decoded), so the portal entry spells out both cases.
  matcher: [
    "/((?!api|_next/static|_next/image|favicon.ico).*)",
    "/:api([Aa][Pp][Ii])/:portal([Pp][Oo][Rr][Tt][Aa][Ll])/:path*",
  ],
};
