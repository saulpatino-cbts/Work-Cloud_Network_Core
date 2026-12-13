"""Phase F — Access Manager.

Manages pre-signed URL and SAS token generation, TTL enforcement,
and access link records for each published engagement.

Responsibilities:
  - Record every access link issued (URL, TTL, issued_at, expires_at, cloud)
  - Enforce the TTL ceiling belonging to the KIND of link being issued
  - Provide `is_expired()` check for `cna publish status`
  - Write access record to EngagementStore for audit trail
  - Never store actual pre-signed URL in the store (security) — only metadata

Two kinds of link, two different ceilings (board CORE #260)
-----------------------------------------------------------
Until CORE #260 there was one ``_MAX_TTL_HOURS = 7 * 24``, and it was a
faithful statement of a *storage* ceiling: an Azure user delegation SAS cannot
outlive its user delegation key, which Azure caps at 7 days, and an S3
pre-signed URL stops working when the credentials that signed it expire
(~6 hours for the appliance's ECS task role; 7 days is the SigV4 maximum even
for a long-term key). Neither cloud can serve a 30-day object URL, and raising
one constant does not change that.

So the ceiling is no longer one number. It depends on what the client is
actually handed:

``DIRECT_LINK_MAX_TTL_HOURS``
    A link the client resolves **against cloud storage directly** — what
    ``cna publish`` and workflow 320 issue. Its lifetime is the storage
    platform's. CORE #260 leaves it alone precisely because the platform limit
    is unchanged.

``APPLIANCE_LINK_MAX_TTL_HOURS``
    A link the client resolves **against the appliance**, which validates a
    signed portal access token and only then mints a short-lived SAS or
    pre-signed URL and redirects. Here the ceiling is the *token's* lifetime —
    a property of the appliance, not of either cloud — so 30 days is reachable
    on both clouds from one design. The object credential still lives minutes;
    only the token lives 30 days.

A caller states which kind it is issuing, and there is deliberately no global
30-day default: a direct link recording a 30-day expiry would be recording an
expiry the storage platform will not honour, which is the lie this split
exists to prevent.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

logger = logging.getLogger("cna.portal.access")

#: Ceiling for a link the client resolves directly against cloud storage.
#: This is a platform limit, not a policy: Azure caps a user delegation key at
#: 7 days, and 7 days is the SigV4 maximum for an S3 pre-signed URL. Issued by
#: ``cna publish`` and workflow 320, which are not appliance-mediated.
DIRECT_LINK_MAX_TTL_HOURS = 7 * 24

#: Ceiling for a link the client resolves against the appliance, which trades a
#: signed portal access token for a freshly minted short-lived object URL. The
#: limit is the token's own lifetime, so it is identical on both clouds.
APPLIANCE_LINK_MAX_TTL_HOURS = 30 * 24

_DEFAULT_TTL_HOURS = 7 * 24

CloudProvider = Literal["aws", "azure"]


@dataclass
class AccessRecord:
    """Metadata record for an issued access link (URL never stored)."""

    engagement_id: str
    cloud: CloudProvider
    issued_at: str
    expires_at: str
    ttl_hours: int
    storage_location: str  # s3://bucket/prefix or https://account.blob.core.windows.net/container
    deliverable_count: int

    def is_expired(self) -> bool:
        """True if access link has passed its expiry time."""
        expiry = datetime.fromisoformat(self.expires_at)
        return datetime.now(UTC) >= expiry

    def hours_remaining(self) -> float:
        """Hours until expiry. Negative if already expired."""
        expiry = datetime.fromisoformat(self.expires_at)
        delta = expiry - datetime.now(UTC)
        return delta.total_seconds() / 3600

    def to_dict(self) -> dict:
        return {
            "engagement_id": self.engagement_id,
            "cloud": self.cloud,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "ttl_hours": self.ttl_hours,
            "storage_location": self.storage_location,
            "deliverable_count": self.deliverable_count,
        }


class AccessManager:
    """Issues and tracks access links for engagement deliverables."""

    @staticmethod
    def compute_expiry(
        ttl_hours: int,
        max_ttl_hours: int = DIRECT_LINK_MAX_TTL_HOURS,
    ) -> tuple[str, str, int]:
        """Compute issued_at, expires_at, effective_ttl_hours.

        ``max_ttl_hours`` is the ceiling for the KIND of link being issued:
        :data:`DIRECT_LINK_MAX_TTL_HOURS` (the default, and what
        ``cna publish`` gets) or :data:`APPLIANCE_LINK_MAX_TTL_HOURS`. It
        defaults to the storage ceiling so a caller that has not thought about
        indirection cannot accidentally record an expiry the cloud will not
        honour.

        Returns (issued_at_iso, expires_at_iso, effective_ttl_hours)
        """
        effective_ttl = min(ttl_hours, max_ttl_hours)
        if ttl_hours > max_ttl_hours:
            logger.warning(
                "Requested TTL %dh exceeds hard cap %dh. Capped.", ttl_hours, max_ttl_hours
            )
        now = datetime.now(UTC)
        expiry = now + timedelta(hours=effective_ttl)
        return now.isoformat(), expiry.isoformat(), effective_ttl

    @staticmethod
    def build_record(
        engagement_id: str,
        cloud: CloudProvider,
        storage_location: str,
        deliverable_count: int,
        ttl_hours: int = _DEFAULT_TTL_HOURS,
        max_ttl_hours: int = DIRECT_LINK_MAX_TTL_HOURS,
    ) -> AccessRecord:
        """Build an AccessRecord for an issued link set.

        ``max_ttl_hours`` names the ceiling for the kind of link — see
        :meth:`compute_expiry`.
        """
        issued_at, expires_at, effective_ttl = AccessManager.compute_expiry(
            ttl_hours, max_ttl_hours
        )
        record = AccessRecord(
            engagement_id=engagement_id,
            cloud=cloud,
            issued_at=issued_at,
            expires_at=expires_at,
            ttl_hours=effective_ttl,
            storage_location=storage_location,
            deliverable_count=deliverable_count,
        )
        logger.info(
            "Access record issued: %s | %s | expires %s | %d deliverables",
            engagement_id,
            cloud,
            expires_at,
            deliverable_count,
        )
        return record
