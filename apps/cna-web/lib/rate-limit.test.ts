import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  MAX_RATE_LIMIT_KEYS,
  checkRateLimit,
  consumeRateLimitNotice,
  resetRateLimit,
  setRateLimitStoreForTesting,
} from "./rate-limit";
import { createMemoryRateLimitStore } from "./rate-limit-memory";

describe("checkRateLimit", () => {
  beforeEach(() => {
    setRateLimitStoreForTesting(createMemoryRateLimitStore());
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-09-23T00:00:00Z"));
  });
  afterEach(() => {
    setRateLimitStoreForTesting(null);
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

  it("keeps a user's budget separate for each action window", async () => {
    const user = `u-${Math.random()}`;
    expect(await checkRateLimit(user, "act", 1, 60_000)).toBe(true);
    expect(await checkRateLimit(user, "act", 1, 300_000)).toBe(true);
    expect(await checkRateLimit(user, "act", 1, 60_000)).toBe(false);
  });

  it("refuses requests when the shared store fails without logging keys or error messages", async () => {
    const check = vi.fn().mockRejectedValue(new Error("private database detail"));
    const logger = vi.spyOn(console, "error").mockImplementation(() => {});
    setRateLimitStoreForTesting({ ...createMemoryRateLimitStore(), check });
    try {
      expect(await checkRateLimit("private caller key", "act")).toBe(false);
      expect(await checkRateLimit("private caller key", "act")).toBe(false);
      expect(logger).toHaveBeenCalledExactlyOnceWith(
        "[rate-limit] shared store unavailable; refusing",
        { action: "act", error: "Error" }
      );
    } finally {
      logger.mockRestore();
    }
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

  it("confines a key flood to its own action, leaving other actions untouched", async () => {
    // The break-glass login is keyed by client address; the server actions in
    // app/(dashboard)/engagements are keyed by authenticated user id. Address
    // churn on one must not deny the other.
    const flooded = `flood-ns-${Math.random()}`;
    const other = `other-ns-${Math.random()}`;
    for (let i = 0; i < MAX_RATE_LIMIT_KEYS + 100; i++) {
      await checkRateLimit(`k-${i}`, flooded);
    }
    expect(await checkRateLimit(`new-${Math.random()}`, flooded)).toBe(false);
    // A user who has made no requests at all is still served.
    expect(await checkRateLimit(`user-${Math.random()}`, other)).toBe(true);
  });

  it("never denies a reserved key at the cap", async () => {
    // The fail-closed break-glass buckets are fixed constants. Refusing them
    // because an attacker filled the map would remove the emergency path.
    const action = `flood-reserved-${Math.random()}`;
    for (let i = 0; i < MAX_RATE_LIMIT_KEYS + 100; i++) {
      await checkRateLimit(`k-${i}`, action);
    }
    expect(await checkRateLimit(`unreserved-${Math.random()}`, action)).toBe(false);
    expect(await checkRateLimit("edge-absent", action, 3, 3_600_000, { reserved: true })).toBe(
      true
    );
  });

  it("sweeps each entry against its own window, not the caller's", async () => {
    // Otherwise a 60-second caller could clear an exhausted 1-hour
    // break-glass bucket on demand — eviction through the back door.
    const action = `mixed-window-${Math.random()}`;
    const longKey = `long-${Math.random()}`;
    for (let i = 0; i < 3; i++) {
      await checkRateLimit(longKey, action, 3, 3_600_000);
    }
    expect(await checkRateLimit(longKey, action, 3, 3_600_000)).toBe(false);

    // Force sweeps from short-window callers, well past 60s but inside the hour.
    vi.advanceTimersByTime(120_000);
    for (let i = 0; i < MAX_RATE_LIMIT_KEYS + 100; i++) {
      await checkRateLimit(`short-${i}`, action, 5, 60_000);
    }
    // The long-window bucket is still exhausted.
    expect(await checkRateLimit(longKey, action, 3, 3_600_000)).toBe(false);
  });

  it("consumeRateLimitNotice fires once per key per window", async () => {
    const action = `notice-${Math.random()}`;
    const key = `k-${Math.random()}`;
    expect(await consumeRateLimitNotice(key, action)).toBe(false); // no entry yet
    await checkRateLimit(key, action);
    expect(await consumeRateLimitNotice(key, action)).toBe(true);
    expect(await consumeRateLimitNotice(key, action)).toBe(false);
    expect(await checkRateLimit(key, action, 1, 120_000)).toBe(true);
    expect(await consumeRateLimitNotice(key, action, 120_000)).toBe(true);
    expect(await consumeRateLimitNotice(key, `${action}-elsewhere`)).toBe(false);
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
