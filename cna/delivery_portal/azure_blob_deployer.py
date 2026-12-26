"""Phase F — Azure Blob Storage Deployer.

Uploads all engagement deliverables to Azure Blob Storage and generates
SAS tokens with configurable TTL.

Design contracts:
  - Uses DefaultAzureCredential — consistent with Phase C auth pattern (auth.py)
  - Content-type headers set per file extension (Gap #14)
  - SAS token TTL configurable with hard cap of 7 days (Gap #11)
  - Upload progress reported via callback (Gap #15)
  - Container-level public access is DISABLED — all access via SAS token only

Required Azure RBAC:
  Storage Blob Data Contributor — on the storage account or container
  (Storage Blob Data Reader is insufficient — write access required for upload)
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cna.delivery_portal.access_manager import (
    MIN_SIGNING_WINDOW,
    SigningWindowError,
    floor_to_second,
    parse_rfc3339,
)
from cna.delivery_portal.portal_generator import CONTENT_TYPES

logger = logging.getLogger("cna.portal.azure_blob")

_MAX_SAS_TTL_HOURS = 7 * 24  # 7 days hard cap
_DEFAULT_SAS_TTL_HOURS = 7 * 24
#: Get User Delegation Key: Start and Expiry must each be within seven days of
#: the current date, and the key is valid for at most seven days.
_MAX_DELEGATION_KEY_LIFETIME = timedelta(days=7)
#: Backdate the key and SAS start for clock skew — but never so far that the
#: key's start-to-expiry interval exceeds :data:`_MAX_DELEGATION_KEY_LIFETIME`.
_CLOCK_SKEW_TOLERANCE = timedelta(minutes=5)


class AzureBlobDeployer:
    """Uploads deliverables to Azure Blob Storage and generates SAS tokens.

    One deployer signs one publication to ONE deadline (board CORE #317).
    :meth:`prepare_signing` fetches a single user delegation key for it and
    lowers the deadline to the key's returned ``SignedExpiry`` if Azure granted
    less; every SAS is then signed with that key, start and expiry. A caller
    that never calls it gets the same thing lazily on its first SAS, with the
    deadline ``now + sas_ttl_hours``.
    """

    # Class-level defaults so an instance built without ``__init__`` still has them.
    _deadline: datetime | None = None
    _sas_start: datetime | None = None
    _delegation_key = None

    def __init__(
        self,
        account_name: str,
        container_name: str,
        sas_ttl_hours: int = _DEFAULT_SAS_TTL_HOURS,
    ):
        self._account = account_name
        self._container = container_name
        self._ttl_hours = min(sas_ttl_hours, _MAX_SAS_TTL_HOURS)
        if sas_ttl_hours > _MAX_SAS_TTL_HOURS:
            logger.warning(
                "SAS TTL %dh exceeds hard cap %dh. Capped.", sas_ttl_hours, _MAX_SAS_TTL_HOURS
            )
        self._client = self._make_client()

    def _make_client(self):
        try:
            from azure.identity import DefaultAzureCredential
            from azure.storage.blob import BlobServiceClient

            credential = DefaultAzureCredential()
            account_url = f"https://{self._account}.blob.core.windows.net"
            return BlobServiceClient(account_url=account_url, credential=credential)
        except ImportError as err:
            raise ImportError(
                "azure-storage-blob and azure-identity are required for Azure Blob deployment. "
                "Install with: pip install azure-storage-blob azure-identity"
            ) from err

    def _content_type(self, file_path: Path) -> str:
        return CONTENT_TYPES.get(file_path.suffix.lower(), "application/octet-stream")

    def ensure_container(self) -> None:
        """Create container if it doesn't exist. Public access is DISABLED."""
        from azure.core.exceptions import ResourceExistsError

        container_client = self._client.get_container_client(self._container)
        try:
            container_client.create_container(public_access=None)  # no public access
            logger.info("Created container: %s (private)", self._container)
        except ResourceExistsError:
            logger.debug("Container already exists: %s", self._container)

    def upload(
        self,
        file_path: Path,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> str:
        """Upload file to blob. Returns blob name."""
        blob_name = file_path.name
        content_type = self._content_type(file_path)
        size = file_path.stat().st_size

        from azure.storage.blob import ContentSettings

        container_client = self._client.get_container_client(self._container)
        blob_client = container_client.get_blob_client(blob_name)

        with file_path.open("rb") as data:
            blob_client.upload_blob(
                data,
                overwrite=True,
                content_settings=ContentSettings(content_type=content_type),
            )

        if progress_callback:
            progress_callback(
                size, size
            )  # Azure SDK doesn't expose chunk callbacks; signal complete

        logger.info(
            "Uploaded: %s/%s (%s, %d bytes)", self._container, blob_name, content_type, size
        )
        return blob_name

    @property
    def signing_deadline(self) -> datetime | None:
        """The UTC instant every SAS from this deployer expires, once prepared."""
        return self._deadline

    def prepare_signing(self, deadline: datetime, now: datetime | None = None) -> datetime:
        """Fix this publication's SAS deadline and fetch its delegation key.

        Returns the effective deadline: ``deadline`` floored to whole seconds,
        capped at ``now + sas_ttl_hours``, at ``now + 7 days - skew`` (so the key
        can still be backdated for clock skew without its window exceeding seven
        days or its expiry running past Azure's own ``now + 7 days``) and at the
        key's returned ``SignedExpiry``. Raises :class:`SigningWindowError` when
        less than :data:`MIN_SIGNING_WINDOW` would remain, when the key request
        fails, or when Azure returns no usable key expiry — before any SAS is
        signed.
        """
        now = (now or datetime.now(UTC)).astimezone(UTC)
        target = min(
            floor_to_second(deadline),
            floor_to_second(now + timedelta(hours=self._ttl_hours)),
            floor_to_second(now + _MAX_DELEGATION_KEY_LIFETIME - _CLOCK_SKEW_TOLERANCE),
        )
        if target - now < MIN_SIGNING_WINDOW:
            raise SigningWindowError("SAS deadline leaves too little time to publish")
        # Whole seconds: the SDK serialises key and SAS times to the second.
        start = floor_to_second(now - _CLOCK_SKEW_TOLERANCE)

        from azure.core.exceptions import AzureError

        try:
            udk = self._client.get_user_delegation_key(key_start_time=start, key_expiry_time=target)
        except AzureError as err:
            # The SDK's message names the account, never a credential.
            raise SigningWindowError(
                f"delegation key request failed: {type(err).__name__}"
            ) from err
        key_expiry = _key_time(getattr(udk, "signed_expiry", None))
        if key_expiry is None:
            raise SigningWindowError("delegation key returned no usable SignedExpiry")
        effective = min(target, floor_to_second(key_expiry))
        if effective - now < MIN_SIGNING_WINDOW:
            raise SigningWindowError("delegation key expires too soon to publish")
        if effective < target:
            logger.warning(
                "Delegation key expires %s, before the requested %s; SAS deadline lowered.",
                effective.isoformat(),
                target.isoformat(),
            )
        self._delegation_key = udk
        self._sas_start = start
        self._deadline = effective
        return effective

    def generate_sas_token(self, blob_name: str) -> str:
        """Generate a read SAS URL for a blob, expiring at :attr:`signing_deadline`."""
        from azure.storage.blob import BlobSasPermissions, generate_blob_sas

        if self._deadline is None:
            try:
                self.prepare_signing(datetime.now(UTC) + timedelta(hours=self._ttl_hours))
            except SigningWindowError as err:
                # Callers that never prepare (the API) classify the SDK error
                # itself, as they did before CORE #317; hand them the original.
                if err.__cause__ is not None:
                    raise err.__cause__ from None
                raise
        elif self._deadline <= datetime.now(UTC):
            raise SigningWindowError("SAS deadline has passed")

        sas = generate_blob_sas(
            account_name=self._account,
            container_name=self._container,
            blob_name=blob_name,
            user_delegation_key=self._delegation_key,
            permission=BlobSasPermissions(read=True),
            expiry=self._deadline,
            start=self._sas_start,
        )
        url = f"https://{self._account}.blob.core.windows.net/{self._container}/{blob_name}?{sas}"
        logger.debug("SAS token generated for %s (expires %s)", blob_name, self._deadline)
        return url

    # ── Write-once objects (DD-019 first-delivery anchor, board CORE #350) ──

    def read_object(self, name: str) -> bytes | None:
        """The blob's bytes, or None when it (or its container) does not exist."""
        from azure.core.exceptions import ResourceNotFoundError

        blob = self._client.get_container_client(self._container).get_blob_client(name)
        try:
            return blob.download_blob().readall()
        except ResourceNotFoundError:
            return None

    def object_exists(self, name: str) -> bool:
        from azure.core.exceptions import ResourceNotFoundError

        blob = self._client.get_container_client(self._container).get_blob_client(name)
        try:
            return bool(blob.exists())
        except ResourceNotFoundError:
            return False

    def create_object_if_absent(self, name: str, body: bytes) -> bool:
        """Create the blob only if absent (``overwrite=False`` sends ``If-None-Match: *``)."""
        from azure.core.exceptions import ResourceExistsError
        from azure.storage.blob import ContentSettings

        self.ensure_container()
        blob = self._client.get_container_client(self._container).get_blob_client(name)
        try:
            blob.upload_blob(
                body,
                overwrite=False,
                content_settings=ContentSettings(content_type="application/json"),
            )
        except ResourceExistsError:
            return False
        return True

    def delete_blobs(self, keep: frozenset[str] = frozenset()) -> int:
        """Delete every blob except names in ``keep``; the container stays. Returns count.

        RetentionEngine keeps the DD-019 first-delivery marker, so an expired
        engagement cannot be republished into a fresh window (board CORE #350).
        """
        container_client = self._client.get_container_client(self._container)
        deleted = 0
        for blob in container_client.list_blobs():
            if blob.name not in keep:
                container_client.delete_blob(blob.name)
                deleted += 1
        logger.info("RetentionEngine: deleted %d blobs from %s", deleted, self._container)
        return deleted

    def delete_container(self) -> None:
        """Delete the entire container. Used by RetentionEngine for 90-day cleanup."""
        container_client = self._client.get_container_client(self._container)
        container_client.delete_container()
        logger.info("RetentionEngine: deleted container %s", self._container)

    def upload_all(
        self,
        file_paths: list[Path],
        progress_callback: Callable[[str, int, int], None] | None = None,
    ) -> dict[str, str]:
        """Upload all files and return {local_path_str: sas_url}."""
        self.ensure_container()
        sas_urls = {}
        for fp in file_paths:
            cb = (
                (lambda b, t, fp=fp: progress_callback(fp.name, b, t))
                if progress_callback
                else None
            )
            blob_name = self.upload(fp, progress_callback=cb)
            sas_urls[str(fp)] = self.generate_sas_token(blob_name)
        return sas_urls


def _key_time(value: object) -> datetime | None:
    """A delegation key's SignedStart/SignedExpiry as an aware UTC datetime.

    azure-storage-blob hands these back as ``%Y-%m-%dT%H:%M:%SZ`` strings; a
    datetime is accepted too. Anything else is ``None`` so the caller fails
    closed rather than sign past a key it cannot date.
    """
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.utcoffset() is not None else None
    if isinstance(value, str):
        try:
            return parse_rfc3339(value)
        except ValueError:
            return None
    return None
