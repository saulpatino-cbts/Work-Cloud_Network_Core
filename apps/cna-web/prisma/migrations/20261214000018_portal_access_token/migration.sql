-- Board CORE #260: the appliance-mediated client portal link.
--
-- A delivery portal may need to be reachable for 30 days, and NEITHER CLOUD
-- CAN SERVE A 30-DAY OBJECT URL. An Azure user delegation SAS cannot outlive
-- its delegation key, which Azure caps at 7 days; an S3 pre-signed URL stops
-- working when the credentials that signed it expire, and the appliance's ECS
-- task role hands out ~6-hour sessions. Raising a constant does not move
-- either ceiling.
--
-- So the link handed to a client no longer points at storage. It points at
-- the appliance and carries a signed portal access token; the appliance
-- validates the token and mints a SHORT-LIVED SAS or pre-signed URL per
-- request. The link lives 30 days, the object credential lives minutes, and
-- the design is identical on both clouds -- which a CloudFront signed URL
-- would not have been, since Azure Front Door has no equivalent.
--
-- WHAT THIS TABLE DOES AND DOES NOT HOLD. It is not the token and holds no
-- part of its signature. The token is signed with a key derived from
-- CREDENTIAL_ENCRYPTION_KEY, which exists only in the container environment.
-- Someone who can read this table learns which links exist and when they
-- expire; they cannot mint or forge one. "id" is the `jti` carried inside the
-- token and is the join between a presented token and the decision below.
--
-- "revokedAt" IS THE POINT. No SAS, pre-signed URL or CloudFront signed URL
-- can be withdrawn before it expires. At 7 days that was tolerable; a 30-day
-- bearer link that cannot be cancelled when a client relationship ends is a
-- materially different risk. Revocation is why this design was chosen over
-- the alternatives, so it is a column, not a follow-on.
--
-- ORDERING: this directory sorts after 20261213000017_audit_event_and_drop_
-- oauth_tokens, which is the current head. Board CORE #164 and #165 also add
-- migrations and are queued behind this one -- each must sort after
-- 20261214000018.
--
-- Plain statements, no CONCURRENTLY: Prisma wraps each migration in a
-- transaction and CREATE INDEX CONCURRENTLY cannot run inside one.
--
-- Additive only. Nothing is dropped or rewritten, so rolling the image back
-- past this migration leaves the table in place and unread; an older image
-- simply has no appliance-mediated portal and publishes direct signed URLs as
-- it did before.

-- CreateTable
CREATE TABLE "PortalAccessToken" (
    "id" TEXT NOT NULL,
    "engagementId" TEXT NOT NULL,
    "scope" TEXT NOT NULL,
    "cloud" TEXT NOT NULL,
    "indexObject" TEXT NOT NULL,
    "issuedAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "expiresAt" TIMESTAMP(3) NOT NULL,
    "revokedAt" TIMESTAMP(3),
    "revokedById" TEXT,
    "lastUsedAt" TIMESTAMP(3),
    "useCount" INTEGER NOT NULL DEFAULT 0,

    CONSTRAINT "PortalAccessToken_pkey" PRIMARY KEY ("id")
);

-- CreateIndex
CREATE INDEX "PortalAccessToken_engagementId_issuedAt_idx" ON "PortalAccessToken"("engagementId", "issuedAt");

-- AddForeignKey
ALTER TABLE "PortalAccessToken" ADD CONSTRAINT "PortalAccessToken_engagementId_fkey" FOREIGN KEY ("engagementId") REFERENCES "Engagement"("id") ON DELETE CASCADE ON UPDATE CASCADE;
