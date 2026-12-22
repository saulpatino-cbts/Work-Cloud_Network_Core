import { afterEach, describe, expect, it, vi } from "vitest";

import { onRequestError } from "./instrumentation";
import { REDACTED_PORTAL_PATH } from "./lib/log-redaction";

/**
 * CORE #320: `onRequestError` is the one place this application writes an
 * inbound request path to the container log. A delivery-portal path carries a
 * 30-day bearer token, so an error that escapes a portal route must not copy
 * it into CloudWatch / Log Analytics — not through the path, nor through an
 * error message or stack that quotes it.
 */

const TOKEN =
  "v1.eyJqdGkiOiJ0b2sxIiwiZW5nIjoiZW5nLWEiLCJleHAiOjE5OTk5OTk5OTl9.c2lnbmF0dXJlLWJ5dGVzLWhlcmUtMzItYnl0ZXM";

afterEach(() => { vi.restoreAllMocks(); });

function logged(): Record<string, unknown> {
  const spy = console.error as unknown as { mock: { calls: unknown[][] } };
  expect(spy.mock.calls).toHaveLength(1);
  return JSON.parse(String(spy.mock.calls[0][0])) as Record<string, unknown>;
}

describe("onRequestError — portal token redaction", () => {
  it.each([
    [`/api/portal/${TOKEN}`, "/api/portal/[token]"],
    [`/api/portal/${TOKEN}/d/report.html`, "/api/portal/[token]/d/[name]"],
  ])("never writes the token for %s", async (path, route) => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const error = new Error(`handler failed for ${path} with token ${TOKEN}`);
    await onRequestError(
      error,
      { path, method: "GET", headers: { referer: `https://cna.example${path}` } },
      { routerKind: "App Router", routePath: route, routeType: "route" },
    );
    const line = logged();
    expect(String(line.path).startsWith(REDACTED_PORTAL_PATH)).toBe(true);
    expect(line.route).toBe(route);
    const raw = JSON.stringify(line);
    expect(raw).not.toContain(TOKEN);
    expect(raw).not.toContain(TOKEN.split(".")[1]);
    expect(raw).not.toContain(TOKEN.split(".")[2]);
  });

  it("still logs an ordinary path as it was", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    await onRequestError(
      new Error("boom"),
      { path: "/dashboard?tab=1", method: "GET", headers: {} },
      { routerKind: "App Router", routePath: "/dashboard", routeType: "render" },
    );
    expect(logged()).toMatchObject({ path: "/dashboard?tab=1", message: "boom" });
  });
});
