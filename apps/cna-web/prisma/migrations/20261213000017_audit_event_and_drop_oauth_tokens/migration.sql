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
--    gone after this runs. That is the intent -- the values are bearer tokens
--    that expire long before any rollback window could matter.
--
--    DEPLOY ORDERING MATTERS, and not in the direction a first reading
--    suggests. An image built before this change carries a Prisma client
--    generated from the OLD schema, which still declares these columns, so it
--    does NOT "write NULLs" -- it names columns the database no longer has
--    and Prisma fails the statement. Two call paths, not one:
--
--      * linkAccount -> account.create({ data }), which writes them; and
--      * getUserByAccount -> account.findUnique({ include: { user: true } }),
--        which SELECTS every Account scalar, the dropped three included.
--
--    The second is the one that bites: it runs on EVERY OAuth sign-in, so
--    while an older image runs against a migrated database NO sign-in
--    succeeds -- not a new user, and not a returning user who already has an
--    "Account" row.
--
--    Sessions already established are unaffected, because getSessionAndUser
--    reads "Session" joined to "User" and never touches "Account". So a
--    rollback does not sign anyone out; it stops anyone from signing in.
--
--    Deploy the image carrying `tokenlessPrismaAdapter` before, or together
--    with, this migration, and do not roll the image back past it alone.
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
