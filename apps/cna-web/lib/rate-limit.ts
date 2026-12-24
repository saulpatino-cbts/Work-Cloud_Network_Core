// Shared, fail-closed rate limiter for Server Actions and API routes (OWA-02).
//
// Shared counter (board CORE #314)
// --------------------------------
// The counter used to live in a per-process Map, so every budget here — BYO
// key probes, copilot chat, analysis, compliance, interactive reports,
// discovery, the break-glass login keyed by client address, the audit refusal
// budget — applied per web replica: with N replicas an attacker got N times
// the budget. The counter now lives in the appliance's PostgreSQL, table
//    "RateLimitBucket", one row per (action, key, window), and every replica decides
// against the same row:
//
//  - An INSERT ... ON CONFLICT DO UPDATE ... WHERE ... RETURNING both
//    decides and records the hit. Concurrent callers for
//    the same key serialize on the row lock, and under READ COMMITTED the
//    conflict WHERE is re-evaluated against the latest row version, so the
//    decision is atomic across replicas. The transaction bounds database wait
//    times and can reclaim an expired batch before retrying capped admission.
//  - ONE clock. Every timestamp is the database's `now()`; application clocks
//    are ignored, so replicas whose clocks disagree still share one window.
//  - Sliding log, exactly as before: the row holds the hit times inside the
//    window, so there is no fixed-window boundary where 2x the budget fits.
//  - FAIL CLOSED. If the store cannot be reached or errors, the check returns
//    false (refused), the notice returns false and a reset is swallowed. A
//    limiter that allowed on error would be removed by anyone able to make the
//    database slow. The failure is logged at most once per
//    RATE_LIMIT_STORE_ERROR_LOG_INTERVAL_MS per process, with the action name
//    and the error's class/code only — never the key (a client address or
//    user id) and never the error message (it can carry the connection URL).
//  - Key privacy. The row stores sha256(key), never the key: keys include
//    client addresses. The action name is a code constant and stored plain.
//
// Bounding and partitioning (CORE T-712), carried into the shared store
// ---------------------------------------------------------------------
// This was written for keys that are authenticated user ids — a small,
// trusted set. It is now also keyed by client address on the break-glass
// login, where an unauthenticated remote caller influences the key. Three
// consequences, all still handled:
//
//  1. Unbounded growth. Every address that ever reached the endpoint would
//     occupy a row forever. Each row carries its OWN expiresAt (its last
//     allowed hit plus its own window), rows past it are deleted in bounded
//    batches by a throttled background sweep, and each namespace is capped at
//    MAX_RATE_LIMIT_KEYS stored keys. The cap is a soft bound: it is checked
//     in the same statement as the insert, but two replicas inserting
//     distinct new keys at the same instant can each see room, so a namespace
//     can overshoot by the number of concurrent new-key inserts. It still
//     bounds growth, which is its job.
//  2. Cross-feature denial of service. The cap counts stored keys per action
//     name, so address churn on the login cannot fill the cap and refuse
//     every *authenticated* server action, or refuse the fail-closed bucket
//     that keeps break-glass reachable. A caller may mark a key `reserved` —
//     a key the code itself supplies, not one derived from a request — which
//     is exempt from the cap.
//  3. Eviction as a bypass. At the cap a new key is refused rather than a
//     live one evicted, because a caller able to churn keys could otherwise
//     evict their own exhausted bucket on demand. For the same reason expiry
//     is driven by each row's OWN window (its expiresAt), never the window of
//     whoever happened to trigger the sweep: a 60-second caller must not be
//     able to clear a 15-minute or 1-hour bucket.
//
// A statement waiting for a row lock can see hits newer than its own timestamp.
// Count them conservatively; never discard a hit simply because it looks newer.
//
// Tests install `createMemoryRateLimitStore()` from `./rate-limit-memory` with
// `setRateLimitStoreForTesting`; production always uses the PostgreSQL store.

import { createHash } from "node:crypto";

import { Prisma, PrismaClient } from "@prisma/client";

/** Most distinct stored keys one action may hold at once (a soft bound; see the header). */
export const MAX_RATE_LIMIT_KEYS = 10_000;

/** Minimum gap between background sweeps of expired rows, per store instance. */
export const RATE_LIMIT_CLEANUP_INTERVAL_MS = 60_000;

