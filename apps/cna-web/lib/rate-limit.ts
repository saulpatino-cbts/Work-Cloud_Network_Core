// Appliance-wide rate limiter for Server Actions and route handlers.
//
// Shared, atomic, fail closed (CORE #314)
// ----------------------------------------
// Counters used to live in a Map inside each Node process, so every declared
// limit was granted once per web replica: with N replicas a caller had N
// budgets. They now live in PostgreSQL, which every replica already shares,
// in `RateLimitCounter` — one row per (action, hashed key, window length).
// Transactions serialize requests for the same key/window, so two replicas
// cannot both spend the last attempt.
//
//  - Rolling windows based on database-clock timestamps. Only allowed attempts
//    are recorded, and replica clock skew cannot split one budget or move its
//    expiry.
//  - Fail closed. Any store error, timeout or unexpected result denies the
//    request. Only the error NAME is logged: a Prisma error renders the query
//    and its parameters.
//  - The key is stored as a SHA-256, so client addresses (break-glass login)
//    and portal token ids are never written in clear.
//
// Bounding and partitioning (CORE T-712), kept from the in-memory version
// ----------------------------------------------------------------------
// Some keys are influenced by an unauthenticated caller (the break-glass
// login keys on client address). So:
//
//  1. Each action holds at most `MAX_RATE_LIMIT_KEYS` ordinary key/window
//     rows, plus two slots for the fixed break-glass fallback keys. New keys
//     and expired-key renewals are serialized by action so concurrent
//     admissions cannot race past the cap. A new key is refused rather than an
//     old one evicted, which would let a caller churn keys to clear its own
//     exhausted bucket. The cap is per action, so churn on one feature cannot
//     deny another.
//  2. Expired rows are deleted against their OWN window, in bounded batches.
//     Admission prunes one bounded batch for its action before checking the
//     cap; a periodic cleanup removes expired rows elsewhere in the table.
//     Cleanup never decides a request and its failure never fails one.
import { createHash } from "node:crypto";

/** Most key/window counter rows one action may hold, excluding reserved slots. */
export const MAX_RATE_LIMIT_KEYS = 10_000;

/** Fixed edge-fallback keys that must remain reachable at the ordinary cap. */
export const MAX_RATE_LIMIT_RESERVED_KEYS = 2;

/** Bound on the transaction that admits a new key. */
export const RATE_LIMIT_COUNTER_TRANSACTION_TIMEOUT_MS = 30_000;

/** Default budget for callers that pass no limit. */
export const DEFAULT_RATE_LIMIT = 5;
/** Default window for callers that pass no window. */
export const DEFAULT_RATE_LIMIT_WINDOW_MS = 60_000;

/** Least time between two expired-row cleanups started by one process. */
export const RATE_LIMIT_CLEANUP_INTERVAL_MS = 60_000;
/** Rows one cleanup statement deletes at most. */
export const RATE_LIMIT_CLEANUP_BATCH_SIZE = 5_000;
/** Statements one cleanup runs at most, so it can never run unbounded. */
export const RATE_LIMIT_CLEANUP_MAX_BATCHES = 10;

/** Options for callers that need more than the default behaviour. */
export interface RateLimitOptions {
  /**
   * Marks one of the fixed edge-fallback keys the code supplies, never a value
   * derived from a request. Reserved keys can use the two slots above the
   * ordinary cap; never set this for attacker-influenced keys.
   */
  reserved?: boolean;
}

/** One increment request against the shared store. */
export interface RateLimitIncrement {
  action: string;
  keyHash: string;
  /** Rolling window length, in milliseconds. */
  windowMs: number;
  /** Maximum allowed attempts in the rolling window. */
  limit: number;
  reserved: boolean;
  maxKeys: number;
}

/**
 * The shared counter. Every method is one atomic store operation; the
 * production implementation is `createPostgresRateLimitStore`.
 */
export interface RateLimitStore {
  /**
   * Records an allowed attempt and returns its ordinal in the rolling window.
   * Returns limit + 1 when the rolling budget is spent, or null when a new
   * key/window row is refused because the action has reached its cap.
   */
  increment(request: RateLimitIncrement): Promise<number | null>;
  /** Marks every live window of the key noticed; true when one was not already. */
  consumeNotice(action: string, keyHash: string): Promise<boolean>;
  /** Drops every window of the key for the action. */
  reset(action: string, keyHash: string): Promise<void>;
  /** Deletes at most `batchSize` expired rows; returns how many it deleted. */
  deleteExpired(batchSize: number): Promise<number>;
}

