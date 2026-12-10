import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { MAX_RATE_LIMIT_KEYS, checkRateLimit, resetRateLimit } from "./rate-limit";

describe("checkRateLimit", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-09-23T00:00:00Z"));
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("allows up to the limit then denies within the window", async () => {
    const user = `u-${Math.random()}`;
    for (let i = 0; i < 5; i++) {
      expect(await checkRateLimit(user, "startDiscovery")).toBe(true);
    }
    expect(await checkRateLimit(user, "startDiscovery")).toBe(false);
  });

  it("keys independently per action", async () => {
    const user = `u-${Math.random()}`;
    for (let i = 0; i < 5; i++) await checkRateLimit(user, "actionA");
    expect(await checkRateLimit(user, "actionA")).toBe(false);
    // A different action for the same user still has its own budget.
    expect(await checkRateLimit(user, "actionB")).toBe(true);
  });

  it("keys independently per user", async () => {
    const a = `a-${Math.random()}`;
    const b = `b-${Math.random()}`;
    for (let i = 0; i < 5; i++) await checkRateLimit(a, "act");
    expect(await checkRateLimit(a, "act")).toBe(false);
    expect(await checkRateLimit(b, "act")).toBe(true);
  });

  it("resets after the window elapses", async () => {
    const user = `u-${Math.random()}`;
    for (let i = 0; i < 5; i++) await checkRateLimit(user, "act");
    expect(await checkRateLimit(user, "act")).toBe(false);
    // Advance past the default 60s window.
    vi.advanceTimersByTime(60_001);
    expect(await checkRateLimit(user, "act")).toBe(true);
  });

  it("honours a custom limit", async () => {
    const user = `u-${Math.random()}`;
    expect(await checkRateLimit(user, "act", 2)).toBe(true);
    expect(await checkRateLimit(user, "act", 2)).toBe(true);
    expect(await checkRateLimit(user, "act", 2)).toBe(false);
  });

  it("keeps the action separate from the key even when the key contains colons", async () => {
    // The break-glass login keys on IP, and an IPv6 key is full of colons.
    const a = "2001:db8:0:1::/64";
    for (let i = 0; i < 5; i++) await checkRateLimit(a, "x");
    expect(await checkRateLimit(a, "x")).toBe(false);
    expect(await checkRateLimit("2001:db8:0:1:", "/64:x")).toBe(true);
  });

  it("releases a key once its window has fully elapsed", async () => {
    // Without this the Map grows forever, which is remote memory exhaustion
    // on an endpoint keyed by an attacker-influenced client address.
    const user = `evict-${Math.random()}`;
    await checkRateLimit(user, "act");
    vi.advanceTimersByTime(60_001);
    // A sweep is triggered by pressure, not by time, so prove the entry is
    // reclaimable rather than that it is already gone: the budget is whole.
    for (let i = 0; i < 5; i++) {
      expect(await checkRateLimit(user, "act")).toBe(true);
    }
    expect(await checkRateLimit(user, "act")).toBe(false);
  });

  it("stays bounded under key churn and denies rather than evicting at the cap", async () => {
    const action = `flood-${Math.random()}`;
    // Fill well past the cap with distinct keys inside one window.
    let denied = 0;
    for (let i = 0; i < MAX_RATE_LIMIT_KEYS + 500; i++) {
      if (!(await checkRateLimit(`flood-${i}`, action))) denied++;
    }
    // Some requests were refused: the map did not grow without limit, and it
    // did not make room by evicting live buckets (which would be the bypass).
    expect(denied).toBeGreaterThan(0);

    // Once the window passes, the sweep reclaims everything and service resumes.
    vi.advanceTimersByTime(60_001);
    expect(await checkRateLimit(`after-${Math.random()}`, action)).toBe(true);
  });

  it("resetRateLimit clears only that key and action", async () => {
    const user = `r-${Math.random()}`;
    for (let i = 0; i < 5; i++) await checkRateLimit(user, "act");
    expect(await checkRateLimit(user, "act")).toBe(false);

    await resetRateLimit(user, "other");
    expect(await checkRateLimit(user, "act")).toBe(false);

    await resetRateLimit(user, "act");
    expect(await checkRateLimit(user, "act")).toBe(true);
  });
});