/** Most expired rows one sweep deletes, so a sweep is never an unbounded statement. */
export const RATE_LIMIT_CLEANUP_BATCH = 5_000;

/** Minimum gap between "shared store unavailable" log lines, per process. */
export const RATE_LIMIT_STORE_ERROR_LOG_INTERVAL_MS = 60_000;

/** The action name logged when the background sweep itself fails. */
const SWEEP_LOG_ACTION = "rate-limit.sweep";

/** Shape a logged error code must have; anything else is not logged. */
const SAFE_ERROR_CODE = /^[A-Z0-9_]{1,16}$/;

const LOCK_TIMEOUT = "500ms";
const STATEMENT_TIMEOUT = "1500ms";
const TRANSACTION_MAX_WAIT_MS = 500;
const TRANSACTION_TIMEOUT_MS = 3_000;

/** Default limit and window for `checkRateLimit`: 5 requests per 60 seconds. */
const DEFAULT_LIMIT = 5;
const DEFAULT_WINDOW_MS = 60_000;

/** Options for callers that need more than the default behaviour. */
export interface RateLimitOptions {
  /**
   * Marks a key the code itself supplies — a fixed constant, not a value
   * derived from a request — so it is exempt from the key cap. Only safe for
   * a bounded set of literal keys; never for anything an attacker influences.
   */
  reserved?: boolean;
}

/**
 * Where the counters live. Implementations may reject; the public functions
 * below turn any rejection into a refusal.
 */
export interface RateLimitStore {
  /** Records a hit and returns true, or returns false (and records nothing) when limited. */
  check(
    namespace: string,
    key: string,
    limit: number,
    windowMs: number,
    reserved: boolean
  ): Promise<boolean>;
  /** True exactly once per limited key per window. */
  consumeNotice(namespace: string, key: string, windowMs: number): Promise<boolean>;
  /** Forgets the key's budget in this namespace. */
  reset(namespace: string, key: string): Promise<void>;
}

/** The PostgreSQL store, which can also sweep expired rows on demand. */
export interface PostgresRateLimitStore extends RateLimitStore {
  /** Deletes up to one batch of expired rows; resolves to the number deleted. */
  sweepExpired(): Promise<number>;
}

/** Tunables for `createPostgresRateLimitStore`; every field defaults to the module constant. */
export interface PostgresRateLimitStoreOptions {
  maxKeysPerNamespace?: number;
  cleanupIntervalMs?: number;
  cleanupBatch?: number;
}

type RateLimitSqlClient = Pick<PrismaClient, "$transaction">;

let lastStoreErrorLogAt = Number.NEGATIVE_INFINITY;

/**
 * Logs a store failure without the key or the error message. Throttled so a
 * database outage does not turn every request into a log line.
 */
function logStoreError(action: string, error: unknown): void {
  const now = Date.now();
  if (now - lastStoreErrorLogAt < RATE_LIMIT_STORE_ERROR_LOG_INTERVAL_MS) return;
  lastStoreErrorLogAt = now;
  const code = (error as { code?: unknown } | null)?.code;
  console.error("[rate-limit] shared store unavailable; refusing", {
    action,
    error: error instanceof Error ? error.name : "unknown",
    ...(typeof code === "string" && SAFE_ERROR_CODE.test(code) ? { code } : {}),
  });
}

/** sha256 of the key, hex. The raw key — possibly a client address — is never stored. */
function hashKey(key: string): string {
  return createHash("sha256").update(key, "utf8").digest("hex");
}

/**
 * The shared PostgreSQL store. Works with any PrismaClient whose database
 * has the "RateLimitBucket" table, so an integration
 * test can run two instances against one database. Every statement is a
 * `Prisma.sql` template with bound parameters — never an unsafe raw query.
 */
