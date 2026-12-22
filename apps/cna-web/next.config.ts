import type { NextConfig } from "next";
import path from "path";

const securityHeaders = [
  // Prevent clickjacking
  { key: "X-Frame-Options", value: "DENY" },
  // Prevent MIME-type sniffing
  { key: "X-Content-Type-Options", value: "nosniff" },
  // Force HTTPS (1 year, includeSubDomains, preload)
  { key: "Strict-Transport-Security", value: "max-age=31536000; includeSubDomains; preload" },
  // Restrict referrer to same-origin for external requests
  { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
  // Disable browser features not used by this app
  { key: "Permissions-Policy", value: "camera=(), microphone=(), geolocation=(), payment=(), usb=(), serial=(), hid=(), bluetooth=(), display-capture=()" },
];

const nextConfig: NextConfig = {
  output: "standalone",
  serverExternalPackages: ["@prisma/client"],
  outputFileTracingRoot: path.join(__dirname, "../.."),
  experimental: {
    serverActions: {
      // Allow large document uploads (up to 50 MB) via Server Actions.
      bodySizeLimit: "52mb",
    },
  },
  // CORE #320: Next.js's built-in trailing-slash 308 is returned without ANY
  // header rule applied (`resHeaders: null` for every config redirect in
  // next/dist/server/lib/router-utils/resolve-routes.js), so a portal URL with
  // a trailing slash got no `Referrer-Policy: no-referrer`. The built-in
  // redirect is switched off here, re-declared below for every other path
  // exactly as Next.js declares it, and `middleware.ts` answers the portal's
  // own trailing-slash redirect with the header. Side effect: with this set,
  // `<Link>` / `router.push` no longer strip a trailing slash in the browser,
  // so such a link costs one server 308 (no link in this app has one).
  skipTrailingSlashRedirect: true,
  async redirects() {
    return [
      {
        // Next.js's own rule for `trailingSlash: false` is `/:path+/` →
        // `/:path+` (next/dist/lib/load-custom-routes.js). This is that rule
        // minus the paths `middleware.ts` redirects instead: `/api/portal`
        // (matched case-insensitively, as Next.js matches route sources), and
        // any path with a `%` escape in its first two segments, because this
        // rule sees the raw path and only the middleware sees what it decodes
        // to (`/api/porta%6C/<token>/` is a portal URL).
        source: "/:path((?!api/portal(?:/|$))(?![^/]*%)(?![^/]*/[^/]*%).+)/",
        destination: "/:path",
        permanent: true,
      },
    ];
  },
  async headers() {
    return [
      {
        // Apply security headers to all routes
        source: "/(.*)",
        headers: securityHeaders,
      },
      {
        // Override X-Frame-Options for the print/presentation route (still blocked by CSP frame-ancestors)
        source: "/engagements/:id/presentation/(.*)",
        headers: [{ key: "X-Frame-Options", value: "SAMEORIGIN" }],
      },
      {
        // The self-hosted draw.io editor (CORE #183) is framed by the diagram
        // page. The blanket `X-Frame-Options: DENY` above would stop the
        // browser rendering it at all, even same-origin, so this route needs
        // SAMEORIGIN — and nothing wider: `middleware.ts` sends this path a
        // CSP whose `frame-ancestors 'self'` is the modern control, and both
        // say the same thing.
        source: "/drawio/(.*)",
        headers: [{ key: "X-Frame-Options", value: "SAMEORIGIN" }],
      },
      {
        // CORE #320: a delivery-portal URL carries a 30-day bearer token in
        // its path, so no response under it may let the browser send that URL
        // onward in `Referer`. `lib/portal-route.ts` sets this on every
        // response it builds; this rule also covers what Next.js answers
        // itself (405 for another method, 404 for an unmatched sub-path, a
        // framework error page). Kept AFTER the blanket rule above: when two
        // rules set the same key, Next.js applies the later one.
        source: "/api/portal/:path*",
        headers: [{ key: "Referrer-Policy", value: "no-referrer" }],
      },
    ];
  },
};

export default nextConfig;
