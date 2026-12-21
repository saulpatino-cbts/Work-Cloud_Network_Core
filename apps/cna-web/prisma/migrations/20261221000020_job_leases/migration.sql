-- CORE #164 / T-706: heartbeat leases for durable discovery and deliverable jobs.
--
-- Purely additive: five nullable columns, no constraint, no enum change, no
-- backfill. The api and web claim a job by writing leaseOwner + heartbeatAt,
-- renew heartbeatAt while working, and only the lease owner may move the row
-- out of RUNNING. A RUNNING row whose heartbeat has expired is reaped.
--
-- ROLLBACK: an image built before this change keeps working against a
-- migrated database. Its Prisma client selects only the columns it declares,
-- so these new nullable columns are invisible to it (unlike CORE #166, which
-- dropped columns an older client still selected). Older api code ignores the
-- lease and reaps on "updatedAt" as before. No down-migration is required; the
-- columns can be dropped once no running image references them.

-- AlterTable
ALTER TABLE "DiscoveryJob"
  ADD COLUMN "leaseOwner" TEXT,
  ADD COLUMN "heartbeatAt" TIMESTAMP(3),
  ADD COLUMN "cancelRequestedAt" TIMESTAMP(3);

-- AlterTable
ALTER TABLE "Deliverable"
  ADD COLUMN "leaseOwner" TEXT,
  ADD COLUMN "heartbeatAt" TIMESTAMP(3);
