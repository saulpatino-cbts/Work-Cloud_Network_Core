"""DD-019 retention anchor: the write-once ``first_delivered_at`` (board CORE #350).

The 90-day retention window runs from an engagement's FIRST delivery. That
instant used to be read from the local access record's ``issued_at``, which
every republish rewrites and which a fresh workflow artifact does not carry,
so link issuance quietly restarted the window.

The anchor now lives in the client's publish storage, beside the deliverables,
as one small JSON object (:data:`MARKER_NAME`). ``cna publish run`` owns it:

* It is created once, with create-if-absent (S3 ``PutObject`` ``If-None-Match: *``;
  Azure ``upload_blob(overwrite=False)``, which sends ``If-None-Match: *``), and
  never rewritten. A lost creation race re-reads the winner's value.
* Every publish reads it and refuses — before any upload — when the window has
  closed, the value is unparsable, names another engagement or lies in the
  future, or when the marker is missing although the engagement was already
  delivered (a remote portal page or a local access record exists). A missing
  legacy anchor is never silently replaced by "now"; ``cna publish
  backfill-first-delivery`` proposes one from trusted evidence for review.

Refusal messages carry no URL, so an appliance's ``320`` can print them as-is
and fail closed on the non-zero exit status.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from cna.delivery_portal.access_manager import InvalidExpiryError, floor_to_second, parse_rfc3339

#: The marker object, stored next to the deliverables (S3 prefix / Azure container).
MARKER_NAME = ".cna-first-delivery.json"
#: The portal page every successful publish uploads: its presence is delivery evidence.
PORTAL_PAGE_NAME = "index.html"
MARKER_SCHEMA_VERSION = 1
RETENTION_DAYS = 90
#: A marker written by another runner may be this far ahead of the local clock.
FUTURE_SKEW_TOLERANCE = timedelta(minutes=5)

#: Exit status of a refused publish or backfill (distinct from click's usage error, 2).
EXIT_REFUSED = 3


class FirstDeliveryError(RuntimeError):
    """The retention anchor forbids this publish. The message is URL-free."""


class AnchorStorage(Protocol):
    """The three storage calls the anchor needs; both deployers implement them."""

    def read_object(self, name: str) -> bytes | None: ...

    def create_object_if_absent(self, name: str, body: bytes) -> bool: ...

    def object_exists(self, name: str) -> bool: ...


@dataclass(frozen=True)
class FirstDelivery:
    """The resolved anchor and whether this run created it."""

    first_delivered_at: datetime
    created: bool

    @property
    def retention_expires_at(self) -> datetime:
        return self.first_delivered_at + timedelta(days=RETENTION_DAYS)

    def iso(self) -> str:
        return format_instant(self.first_delivered_at)


def format_instant(value: datetime) -> str:
    return floor_to_second(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def marker_body(engagement_id: str, first_delivered_at: datetime) -> bytes:
    payload = {
        "schema_version": MARKER_SCHEMA_VERSION,
        "engagement_id": engagement_id,
        "first_delivered_at": format_instant(first_delivered_at),
    }
    return (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")


def parse_marker(engagement_id: str, body: bytes, now: datetime) -> datetime:
    """Validate a stored marker and return its anchor, or raise FirstDeliveryError."""
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise FirstDeliveryError("first-delivery record is not valid JSON") from None
    if not isinstance(payload, dict) or payload.get("schema_version") != MARKER_SCHEMA_VERSION:
        raise FirstDeliveryError("first-delivery record has an unsupported schema_version")
    if payload.get("engagement_id") != engagement_id:
        raise FirstDeliveryError("first-delivery record names a different engagement")
    try:
        anchor = parse_rfc3339(payload.get("first_delivered_at"))
    except InvalidExpiryError:
        raise FirstDeliveryError("first-delivery record has no valid first_delivered_at") from None
    if anchor > now + FUTURE_SKEW_TOLERANCE:
        raise FirstDeliveryError("first-delivery record lies in the future")
    return anchor


def _check_window(engagement_id: str, anchor: datetime, now: datetime) -> None:
    expiry = anchor + timedelta(days=RETENTION_DAYS)
    if now >= expiry:
        raise FirstDeliveryError(
            f"Engagement {engagement_id}: retention window (DD-019) closed on "
            f"{format_instant(expiry)}, {RETENTION_DAYS} days after first delivery on "
            f"{format_instant(anchor)}. Republishing is refused."
        )


def resolve_first_delivery(
    storage: AnchorStorage,
    engagement_id: str,
    *,
    local_delivery_evidence: str | None,
    now: datetime | None = None,
) -> FirstDelivery:
    """Read or create the anchor and enforce the 90-day window, before any upload.

    ``local_delivery_evidence`` is the local access record's date when one
    exists: proof that this engagement was delivered before, so a missing
    marker is a legacy delivery needing backfill, not a first delivery.
    """
    now = (now or datetime.now(UTC)).astimezone(UTC)
    body = storage.read_object(MARKER_NAME)
    if body is not None:
        anchor = parse_marker(engagement_id, body, now)
        _check_window(engagement_id, anchor, now)
        return FirstDelivery(anchor, created=False)

    if local_delivery_evidence is not None or storage.object_exists(PORTAL_PAGE_NAME):
        raise FirstDeliveryError(
            f"Engagement {engagement_id} was delivered before but has no first-delivery "
            "record. Run `cna publish backfill-first-delivery` and record the reviewed "
            "date; the retention window is never restarted silently."
        )

    anchor = floor_to_second(now)
    if storage.create_object_if_absent(MARKER_NAME, marker_body(engagement_id, anchor)):
        return FirstDelivery(anchor, created=True)
    # Another publish created it between our read and write: theirs is the anchor.
    body = storage.read_object(MARKER_NAME)
    if body is None:
        raise FirstDeliveryError("first-delivery record vanished during creation")
    anchor = parse_marker(engagement_id, body, now)
    _check_window(engagement_id, anchor, now)
    return FirstDelivery(anchor, created=False)


@dataclass(frozen=True)
class BackfillProposal:
    proposed: datetime
    evidence: tuple[datetime, ...]

    @property
    def spread(self) -> timedelta:
        return max(self.evidence) - min(self.evidence)


def propose_backfill(evidence: list[str], now: datetime | None = None) -> BackfillProposal:
    """The earliest trusted evidence timestamp, or refuse for a human decision.

    Unparsable or future evidence is a conflict the CLI will not resolve: the
    owner decides on the CNA Total Workboard and re-runs with the decided value.
    """
    now = (now or datetime.now(UTC)).astimezone(UTC)
    if not evidence:
        raise FirstDeliveryError(
            "no delivery evidence supplied; record a human decision on the board and "
            "pass it with --evidence"
        )
    parsed: list[datetime] = []
    for item in evidence:
        try:
            value = parse_rfc3339(item)
        except InvalidExpiryError:
            raise FirstDeliveryError(
                "evidence is not an RFC 3339 instant with an offset; resolve on the board"
            ) from None
        if value > now:
            raise FirstDeliveryError("evidence lies in the future; resolve on the board")
        parsed.append(floor_to_second(value))
    return BackfillProposal(proposed=min(parsed), evidence=tuple(sorted(parsed)))