export function createPostgresRateLimitStore(
  client: RateLimitSqlClient,
  opts: PostgresRateLimitStoreOptions = {}
): PostgresRateLimitStore {
  const maxKeys = opts.maxKeysPerNamespace ?? MAX_RATE_LIMIT_KEYS;
  const cleanupIntervalMs = opts.cleanupIntervalMs ?? RATE_LIMIT_CLEANUP_INTERVAL_MS;
  const cleanupBatch = opts.cleanupBatch ?? RATE_LIMIT_CLEANUP_BATCH;
  let lastCleanupAt = Number.NEGATIVE_INFINITY;

  function bounded<T>(operation: (tx: Prisma.TransactionClient) => Promise<T>): Promise<T> {
    return client.$transaction(
      async (tx) => {
        await tx.$queryRaw`SELECT set_config('lock_timeout', ${LOCK_TIMEOUT}, true),
          set_config('statement_timeout', ${STATEMENT_TIMEOUT}, true)`;
        return operation(tx);
      },
      {
        isolationLevel: Prisma.TransactionIsolationLevel.ReadCommitted,
        maxWait: TRANSACTION_MAX_WAIT_MS,
        timeout: TRANSACTION_TIMEOUT_MS,
      },
    );
  }

  function deleteExpired(tx: Prisma.TransactionClient, namespace?: string): Promise<number> {
    const scope = namespace === undefined ? Prisma.empty : Prisma.sql`AND "namespace" = ${namespace}`;
    return tx.$executeRaw(Prisma.sql`
      DELETE FROM "RateLimitBucket"
      WHERE "expiresAt" < now()
        AND ctid IN (
          SELECT ctid FROM "RateLimitBucket"
          WHERE "expiresAt" < now() ${scope}
          LIMIT ${cleanupBatch}::int
          FOR UPDATE SKIP LOCKED
        )`);
  }

  function sweepExpired(): Promise<number> {
    return bounded((tx) => deleteExpired(tx));
  }

  /** Fire-and-forget, at most once per cleanupIntervalMs; never awaited by a caller. */
  function maybeSweep(): void {
    const now = Date.now();
    if (now - lastCleanupAt < cleanupIntervalMs) return;
    lastCleanupAt = now;
    sweepExpired().catch((error: unknown) => logStoreError(SWEEP_LOG_ACTION, error));
  }

  return {
    async check(namespace, key, limit, windowMs, reserved) {
      const keyHash = hashKey(key);
      // Millisecond precision to match the column, used for both the stamp and
      // the comparisons so a just-written hit is never "in the future".
      const nowMs = Prisma.sql`now()::timestamptz(3)`;
      const window = Prisma.sql`(${windowMs}::double precision * interval '1 millisecond')`;
      const allowed = await bounded(async (tx) => {
        const attempt = async () => {
          const [result] = await tx.$queryRaw<{ allowed: boolean; capped: boolean }[]>(Prisma.sql`
        WITH admission AS (
          SELECT ${reserved}::boolean
            OR EXISTS (
              SELECT 1 FROM "RateLimitBucket"
              WHERE "namespace" = ${namespace}::text AND "keyHash" = ${keyHash}::text
                AND "windowMs" = ${windowMs}::int
            )
            OR (
              SELECT count(*) FROM (
                SELECT 1 FROM "RateLimitBucket"
                WHERE "namespace" = ${namespace}::text
                LIMIT ${maxKeys}::int
              ) AS buckets
            ) < ${maxKeys}::int AS admitted
        ), recorded AS (
        INSERT INTO "RateLimitBucket" ("namespace", "keyHash", "windowMs", "hits", "noticed", "expiresAt")
        SELECT ${namespace}::text, ${keyHash}::text, ${windowMs}::int, ARRAY[${nowMs}]::timestamptz(3)[], false, ${nowMs} + ${window}
        FROM admission WHERE admitted
        ON CONFLICT ("namespace", "keyHash", "windowMs") DO UPDATE SET
          "hits" = array_append(ARRAY(
            SELECT h FROM unnest("RateLimitBucket"."hits") AS h
            WHERE h > ${nowMs} - ${window}
          ), ${nowMs}),
          "noticed" = CASE WHEN "RateLimitBucket"."expiresAt" <= now() THEN false
                           ELSE "RateLimitBucket"."noticed" END,
          "expiresAt" = GREATEST("RateLimitBucket"."expiresAt", ${nowMs} + ${window})
        WHERE (
          SELECT count(*) FROM unnest("RateLimitBucket"."hits") AS h
          WHERE h > ${nowMs} - ${window}
        ) < ${limit}::double precision
        RETURNING 1
        )
        SELECT EXISTS (SELECT 1 FROM recorded) AS allowed, NOT admitted AS capped FROM admission`);
          return result;
        };
        const result = await attempt();
        if (result?.capped && (await deleteExpired(tx, namespace)) > 0) {
          return (await attempt())?.allowed === true;
        }
        return result?.allowed === true;
      });
      maybeSweep();
      return allowed;
    },

    async consumeNotice(namespace, key, windowMs) {
      const keyHash = hashKey(key);
      const rows = await bounded((tx) => tx.$queryRaw<{ noticed: number }[]>(Prisma.sql`
        UPDATE "RateLimitBucket" SET "noticed" = true
        WHERE "namespace" = ${namespace}::text AND "keyHash" = ${keyHash}::text
          AND "windowMs" = ${windowMs}::int
          AND "noticed" = false AND "expiresAt" > now()
        RETURNING 1 AS noticed`));
      return rows.length > 0;
    },

    async reset(namespace, key) {
      const keyHash = hashKey(key);
      await bounded((tx) => tx.$executeRaw(Prisma.sql`
        DELETE FROM "RateLimitBucket"
        WHERE "namespace" = ${namespace}::text AND "keyHash" = ${keyHash}::text`));
    },

    sweepExpired,
  };
}

