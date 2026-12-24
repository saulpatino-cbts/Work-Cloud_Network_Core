-- CORE #314: shared, atomic rate-limit counters for every web replica.
--
-- Additive only. Existing application versions do not select or write this
-- table, so they remain compatible with a database after this migration. The
-- new limiter fails closed until this migration has been applied.
--
-- `keyHash` stores sha256(key), not the raw key (which can be a client
-- address). `hits` is the sliding log; `expiresAt` is derived from that
-- bucket's own configured window. The application deletes expired rows in
-- bounded batches.
--
-- ROLLBACK: dropping this table only resets rate-limit budgets; no other
-- application data depends on it. Roll back the application before dropping
-- the table, or the new version will correctly refuse requests.

CREATE TABLE "RateLimitBucket" (
    "namespace" TEXT NOT NULL,
    "keyHash" TEXT NOT NULL,
    "windowMs" INTEGER NOT NULL,
    "hits" TIMESTAMPTZ(3)[] NOT NULL,
    "noticed" BOOLEAN NOT NULL DEFAULT false,
    "expiresAt" TIMESTAMPTZ(3) NOT NULL,

    CONSTRAINT "RateLimitBucket_pkey" PRIMARY KEY ("namespace", "keyHash", "windowMs")
);

CREATE INDEX "RateLimitBucket_expiresAt_idx"
    ON "RateLimitBucket"("expiresAt");

CREATE INDEX "RateLimitBucket_namespace_expiresAt_idx"
    ON "RateLimitBucket"("namespace", "expiresAt");
