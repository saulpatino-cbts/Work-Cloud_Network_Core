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

One deadline per publication (board CORE #317)
----------------------------------------------
A direct link set has ONE effective expiry: an absolute UTC instant, whole
seconds, fixed before anything is uploaded. It is ``now + TTL`` capped by the
kind's ceiling and, when the caller knows its signing credential dies sooner
(workflow 320's OIDC session), by an explicit ``expires_at``. The storage
deployer may lower it once more to what its signer will honour; every object
URL, the portal page and the access record then carry that same instant.
"""

from __future__ import annotations

import logging
import re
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

#: RFC 3339 ``date-time`` (section 5.6): a full date, a full time and a
#: mandatory UTC offset. A naive timestamp is refused rather than guessed at.
_RFC3339_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2})[Tt ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?([Zz]|[+-]\d{2}:\d{2})"
)


class InvalidExpiryError(ValueError):
    """An explicit expiry is malformed, naive or already past.

    The message never echoes the rejected value: an operator who pastes the
    wrong thing (say a signed URL) into the flag must not see it in a log.
    """


class SigningWindowError(RuntimeError):
    """A storage signer cannot sign to a deadline that is still in the future."""


#: The least time a publication may have left when its signer is prepared.
#: Uploading takes time; a deadline closer than this would expire mid-run and
#: leave objects uploaded behind links already dead, so it fails up front.
MIN_SIGNING_WINDOW = timedelta(minutes=5)


def floor_to_second(value: datetime) -> datetime:
    """``value`` in UTC with sub-second precision dropped.

    Both clouds sign whole seconds (SigV4 ``X-Amz-Date``, SAS ``se``/``ske``),
    so a deadline with a fraction would print one instant and sign another.
    """
    return value.astimezone(UTC).replace(microsecond=0)


def parse_rfc3339(value: str) -> datetime:
    """Parse an RFC 3339 date-time with an offset into an aware UTC datetime."""
    match = _RFC3339_RE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise InvalidExpiryError(
            "expiry must be an RFC 3339 date-time with an offset, e.g. 2026-01-31T18:00:00Z"
        )
    date_part, time_part, fraction, offset = match.groups()
    offset = "+00:00" if offset in ("Z", "z") else offset
    fraction = f".{fraction[:6]}" if fraction else ""
    try:
        parsed = datetime.fromisoformat(f"{date_part}T{time_part}{fraction}{offset}")
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        raise InvalidExpiryError("expiry is not a valid calendar date-time") from None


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
    #: DD-019 anchor from the write-once storage marker (board CORE #350).
    first_delivered_at: str | None = None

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
        record = {
            "engagement_id": self.engagement_id,
            "cloud": self.cloud,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "ttl_hours": self.ttl_hours,
            "storage_location": self.storage_location,
            "deliverable_count": self.deliverable_count,
        }
        if self.first_delivered_at is not None:
            record["first_delivered_at"] = self.first_delivered_at
        return record


class AccessManager:
    """Issues and tracks access links for engagement deliverables."""

    @staticmethod
    def resolve_deadline(
        ttl_hours: int,
        max_ttl_hours: int = DIRECT_LINK_MAX_TTL_HOURS,
        expires_at: datetime | None = None,
        now: datetime | None = None,
    ) -> tuple[datetime, datetime, int]:
        """Resolve one publication's (issued_at, deadline, effective_ttl_hours).

        The deadline is ``now + min(ttl_hours, max_ttl_hours)``, capped by an
        explicit ``expires_at`` when one is given, floored to whole seconds.
        ``effective_ttl_hours`` stays the capped TTL *policy* (the record's
        ``ttl_hours``); the deadline (the record's ``expires_at``) is
        authoritative. Raises :class:`InvalidExpiryError` for a naive or past
        ``expires_at`` — before the caller has uploaded or signed anything.
        """
        effective_ttl = min(ttl_hours, max_ttl_hours)
        if ttl_hours > max_ttl_hours:
            logger.warning(
                "Requested TTL %dh exceeds hard cap %dh. Capped.", ttl_hours, max_ttl_hours
            )
        now = (now or datetime.now(UTC)).astimezone(UTC)
        deadline = floor_to_second(now + timedelta(hours=effective_ttl))
        if expires_at is not None:
            if expires_at.tzinfo is None or expires_at.utcoffset() is None:
                raise InvalidExpiryError("expiry must carry a UTC offset")
            explicit = floor_to_second(expires_at)
            if explicit <= now:
                raise InvalidExpiryError("expiry is not in the future")
            deadline = min(deadline, explicit)
        return now, deadline, effective_ttl

    @staticmethod
    def compute_expiry(
        ttl_hours: int,
        max_ttl_hours: int = DIRECT_LINK_MAX_TTL_HOURS,
        expires_at: datetime | None = None,
    ) -> tuple[str, str, int]:
        """Compute issued_at, expires_at, effective_ttl_hours.

        ``max_ttl_hours`` is the ceiling for the KIND of link being issued:
        :data:`DIRECT_LINK_MAX_TTL_HOURS` (the default, and what
        ``cna publish`` gets) or :data:`APPLIANCE_LINK_MAX_TTL_HOURS`. It
        defaults to the storage ceiling so a caller that has not thought about
        indirection cannot accidentally record an expiry the cloud will not
        honour. ``expires_at`` caps the result — see :meth:`resolve_deadline`.

        Returns (issued_at_iso, expires_at_iso, effective_ttl_hours)
        """
        now, deadline, effective_ttl = AccessManager.resolve_deadline(
            ttl_hours, max_ttl_hours, expires_at
        )
        return now.isoformat(), deadline.isoformat(), effective_ttl

    @staticmethod
    def build_record(  # noqa: PLR0913
        engagement_id: str,
        cloud: CloudProvider,
        storage_location: str,
        deliverable_count: int,
        ttl_hours: int = _DEFAULT_TTL_HOURS,
        max_ttl_hours: int = DIRECT_LINK_MAX_TTL_HOURS,
        expires_at: datetime | None = None,
        issued_at: datetime | None = None,
    ) -> AccessRecord:
        """Build an AccessRecord for an issued link set.

        ``max_ttl_hours`` names the ceiling for the kind of link — see
        :meth:`compute_expiry`. A caller that already resolved and signed to a
        deadline passes it as ``expires_at`` with its ``issued_at``, so the
        record states the instant the URLs were actually signed to.
        """
        now, deadline, effective_ttl = AccessManager.resolve_deadline(
            ttl_hours, max_ttl_hours, expires_at, issued_at
        )
        record = AccessRecord(
            engagement_id=engagement_id,
            cloud=cloud,
            issued_at=now.isoformat(),
            expires_at=deadline.isoformat(),
            ttl_hours=effective_ttl,
            storage_location=storage_location,
            deliverable_count=deliverable_count,
        )
        logger.info(
            "Access record issued: %s | %s | expires %s | %d deliverables",
            engagement_id,
            cloud,
            record.expires_at,
            deliverable_count,
        )
        return record
