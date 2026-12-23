// In-memory rate-limit store — TESTS ONLY (CORE #314).
//
// This is the per-process sliding-log limiter that `./rate-limit` used before
// board CORE #314 moved the counter into PostgreSQL, kept unchanged in
// behaviour so the limiter's behavioural tests can run without a database.
// Production never installs it: a per-process counter multiplies every budget
// by the web replica count, which is the defect #314 fixed.
//
// Bounding and partitioning (CORE T-712) — the same rules the shared store
// keeps, see the header of `./rate-limit`:
//
//  1. Entries are swept once their own window has elapsed, and each namespace
//     is capped at MAX_RATE_LIMIT_KEYS.
//  2. Each action name gets its own map with its own cap; a `reserved` key is
//     exempt from the cap.
//  3. At the cap a new key is refused, never a live one evicted, and the sweep
//     is driven by each entry's OWN window, never the caller's.

import type { RateLimitStore } from "./rate-limit";
import { MAX_RATE_LIMIT_KEYS } from "./rate-limit";

interface Entry {
  /** Attempt times inside the current window. */
  timestamps: number[];
  /** When this entry may be swept — derived from its own windowMs. */
  expiresAt: number;
  /** Whether a "this key is now limited" notice has already been taken. */
  noticed: boolean;
}

interface Namespace {
  entries: Map<string, Map<number, Entry>>;
  lastSweepAt: number;
}

/** Minimum gap between sweeps of one namespace, so a full map cannot be walked per request. */
const MIN_SWEEP_INTERVAL_MS = 1_000;

/**
 * True when `timestamp` is outside `windowMs` of `now`. A timestamp in the
 * future — which a backwards clock step produces — counts as expired rather
 * than as immortal, so an NTP correction cannot pin an entry forever.
 */
function isExpired(now: number, timestamp: number, windowMs: number): boolean {
  const elapsed = now - timestamp;
  return elapsed < 0 || elapsed >= windowMs;
}

/** Drops every entry in this namespace whose own window has fully elapsed. */
function sweep(namespace: Namespace, now: number): void {
  for (const [key, windows] of namespace.entries) {
    for (const [windowMs, entry] of windows) {
      const newest = entry.timestamps[entry.timestamps.length - 1];
      // Expired, empty, or stamped in the future by a backwards clock step —
      // the last would otherwise hold a cap slot that can never be reclaimed.
      if (entry.timestamps.length === 0 || now >= entry.expiresAt || newest > now) {
        windows.delete(windowMs);
      }
    }
    if (windows.size === 0) namespace.entries.delete(key);
  }
  namespace.lastSweepAt = now;
}

function countBuckets(namespace: Namespace): number {
  let count = 0;
  for (const windows of namespace.entries.values()) count += windows.size;
  return count;
}

/** A fresh, empty, process-local store. Each call returns independent state. */
export function createMemoryRateLimitStore(): RateLimitStore {
  const namespaces = new Map<string, Namespace>();

  function namespaceOf(actionName: string): Namespace {
    let namespace = namespaces.get(actionName);
    if (!namespace) {
      namespace = { entries: new Map(), lastSweepAt: 0 };
      namespaces.set(actionName, namespace);
    }
    return namespace;
  }

  return {
    async check(actionName, key, limit, windowMs, reserved) {
      const namespace = namespaceOf(actionName);
      const now = Date.now();
      const keyWindows = namespace.entries.get(key);
      const existing = keyWindows?.get(windowMs);

      // Filter out timestamps outside the window
      const activeTimestamps = existing
        ? existing.timestamps.filter((t) => !isExpired(now, t, windowMs))
        : [];

      if (activeTimestamps.length >= limit) {
        return false;
      }

      if (!existing && !reserved && countBuckets(namespace) >= MAX_RATE_LIMIT_KEYS) {
        if (now - namespace.lastSweepAt >= MIN_SWEEP_INTERVAL_MS) sweep(namespace, now);
        // Still full after a sweep: refuse rather than make room.
        if (countBuckets(namespace) >= MAX_RATE_LIMIT_KEYS) return false;
      }

      activeTimestamps.push(now);
      const windows = keyWindows ?? new Map<number, Entry>();
      windows.set(windowMs, {
        timestamps: activeTimestamps,
        expiresAt: now + windowMs,
        noticed: existing?.noticed ?? false,
      });
      namespace.entries.set(key, windows);
      return true;
    },

    async consumeNotice(actionName, key, windowMs) {
      const entry = namespaces.get(actionName)?.entries.get(key)?.get(windowMs);
      if (!entry || entry.noticed) return false;
      entry.noticed = true;
      return true;
    },

    async reset(actionName, key) {
      namespaces.get(actionName)?.entries.delete(key);
    },
  };
}
