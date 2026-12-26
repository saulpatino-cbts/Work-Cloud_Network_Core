"""DD-019 retention anchor: the write-once ``first_delivered_at`` (board CORE #350).

The 90-day retention window runs from an engagement's FIRST delivery. That
instant used to be read from the local access record's ``issued_at``, which
every republish rewrites and which a fresh workflow artifact does not carry,
so link issuance quietly restarted the window.

The anchor now lives in the client's publish storage, beside the deliverables,
as one small JSON object (:data:`MARKER_NAME`). ``cna publish run`` owns it:

* It is created once, with create-if-absent (S3 ``PutObject`` ``If-None-Match: *``;
  Azure ``upload_blob(overwrite=False)``, which sends ``If-None-Match: *``), and
  never rewritten — and only AFTER the portal page has been uploaded, so a
  failed first attempt delivers nothing and starts no window. A lost creation
  race adopts the winner's value.
* Every publish reads it and refuses — before any upload, and again with a
  fresh clock just before uploading — when the window has closed, the value is
  unparsable, names another engagement or lies in the future, or when the
  marker is missing although the engagement was already delivered (a remote
  portal page or a local access record exists). A missing legacy anchor is
  never silently replaced by "now"; ``cna publish backfill-first-delivery``
  proposes one from trusted evidence for review.
* Retention enforcement deletes everything except the marker, so an expired
  engagement cannot be republished into a fresh window, and refuses to delete
  anything while the marker is missing: a legacy delivery's last evidence
  (its portal page) is never removed before a reviewed backfill exists.
* On S3 a missing object must read as 404, so the publish identity needs
  ``s3:ListBucket`` on the prefix. Any storage failure (a 403 included) is a
  refusal, never "absent".

Refusal messages carry no URL, so an appliance's ``320`` can print them as-is
and fail closed on the non-zero exit status.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol, TypeVar

from cna.delivery_portal.access_manager import InvalidExpiryError, floor_to_second, parse_rfc3339

_T = TypeVar("_T")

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


def check_window(engagement_id: str, anchor: datetime, now: datetime | None = None) -> None:
    """Refuse once ``now`` is 90 days or more after ``anchor``."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    expiry = anchor + timedelta(days=RETENTION_DAYS)
    if now >= expiry:
        raise FirstDeliveryError(
            f"Engagement {engagement_id}: retention window (DD-019) closed on "
            f"{format_instant(expiry)}, {RETENTION_DAYS} days after first delivery on "
            f"{format_instant(anchor)}. Republishing is refused."
        )


def _storage(call: Callable[..., _T], *args: object) -> _T:
    """Run one storage call; any provider failure becomes a sanitized refusal.

    A denied or failed read is never taken as "absent": that would start a
    fresh window. Only the exception class is reported, never its message,
    which can carry a signed URL.
    """
    try:
        return call(*args)
    except FirstDeliveryError:
        raise
    except Exception as err:  # noqa: BLE001 - every SDK failure must fail closed
        raise FirstDeliveryError(
            f"the first-delivery record could not be accessed ({type(err).__name__}); "
            "check the publish identity's read, list and write permissions"
        ) from None


def read_anchor(storage: AnchorStorage, engagement_id: str, now: datetime) -> datetime | None:
    body = _storage(storage.read_object, MARKER_NAME)
    return None if body is None else parse_marker(engagement_id, body, now)


def create_marker(storage: AnchorStorage, engagement_id: str, anchor: datetime) -> bool:
    """Create the marker if absent; False when one already exists."""
    return _storage(
        storage.create_object_if_absent, MARKER_NAME, marker_body(engagement_id, anchor)
    )


def check_first_delivery(
    storage: AnchorStorage,
    engagement_id: str,
    *,
    delivered_before: bool,
    now: datetime | None = None,
) -> datetime | None:
    """The recorded anchor (window still open), or None for a true first delivery.

    ``delivered_before`` is True when a local access record exists — with or
    without a date — so a missing marker is a legacy delivery, not a first one.
    Refuses before any upload; writes nothing.
    """
    now = (now or datetime.now(UTC)).astimezone(UTC)
    anchor = read_anchor(storage, engagement_id, now)
    if anchor is None and (delivered_before or _storage(storage.object_exists, PORTAL_PAGE_NAME)):
        # Another publish may have recorded its anchor after our first read.
        anchor = read_anchor(storage, engagement_id, now)
        if anchor is None:
            raise FirstDeliveryError(
                f"Engagement {engagement_id} was delivered before but has no first-delivery "
                "record. Run `cna publish backfill-first-delivery` and record the reviewed "
                "date; the retention window is never restarted silently."
            )
    if anchor is not None:
        check_window(engagement_id, anchor, now)
    return anchor


def record_first_delivery(
    storage: AnchorStorage, engagement_id: str, delivered_at: datetime
) -> datetime:
    """Record the anchor after a first delivery; a lost race adopts the winner."""
    anchor = floor_to_second(delivered_at)
    if create_marker(storage, engagement_id, anchor):
        return anchor
    now = datetime.now(UTC)
    winner = read_anchor(storage, engagement_id, now)
    if winner is None:
        raise FirstDeliveryError("first-delivery record vanished during creation")
    # The winner may be a concurrent backfill whose window has already closed.
    check_window(engagement_id, winner, now)
    return winner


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