/** The limiter's public surface; `createRateLimiter` binds it to a store. */
export interface RateLimiter {
  check(
    key: string,
    actionName: string,
    limit?: number,
    windowMs?: number,
    options?: RateLimitOptions,
  ): Promise<boolean>;
  consumeNotice(key: string, actionName: string): Promise<boolean>;
  reset(key: string, actionName: string): Promise<void>;
  /** Runs one bounded cleanup now; resolves with the rows deleted. */
  cleanupExpired(): Promise<number>;
}

/** SHA-256 of the limiter key: the only form of a key the store ever sees. */
export function hashRateLimitKey(key: string): string {
  return createHash("sha256").update(key, "utf8").digest("hex");
}

function errorName(error: unknown): string {
  return error instanceof Error ? error.name : "unknown error";
}

function isWholePositive(value: number): boolean {
  return Number.isSafeInteger(value) && value > 0;
}

/** Construction options; production uses the defaults. */
export interface RateLimiterOptions {
  /** Clock that paces cleanup only; windows always come from the store's clock. */
  clock?: () => number;
  /** Per-action key cap; defaults to `MAX_RATE_LIMIT_KEYS`. */
  maxKeys?: number;
}

export function createRateLimiter(
  store: RateLimitStore,
  { clock = Date.now, maxKeys = MAX_RATE_LIMIT_KEYS }: RateLimiterOptions = {},
): RateLimiter {
  let lastCleanupAt = Number.NEGATIVE_INFINITY;
  let cleanupRunning = false;

  async function cleanupExpired(): Promise<number> {
    let deleted = 0;
    for (let batch = 0; batch < RATE_LIMIT_CLEANUP_MAX_BATCHES; batch++) {
      const removed = await store.deleteExpired(RATE_LIMIT_CLEANUP_BATCH_SIZE);
      deleted += removed;
      if (removed < RATE_LIMIT_CLEANUP_BATCH_SIZE) break;
    }
    return deleted;
  }

  /** Starts a cleanup in the background when one is due. Never throws. */
  function maybeCleanup(): void {
    const now = clock();
    if (cleanupRunning || now - lastCleanupAt < RATE_LIMIT_CLEANUP_INTERVAL_MS) return;
    lastCleanupAt = now;
    cleanupRunning = true;
    cleanupExpired()
      .catch((error: unknown) => {
        console.error(`[rate-limit] cleanup failed: ${errorName(error)}`);
      })
      .finally(() => {
        cleanupRunning = false;
      });
  }

  return {
    async check(key, actionName, limit = DEFAULT_RATE_LIMIT, windowMs = DEFAULT_RATE_LIMIT_WINDOW_MS, options = {}) {
      // A malformed budget is a programming error; refuse rather than guess.
      if (!isWholePositive(limit) || !isWholePositive(windowMs) || !isWholePositive(maxKeys)) return false;
      let count: number | null;
      try {
        count = await store.increment({
          action: actionName,
          keyHash: hashRateLimitKey(key),
          windowMs,
          limit,
          reserved: options.reserved === true,
          maxKeys,
        });
      } catch (error) {
        // Fail closed: an unreachable store must not mean "unlimited".
        console.error(`[rate-limit] store unavailable, request denied: ${errorName(error)}`);
        return false;
      }
      maybeCleanup();
      return typeof count === "number" && Number.isFinite(count) && count >= 1 && count <= limit;
    },

    async consumeNotice(key, actionName) {
      try {
        return await store.consumeNotice(actionName, hashRateLimitKey(key));
      } catch (error) {
        console.error(`[rate-limit] notice lookup failed: ${errorName(error)}`);
        return false;
      }
    },

    async reset(key, actionName) {
      // A failed reset leaves the budget spent, which is the safe direction.
      try {
        await store.reset(actionName, hashRateLimitKey(key));
      } catch (error) {
        console.error(`[rate-limit] reset failed: ${errorName(error)}`);
      }
    },

    cleanupExpired,
  };
}

/** Operations available on both Prisma's client and interactive transaction client. */
export interface RateLimitSqlOperations {
  $queryRaw<T = unknown>(query: TemplateStringsArray, ...values: unknown[]): Promise<T>;
  $executeRaw(query: TemplateStringsArray, ...values: unknown[]): Promise<number>;
}

/** Structural subset of PrismaClient the store needs; keeps tests free of a real client. */
export interface RateLimitSql extends RateLimitSqlOperations {
  $transaction<T>(
    work: (transaction: RateLimitSqlOperations) => Promise<T>,
    options: { timeout: number },
  ): Promise<T>;
}

/**
 * The production store. Every statement is a tagged template, so each value
 * is a bound parameter, and every timestamp comes from the database clock.
 */
