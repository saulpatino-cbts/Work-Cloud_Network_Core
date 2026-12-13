-- DATA-009 / CORE T-708, two halves of one change.
--
-- 1. "AuditEvent": the appliance had no record of who deleted an engagement,
--    changed a cloud credential or saved a BYO AI key. See the model comment
--    in schema.prisma for why it carries no foreign keys.
--
-- 2. Drop the three plaintext OAuth bearer tokens the NextAuth Prisma adapter
--    writes on every Entra ID sign-in. Nothing in this application has ever
--    read them — the provider establishes identity only — so they were stored
--    at rest and never used. DESTRUCTIVE AND IRREVERSIBLE: the column data is
--    gone after this runs. That is the intent; the values are bearer tokens
--    that will have expired long before any rollback, and `lib/auth.ts` stops
--    supplying them, so a redeployed older image would simply write NULLs.
--    Existing sessions are unaffected: session lookup reads the "Session"
--    table, not these columns.
--
-- Plain statements, no CONCURRENTLY: Prisma wraps each migration in a
-- transaction and CREATE INDEX CONCURRENTLY cannot run inside one.

-- CreateTable
CREATE TABLE "AuditEvent" (
    "id" TEXT NOT NULL,
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "actorId" TEXT,
    "actorEmail" TEXT,
    "actorRole" TEXT,
    "action" TEXT NOT NULL,
    "outcome" TEXT NOT NULL,
    "engagementId" TEXT,
    "targetType" TEXT,
    "targetId" TEXT,
    "targetLabel" TEXT,
    "metadata" JSONB,

    CONSTRAINT "AuditEvent_pkey" PRIMARY KEY ("id")
);

-- CreateIndex
CREATE INDEX "AuditEvent_createdAt_idx" ON "AuditEvent"("createdAt");

-- CreateIndex
CREATE INDEX "AuditEvent_engagementId_createdAt_idx" ON "AuditEvent"("engagementId", "createdAt");

-- CreateIndex
CREATE INDEX "AuditEvent_actorId_createdAt_idx" ON "AuditEvent"("actorId", "createdAt");

-- CreateIndex
CREATE INDEX "AuditEvent_action_createdAt_idx" ON "AuditEvent"("action", "createdAt");

-- DropColumn
ALTER TABLE "Account" DROP COLUMN "refresh_token";
ALTER TABLE "Account" DROP COLUMN "access_token";
ALTER TABLE "Account" DROP COLUMN "id_token";
