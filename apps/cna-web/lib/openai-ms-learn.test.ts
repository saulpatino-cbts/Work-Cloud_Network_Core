import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/ai-engine", () => ({ generateAiCompletion: vi.fn() }));

import { fetchMsLearnContext } from "./openai";

// CORE #179: only fixed per-category keyword queries reach Microsoft Learn;
// a category without a mapped query may be customer-derived and is dropped.

describe("fetchMsLearnContext egress", () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    fetchMock.mockReset();
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ results: [] }), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  function requestedUrls(): string[] {
    return fetchMock.mock.calls.map(([url]) => String(url));
  }

  it("never sends an unknown or customer-text category", async () => {
    await fetchMsLearnContext(["Contoso Payroll VNet 10.20.0.0/16", "contoso-prod-sub", "Network Security"]);

    const urls = requestedUrls();
    expect(urls).toHaveLength(1);
    for (const url of urls) {
      const decoded = decodeURIComponent(url).toLowerCase();
      expect(decoded).not.toContain("contoso");
      expect(decoded).not.toContain("10.20.0.0");
      expect(decoded).not.toContain("payroll");
    }
    expect(new URL(urls[0]).searchParams.get("search")).toBe("azure network security firewall best practices");
  });

  it("makes no request when no category has a fixed query", async () => {
    expect(await fetchMsLearnContext(["Contoso custom category", "toString", "__proto__"])).toBe("");
    expect(fetchMock).not.toHaveBeenCalled();
  });
});