export function createPostgresRateLimitStore(getSql: () => Promise<RateLimitSql>): RateLimitStore {
  return {
    async increment({ action, keyHash, windowMs, limit, reserved, maxKeys }) {
      const sql = await getSql();
      return sql.$transaction(
        async (transaction) => {
          const lockKey = JSON.stringify([action, keyHash, windowMs]);
          await transaction.$queryRaw`
            SELECT pg_advisory_xact_lock(hashtextextended(${lockKey}, 0))`;

          const state = await transaction.$queryRaw<
            Array<{ nowMs: bigint | number | string; attempts: bigint[] | string[] | null }>
          >`
            WITH clock AS (
              SELECT floor(extract(epoch FROM clock_timestamp()) * 1000)::bigint AS "nowMs"
            )
            SELECT clock."nowMs", counter."attempts"
              FROM clock
              LEFT JOIN "RateLimitCounter" AS counter
                ON counter."action" = ${action}
               AND counter."keyHash" = ${keyHash}
               AND counter."windowMs" = ${windowMs}::int`;
          if (state.length !== 1) throw new Error("Invalid rate-limit counter state");

          let nowMs = Number(state[0].nowMs);
          if (!Number.isSafeInteger(nowMs)) throw new Error("Invalid rate-limit database clock");
          let storedAttempts = state[0].attempts;
          if (storedAttempts !== null && !Array.isArray(storedAttempts)) {
            throw new Error("Invalid rate-limit attempt history");
          }
          let timestamps = (storedAttempts ?? []).map(Number);
          if (timestamps.some((timestamp) => !Number.isSafeInteger(timestamp))) {
            throw new Error("Invalid rate-limit attempt history");
          }
          let activeAttempts = timestamps.filter(
            (timestamp) => timestamp <= nowMs && nowMs - timestamp < windowMs,
          );
          if (activeAttempts.length >= limit) return activeAttempts.length + 1;

          if (storedAttempts === null || activeAttempts.length === 0) {
            // Serialize new keys and renewals whose expired row may be pruned
            // while this transaction is waiting for the action lock.
            await transaction.$queryRaw`
              SELECT pg_advisory_xact_lock(hashtextextended(${action}, 0))`;
            await transaction.$executeRaw`
              DELETE FROM "RateLimitCounter"
               WHERE ctid = ANY(ARRAY(
                 SELECT ctid FROM "RateLimitCounter"
                  WHERE "action" = ${action}
                    AND "expiresAt" <= floor(extract(epoch FROM clock_timestamp()) * 1000)::bigint
                  LIMIT ${RATE_LIMIT_CLEANUP_BATCH_SIZE}::int
               ))`;

            const admissionState = await transaction.$queryRaw<
              Array<{ nowMs: bigint | number | string; attempts: bigint[] | string[] | null }>
            >`
              WITH clock AS (
                SELECT floor(extract(epoch FROM clock_timestamp()) * 1000)::bigint AS "nowMs"
              )
              SELECT clock."nowMs", counter."attempts"
                FROM clock
                LEFT JOIN "RateLimitCounter" AS counter
                  ON counter."action" = ${action}
                 AND counter."keyHash" = ${keyHash}
                 AND counter."windowMs" = ${windowMs}::int`;
            if (admissionState.length !== 1) throw new Error("Invalid rate-limit counter state");
            nowMs = Number(admissionState[0].nowMs);
            if (!Number.isSafeInteger(nowMs)) throw new Error("Invalid rate-limit database clock");
            storedAttempts = admissionState[0].attempts;
            if (storedAttempts !== null && !Array.isArray(storedAttempts)) {
              throw new Error("Invalid rate-limit attempt history");
            }
            timestamps = (storedAttempts ?? []).map(Number);
            if (timestamps.some((timestamp) => !Number.isSafeInteger(timestamp))) {
              throw new Error("Invalid rate-limit attempt history");
            }
            activeAttempts = timestamps.filter(
              (timestamp) => timestamp <= nowMs && nowMs - timestamp < windowMs,
            );
            if (activeAttempts.length >= limit) return activeAttempts.length + 1;

            if (storedAttempts === null) {
              const maxRows = maxKeys + (reserved ? MAX_RATE_LIMIT_RESERVED_KEYS : 0);
              const rows = await transaction.$queryRaw<Array<{ count: bigint | number | string }>>`
                SELECT count(*) AS "count" FROM (
                  SELECT 1 FROM "RateLimitCounter"
                   WHERE "action" = ${action}
                   LIMIT ${maxRows}::int
                ) AS capped`;
              if (rows.length !== 1 || !Number.isSafeInteger(Number(rows[0]?.count))) {
                throw new Error("Invalid rate-limit key count");
              }
              if (Number(rows[0]?.count) >= maxRows) return null;
            }

            const admissionClock = await transaction.$queryRaw<
              Array<{ nowMs: bigint | number | string }>
            >`
              SELECT floor(extract(epoch FROM clock_timestamp()) * 1000)::bigint AS "nowMs"`;
            if (admissionClock.length !== 1) throw new Error("Invalid rate-limit database clock");
            nowMs = Number(admissionClock[0].nowMs);
            if (!Number.isSafeInteger(nowMs)) throw new Error("Invalid rate-limit database clock");
          }

          const nextAttempts = [...activeAttempts, nowMs];
          const encodedAttempts = JSON.stringify(nextAttempts.map(String));
          const inserted = await transaction.$queryRaw<Array<{ count: number }>>`
            INSERT INTO "RateLimitCounter" ("action", "keyHash", "windowMs", "attempts", "expiresAt")
            VALUES (
              ${action},
              ${keyHash},
              ${windowMs}::int,
              ARRAY(
                SELECT item.value::bigint
                  FROM jsonb_array_elements_text(${encodedAttempts}::jsonb) AS item(value)
              ),
              ${nowMs + windowMs}::bigint
            )
            ON CONFLICT ("action", "keyHash", "windowMs")
            DO UPDATE SET
              "attempts" = EXCLUDED."attempts",
              "expiresAt" = EXCLUDED."expiresAt",
              "noticed" = CASE
                WHEN cardinality(EXCLUDED."attempts") = 1 THEN false
                ELSE "RateLimitCounter"."noticed"
              END
            RETURNING cardinality("attempts") AS "count"`;
          if (inserted.length !== 1) throw new Error("Rate-limit counter was not recorded");
          return Number(inserted[0].count);
        },
        { timeout: RATE_LIMIT_COUNTER_TRANSACTION_TIMEOUT_MS },
      );
    },

    async consumeNotice(action, keyHash) {
      const sql = await getSql();
      const updated = await sql.$executeRaw`
        UPDATE "RateLimitCounter"
           SET "noticed" = true
         WHERE "action" = ${action}
           AND "keyHash" = ${keyHash}
           AND "noticed" = false
           AND "expiresAt" > floor(extract(epoch FROM clock_timestamp()) * 1000)::bigint`;
      return updated > 0;
    },

    async reset(action, keyHash) {
      const sql = await getSql();
      await sql.$executeRaw`
        DELETE FROM "RateLimitCounter" WHERE "action" = ${action} AND "keyHash" = ${keyHash}`;
    },

    async deleteExpired(batchSize) {
      const sql = await getSql();
      return sql.$executeRaw`
        DELETE FROM "RateLimitCounter"
         WHERE ctid = ANY(ARRAY(
           SELECT ctid FROM "RateLimitCounter"
            WHERE "expiresAt" <= floor(extract(epoch FROM clock_timestamp()) * 1000)::bigint
            LIMIT ${batchSize}::int
         ))`;
    },
  };
}

