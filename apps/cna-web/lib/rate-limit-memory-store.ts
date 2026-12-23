// Test double for `RateLimitStore`: the same semantics as the PostgreSQL
// statements in lib/rate-limit.ts, held in one Map. Never used at runtime —
// the production limiter is bound to `createPostgresRateLimitStore`. Two
// limiters created over ONE instance of this store model two web replicas
// sharing one database.
import {
  MAX_RATE_LIMIT_RESERVED_KEYS,
  RATE_LIMIT_CLEANUP_BATCH_SIZE,
  type RateLimitIncrement,
  type RateLimitStore,
} from "./rate-limit";

interface Row {
  action: string;
  keyHash: string;
  attempts: number[];
  noticed: boolean;
  expiresAt: number;
}

export function createMemoryRateLimitStore(clock: () => number = Date.now): RateLimitStore {
  const rows = new Map<string, Row>();
  const idOf = (r: { action: string; keyHash: string }, windowMs: number) => JSON.stringify([r.action, r.keyHash, windowMs]);

  function deleteExpired(batchSize: number, action?: string): number {
    const now = clock();
    let deleted = 0;
    for (const [id, row] of rows) {
      if (deleted >= batchSize) break;
      if (row.expiresAt <= now && (action === undefined || row.action === action)) {
        rows.delete(id);
        deleted++;
      }
    }
    return deleted;
  }

  return {
    async increment({ action, keyHash, windowMs, limit, reserved, maxKeys }: RateLimitIncrement) {
      const now = clock();
      const id = idOf({ action, keyHash }, windowMs);
      const existing = rows.get(id);
      const activeAttempts = existing
        ? existing.attempts.filter((timestamp) => timestamp <= now && now - timestamp < windowMs)
        : [];
      if (existing) {
        if (activeAttempts.length >= limit) return activeAttempts.length + 1;
        const attempts = [...activeAttempts, now];
        rows.set(id, {
          ...existing,
          attempts,
          noticed: activeAttempts.length === 0 ? false : existing.noticed,
          expiresAt: now + windowMs,
        });
        return attempts.length;
      }
      deleteExpired(RATE_LIMIT_CLEANUP_BATCH_SIZE, action);
      let actionRows = 0;
      for (const row of rows.values()) if (row.action === action) actionRows++;
      const maxRows = maxKeys + (reserved ? MAX_RATE_LIMIT_RESERVED_KEYS : 0);
      if (actionRows >= maxRows) return null;
      rows.set(id, { action, keyHash, attempts: [now], noticed: false, expiresAt: now + windowMs });
      return 1;
    },

    async consumeNotice(action, keyHash) {
      const now = clock();
      let updated = false;
      for (const row of rows.values()) {
        if (row.action === action && row.keyHash === keyHash && !row.noticed && row.expiresAt > now) {
          row.noticed = true;
          updated = true;
        }
      }
      return updated;
    },

    async reset(action, keyHash) {
      for (const [id, row] of rows) {
        if (row.action === action && row.keyHash === keyHash) rows.delete(id);
      }
    },

    async deleteExpired(batchSize) {
      return deleteExpired(batchSize);
    },
  };
}
