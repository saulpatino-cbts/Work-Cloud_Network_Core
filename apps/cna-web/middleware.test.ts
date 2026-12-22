import { NextRequest } from "next/server";
import { describe, expect, it } from "vitest";

import { config, middleware } from "./middleware";

const TOKEN = "v1.AAAAAAAAAAAAAAAAAAAA.BBBBBBBBBBBBBBBBBBBB";

const run = (path: string, init?: { method?: string }) =>
  middleware(new NextRequest(`http://localhost${path}`, init));

describe("portal trailing-slash redirect (CORE #320)", () => {
  it.each([
    [`/api/portal/${TOKEN}/`, `/api/portal/${TOKEN}`],
    [`/api/portal/${TOKEN}/d/report.html/`, `/api/portal/${TOKEN}/d/report.html`],
    [`/api/portal/`, `/api/portal`],
    [`/API/Portal/${TOKEN}/`, `/API/Portal/${TOKEN}`],
    // Escaped forms decode to a portal path; next.config.ts leaves them here.
    [`/api/porta%6C/${TOKEN}/`, `/api/porta%6C/${TOKEN}`],
    [`/api%2Fportal%2F${TOKEN}/`, `/api%2Fportal%2F${TOKEN}`],
    [`/%61pi/portal/${TOKEN}/`, `/%61pi/portal/${TOKEN}`],
    [`/api%2FPorTal/${TOKEN}/`, `/api%2FPorTal/${TOKEN}`],
  ])("answers %s with a no-referrer 308 to %s", (path, target) => {
    const response = run(`${path}?x=1`);

    expect(response.status).toBe(308);
    expect(response.headers.get("referrer-policy")).toBe("no-referrer");
    const location = new URL(response.headers.get("location") ?? "");
    expect(location.pathname).toBe(target);
    expect(location.search).toBe("?x=1");
  });

  it("redirects whatever the method, as Next.js's built-in redirect did", () => {
    for (const method of ["POST", "PUT", "OPTIONS", "HEAD"]) {
      const response = run(`/api/portal/${TOKEN}/`, { method });
      expect(response.status).toBe(308);
      expect(response.headers.get("referrer-policy")).toBe("no-referrer");
    }
  });

  it("passes every other portal request on with no-referrer, and nothing for pages", () => {
    for (const path of [
      `/api/portal/${TOKEN}`, `/api/portal/${TOKEN}/d/report.html`, "/api/portal",
      `/api/porta%6C/${TOKEN}`, `/api/portal%2F${TOKEN}`, `/api/%50ortal/${TOKEN}`,
    ]) {
      const response = run(path);

      expect(response.headers.get("x-middleware-next")).toBe("1");
      expect(response.headers.get("referrer-policy")).toBe("no-referrer");
      expect(response.headers.get("location")).toBeNull();
      expect(response.headers.get("content-security-policy")).toBeNull();
    }
  });

  it("keeps the plain trailing-slash redirect for a non-portal escaped path", () => {
    // next.config.ts hands every path with a `%` in its first two segments to
    // the middleware, so the middleware must redirect the non-portal ones too.
    for (const [path, target] of [["/a%20b/", "/a%20b"], ["/a/b%20c/", "/a/b%20c"]]) {
      const response = run(path);
      expect(response.status).toBe(308);
      expect(new URL(response.headers.get("location") ?? "").pathname).toBe(target);
      expect(response.headers.get("referrer-policy")).toBeNull();
    }
  });

  it("is reached for portal paths although the app-wide matcher excludes /api", async () => {
    // Compiled and matched the way Next.js does: case-sensitively, on the raw
    // path and then on the decoded one (router-utils/resolve-routes.js).
    // `/api/portal/(.*)` failed `/api/portal/` in a built server, and a
    // lowercase `/api/portal/:path*` missed `/api/%50ortal/<token>`.
    const { getMiddlewareMatchers } = (await import(
      "next/dist/build/analysis/get-page-static-info"
    )) as unknown as { getMiddlewareMatchers: (m: unknown, c: object) => unknown };
    const { getMiddlewareRouteMatcher } = await import(
      "next/dist/shared/lib/router/utils/middleware-route-matcher"
    );
    const matcher = getMiddlewareRouteMatcher(
      getMiddlewareMatchers(config.matcher, {}) as Parameters<typeof getMiddlewareRouteMatcher>[0],
    );
    const request = new Request("http://localhost/") as unknown as Parameters<typeof matcher>[1];
    const matches = (path: string) => {
      if (matcher(path, request, {})) return true;
      try {
        return matcher(decodeURIComponent(path), request, {});
      } catch {
        return false;
      }
    };

    for (const path of [
      "/api/portal/", "/api/portal", `/api/portal/${TOKEN}`, `/api/portal/${TOKEN}/`,
      `/api/portal/${TOKEN}/d/a.html/`, "/API/PORTAL/", `/api/Portal/${TOKEN}/`,
      `/%61pi/portal/${TOKEN}/`, `/api/porta%6C/${TOKEN}/`, `/api/%50ortal/${TOKEN}`,
      `/api%2FPorTal/${TOKEN}/`,
    ]) {
      expect(matches(path), path).toBe(true);
    }
    expect(matches("/api/health")).toBe(false);
    expect(matches("/api/portalx/a")).toBe(false);
  });
});