let defaultStore: RateLimitStore | null = null;
let activeStore: RateLimitStore | null = null;

/** The installed store, or the PostgreSQL store on first use. */
function store(): RateLimitStore {
  if (activeStore) return activeStore;
  // Keep the limiter off the application pool and let only logStoreError
  // report its failures. The shared Prisma client logs errors automatically.
  defaultStore ??= createPostgresRateLimitStore(new PrismaClient({ log: [] }));
  return defaultStore;
}

/**
 * Installs a store for tests; `null` restores the default PostgreSQL store.
 * Also resets the error-log throttle so each test sees its own first failure.
 */
export function setRateLimitStoreForTesting(next: RateLimitStore | null): void {
  activeStore = next;
  lastStoreErrorLogAt = Number.NEGATIVE_INFINITY;
}

/**
 * Checks if a caller has exceeded their rate limit for a specific action, and
 * records the attempt when it has not. Default: 5 requests per 60 seconds.
 * Never rejects: a store failure is a refusal (fail closed).
 */
export async function checkRateLimit(
  userId: string,
  actionName: string,
  limit: number = DEFAULT_LIMIT,
  windowMs: number = DEFAULT_WINDOW_MS,
  options: RateLimitOptions = {}
): Promise<boolean> {
  // Invalid budgets admit nothing; no need to ask the store.
  if (
    !Number.isFinite(limit) ||
    limit <= 0 ||
    !Number.isSafeInteger(windowMs) ||
    windowMs <= 0
  ) {
    return false;
  }
  try {
    return await store().check(actionName, userId, limit, windowMs, options.reserved === true);
  } catch (error) {
    logStoreError(actionName, error);
    return false;
  }
}

/**
 * Returns true the first time it is called for a key that is currently
 * limited, and false on every later call until that key's window lapses.
 * Lets a caller log "this key is now rate limited" exactly once per key per
 * window instead of once per blocked request, which an attacker controls.
 * Never rejects: a store failure returns false (no notice).
 */
export async function consumeRateLimitNotice(
  userId: string,
  actionName: string,
  windowMs: number = DEFAULT_WINDOW_MS
): Promise<boolean> {
  if (!Number.isSafeInteger(windowMs) || windowMs <= 0) return false;
  try {
    return await store().consumeNotice(actionName, userId, windowMs);
  } catch (error) {
    logStoreError(actionName, error);
    return false;
  }
}

/**
 * Clears a caller's budget for an action. Used after a *successful*
 * break-glass login so that attempts a legitimate operator actually spent —
 * including a mistyped password — do not keep eating the emergency budget
 * (CORE T-712). An attacker who reaches this has already authenticated, so
 * the reset costs nothing. Never rejects: a store failure is logged and
 * swallowed, leaving the budget as it was (the safe direction).
 */
export async function resetRateLimit(userId: string, actionName: string): Promise<void> {
  try {
    await store().reset(actionName, userId);
  } catch (error) {
    logStoreError(actionName, error);
  }
}
