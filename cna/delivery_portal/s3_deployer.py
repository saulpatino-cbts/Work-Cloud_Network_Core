"""Phase F — S3 Deployer.

Uploads all engagement deliverables to an S3 bucket and generates
pre-signed download URLs with configurable TTL.

Design contracts:
  - Content-type headers set per file extension (Gap #14)
  - CORS configuration applied to bucket on every publish run (Gap #13), unless
    the caller owns the bucket's CORS and opts out (``configure_cors_on_upload``)
  - Pre-signed URL TTL is configurable with a hard cap of 7 days (Gap #11)
  - Upload progress reported via callback (Gap #15)
  - Credentials from environment / instance profile / STS — never hardcoded

Required IAM permissions for CNA-Publish role:
  s3:PutObject         — upload deliverables
  s3:PutBucketCors     — CORS configuration; NOT needed when the caller passes
                         configure_cors_on_upload=False. The appliance API does,
                         because its task role deliberately holds no such grant
                         and a shared bucket's CORS is not one publish's to write
  s3:GetObject         — pre-signed URL generation
  s3:DeleteObject      — retention cleanup (called by RetentionEngine)
  s3:ListBucket        — status checks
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
)
from cna.delivery_portal.portal_generator import CONTENT_TYPES

logger = logging.getLogger("cna.portal.s3")

_MAX_PRESIGNED_TTL_SECONDS = 7 * 24 * 3600  # 7 days hard cap
_DEFAULT_PRESIGNED_TTL_SECONDS = 7 * 24 * 3600
#: Seconds held back from ``ExpiresIn`` against a deadline. SigV4 counts from
#: ``X-Amz-Date``, the moment boto3 signs, which can trail the ``now`` used here
#: — most when it refreshes a near-expiry role session first. Never parsing the
#: signed URL to check is deliberate: it is a bearer credential.
_DEADLINE_SAFETY_SECONDS = 30
# The CLI publishes to a bucket it owns, so it keeps configuring CORS per run.
_DEFAULT_CONFIGURE_CORS_ON_UPLOAD = True

_CORS_CONFIGURATION = {
    "CORSRules": [
        {
            "AllowedHeaders": ["*"],
            "AllowedMethods": ["GET"],
            "AllowedOrigins": ["*"],
            "ExposeHeaders": ["ETag", "Content-Disposition"],
            "MaxAgeSeconds": 3600,
        }
    ]
}


class S3Deployer:
    """Uploads deliverables to S3 and generates pre-signed URLs.

    By default each URL gets ``ExpiresIn = presigned_ttl_seconds`` from its own
    signing time, exactly as before. A caller that calls :meth:`prepare_signing`
    (``cna publish run``, board CORE #317) instead gets every URL signed to one
    absolute deadline: ``ExpiresIn`` is the whole seconds left until it.
    """

    # Class-level defaults so an instance built without ``__init__`` still has them.
    _configure_cors_on_upload = _DEFAULT_CONFIGURE_CORS_ON_UPLOAD
    _deadline: datetime | None = None

    def __init__(
        self,
        bucket: str,
        prefix: str = "",
        region: str = "us-east-1",
        presigned_ttl_seconds: int = _DEFAULT_PRESIGNED_TTL_SECONDS,
        configure_cors_on_upload: bool = _DEFAULT_CONFIGURE_CORS_ON_UPLOAD,
    ):
        self._bucket = bucket
        self._configure_cors_on_upload = configure_cors_on_upload
        self._prefix = prefix.rstrip("/")
        self._region = region
        self._ttl = min(presigned_ttl_seconds, _MAX_PRESIGNED_TTL_SECONDS)
        if presigned_ttl_seconds > _MAX_PRESIGNED_TTL_SECONDS:
            logger.warning(
                "Requested TTL %ds exceeds hard cap %ds. Capped at %ds.",
                presigned_ttl_seconds,
                _MAX_PRESIGNED_TTL_SECONDS,
                self._ttl,
            )
        self._client = self._make_client()

    @staticmethod
    def _make_client():
        try:
            import boto3

            return boto3.client("s3")
        except ImportError as err:
            raise ImportError(
                "boto3 is required for S3 deployment. Install with: pip install boto3"
            ) from err

    def _object_key(self, file_path: Path) -> str:
        return f"{self._prefix}/{file_path.name}" if self._prefix else file_path.name

    def _content_type(self, file_path: Path) -> str:
        return CONTENT_TYPES.get(file_path.suffix.lower(), "application/octet-stream")

    def configure_cors(self) -> None:
        """Apply CORS configuration to the bucket (required for browser downloads)."""
        self._client.put_bucket_cors(
            Bucket=self._bucket,
            CORSConfiguration=_CORS_CONFIGURATION,
        )
        logger.info("CORS configured on bucket: %s", self._bucket)

    def upload(
        self,
        file_path: Path,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> str:
        """Upload a single file. Returns S3 object key.

        progress_callback(bytes_transferred, total_bytes) called during upload.
        """
        key = self._object_key(file_path)
        content_type = self._content_type(file_path)
        size = file_path.stat().st_size

        extra_args = {"ContentType": content_type}

        if progress_callback:
            from boto3.s3.transfer import TransferConfig

            config = TransferConfig(multipart_threshold=8 * 1024 * 1024)

            def _callback(bytes_amount: int):
                progress_callback(bytes_amount, size)

            self._client.upload_file(
                str(file_path),
                self._bucket,
                key,
                ExtraArgs=extra_args,
                Callback=_callback,
                Config=config,
            )
        else:
            self._client.upload_file(
                str(file_path),
                self._bucket,
                key,
                ExtraArgs=extra_args,
            )

        logger.info("Uploaded: s3://%s/%s (%s, %d bytes)", self._bucket, key, content_type, size)
        return key

    @property
    def signing_deadline(self) -> datetime | None:
        """The UTC instant every URL from this deployer expires, once prepared."""
        return self._deadline

    def prepare_signing(self, deadline: datetime, now: datetime | None = None) -> datetime:
        """Fix the one deadline every later pre-signed URL expires at.

        Returns ``deadline`` floored to whole seconds and capped at
        ``now + presigned_ttl_seconds`` (itself within SigV4's 7 days). A URL
        signed with temporary credentials still dies with them, which is why a
        caller that knows its session end passes it as the deadline.
        """
        now = (now or datetime.now(UTC)).astimezone(UTC)
        effective = min(
            floor_to_second(deadline),
            floor_to_second(now + timedelta(seconds=self._ttl)),
        )
        if effective - now < MIN_SIGNING_WINDOW:
            raise SigningWindowError("pre-signed URL deadline leaves too little time to publish")
        self._deadline = effective
        return effective

    def _expires_in(self, now: datetime | None = None) -> int:
        if self._deadline is None:
            return self._ttl
        now = (now or datetime.now(UTC)).astimezone(UTC)
        # Floor, minus a margin: a URL may die a little early, never late.
        remaining = int((self._deadline - now).total_seconds()) - _DEADLINE_SAFETY_SECONDS
        if remaining < 1:
            raise SigningWindowError("pre-signed URL deadline has passed")
        return min(remaining, _MAX_PRESIGNED_TTL_SECONDS)

    def generate_presigned_url(self, object_key: str) -> str:
        """Generate a pre-signed GET URL, expiring at the prepared deadline if any."""
        expires_in = self._expires_in()
        url = self._client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self._bucket, "Key": object_key},
            ExpiresIn=expires_in,
        )
        logger.debug("Pre-signed URL generated for %s (TTL: %ds)", object_key, expires_in)
        return url

    def delete_prefix(self, prefix: str) -> int:
        """Delete all objects under prefix. Used by RetentionEngine. Returns count deleted."""
        paginator = self._client.get_paginator("list_objects_v2")
        deleted = 0
        for page in paginator.paginate(Bucket=self._bucket, Prefix=prefix):
            objects = [{"Key": obj["Key"]} for obj in page.get("Contents", [])]
            if objects:
                self._client.delete_objects(
                    Bucket=self._bucket,
                    Delete={"Objects": objects, "Quiet": True},
                )
                deleted += len(objects)
        logger.info(
            "RetentionEngine: deleted %d objects under s3://%s/%s", deleted, self._bucket, prefix
        )
        return deleted

    def upload_all(
        self,
        file_paths: list[Path],
        progress_callback: Callable[[str, int, int], None] | None = None,
    ) -> dict[str, str]:
        """Upload all files and return {local_path_str: presigned_url}.

        progress_callback(filename, bytes_transferred, total_bytes)

        CORS is configured first only when this deployer owns the bucket's CORS.
        ``put_bucket_cors`` replaces the whole document with
        ``AllowedOrigins: ["*"]``, so a caller publishing into a bucket it
        shares passes ``configure_cors_on_upload=False`` and then needs no
        s3:PutBucketCors grant at all.
        """
        if self._configure_cors_on_upload:
            self.configure_cors()
        signed_urls = {}
        for fp in file_paths:
            cb = (
                (lambda b, t, fp=fp: progress_callback(fp.name, b, t))
                if progress_callback
                else None
            )
            key = self.upload(fp, progress_callback=cb)
            signed_urls[str(fp)] = self.generate_presigned_url(key)
        return signed_urls