// Imported lazily so that importing this module never constructs a Prisma
// client — test suites and edge bundles that only need the types stay light.
const defaultLimiter = createRateLimiter(
  createPostgresRateLimitStore(async () => (await import("@/lib/prisma")).prisma),
);

/**
 * Consumes one unit of the caller's budget for an action and returns whether
 * the request may proceed. Default: 5 requests per 60-second window. Denies
 * when the shared store is unavailable.
 */
export async function checkRateLimit(
  userId: string,
  actionName: string,
  limit: number = DEFAULT_RATE_LIMIT,
  windowMs: number = DEFAULT_RATE_LIMIT_WINDOW_MS,
  options: RateLimitOptions = {},
): Promise<boolean> {
  return defaultLimiter.check(userId, actionName, limit, windowMs, options);
}

/**
 * Returns true the first time it is called for a key that has a live window,
 * and false on every later call until a new window starts. Lets a caller log
 * "this key is now rate limited" once per key per window, appliance-wide,
 * instead of once per blocked request, which an attacker controls.
 */
export async function consumeRateLimitNotice(userId: string, actionName: string): Promise<boolean> {
  return defaultLimiter.consumeNotice(userId, actionName);
}

/**
 * Clears a caller's budget for an action. Used after a *successful*
 * break-glass login so that attempts a legitimate operator actually spent —
 * including a mistyped password — do not keep eating the emergency budget
 * (CORE T-712). An attacker who reaches this has already authenticated, so
 * the reset costs nothing.
 */
export async function resetRateLimit(userId: string, actionName: string): Promise<void> {
  return defaultLimiter.reset(userId, actionName);
}
