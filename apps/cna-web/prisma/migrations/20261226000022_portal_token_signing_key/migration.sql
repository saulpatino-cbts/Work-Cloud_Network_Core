-- Board CORE #308: record which key signed each portal access token.
--
-- Portal tokens are signed with a key derived from the CURRENT
-- CREDENTIAL_ENCRYPTION_KEY only, so switching that key makes every
-- outstanding link fail verification. The panel needs to know which key signed
-- the live link to say "republish needed" instead of "portal live". The value
-- is a non-secret 16-hex fingerprint (lib/portal-token.ts portalSigningKeyId).
-- Rows issued before this column existed stay NULL: the signer is unknown, and
-- the panel does not guess.
ALTER TABLE "PortalAccessToken" ADD COLUMN "signingKeyId" TEXT;
