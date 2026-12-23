-- CORE #314: one rate-limit budget per appliance, not per web replica.
--
-- `lib/rate-limit.ts` kept its counters in a map inside each Node process, so
-- every declared limit (BYO key probes, chat, analysis, compliance checks,
-- interactive reports, the break-glass login, portal exchanges) was granted
-- once per replica. This table is the shared counter: one row per
-- (action, hashed key, rolling window length). Only allowed attempts are
-- stored as database-clock timestamps in the array, and the row is updated by
-- `INSERT ... ON CONFLICT DO UPDATE ... RETURNING`.
--
-- Purely additive: one new table and its indexes. No existing table, column,
-- constraint or enum changes, and no backfill.
--
-- ROLLBACK: an image built before this change keeps working against a
-- migrated database. Its Prisma client never names this table, and its
-- limiter is the old in-process map. No down-migration is required; the table
-- can be dropped once no running image references it. Every row is transient
-- (it expires with its window), so dropping it loses nothing but the budgets
-- of windows still in flight.
--
-- BOUNDED: rows whose rolling window has ended are deleted in bounded batches by the
-- web tier (`RATE_LIMIT_CLEANUP_*` in lib/rate-limit.ts). New-key admission
-- takes an action-scoped transaction lock, prunes one bounded batch for that
-- action, then refuses the key if retained rows are still at the action cap.
-- The two fixed edge-fallback keys use two additional reserved slots.
-- `keyHash` is a SHA-256 of the limiter key, so client addresses and token
-- ids are never stored in clear.

-- CreateTable
CREATE TABLE "RateLimitCounter" (
    "action" TEXT NOT NULL,
    "keyHash" TEXT NOT NULL,
    "windowMs" INTEGER NOT NULL,
    "attempts" BIGINT[] NOT NULL DEFAULT ARRAY[]::BIGINT[],
    "noticed" BOOLEAN NOT NULL DEFAULT false,
    "expiresAt" BIGINT NOT NULL,

    CONSTRAINT "RateLimitCounter_pkey" PRIMARY KEY ("action","keyHash","windowMs")
);

-- CreateIndex
CREATE INDEX "RateLimitCounter_expiresAt_idx" ON "RateLimitCounter"("expiresAt");

-- CreateIndex
CREATE INDEX "RateLimitCounter_action_expiresAt_idx" ON "RateLimitCounter"("action", "expiresAt");
