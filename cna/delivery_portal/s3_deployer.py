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
  s3:PutObject         — upload deliverables, and create the write-once DD-019
                         first-delivery marker (conditional If-None-Match: *)
  s3:PutBucketCors     — CORS configuration; NOT needed when the caller passes
                         configure_cors_on_upload=False. The appliance API does,
                         because its task role deliberately holds no such grant
                         and a shared bucket's CORS is not one publish's to write
  s3:GetObject         — pre-signed URL generation; reading the first-delivery
                         marker and checking for an earlier portal page
  s3:DeleteObject      — retention cleanup (called by RetentionEngine)
  s3:ListBucket        — status checks
"""

from __future__ import annotations

import logging
import time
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

#: Attempts at a conditional create that S3 answers with 409 ConditionalRequestConflict.
_CONDITIONAL_WRITE_ATTEMPTS = 3

_MAX_PRESIGNED_TTL_SECONDS = 7 * 24 * 3600  # 7 days hard cap
_DEFAULT_PRESIGNED_TTL_SECONDS = 7 * 24 * 3600
#: Signing attempts allowed to land inside one clock second (see
#: :meth:`S3Deployer.generate_presigned_url`).
_EXACT_SIGNING_ATTEMPTS = 3


def _epoch_now() -> float:
    """The system clock botocore signs with; a seam for tests."""
    return time.time()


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
    absolute deadline: every URL expires at exactly that whole-second instant.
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

    def _expires_in(self, signing_second: int) -> int:
        """Seconds from ``signing_second`` (Unix, whole) to the prepared deadline."""
        if self._deadline is None:
            raise SigningWindowError("pre-signed URL deadline is not prepared")
        remaining = int(self._deadline.timestamp()) - signing_second
        if remaining < 1:
            raise SigningWindowError("pre-signed URL deadline has passed")
        if remaining > _MAX_PRESIGNED_TTL_SECONDS:
            raise SigningWindowError("pre-signed URL deadline is beyond the 7-day cap")
        return remaining

    def _sign(self, object_key: str, expires_in: int) -> str:
        return self._client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self._bucket, "Key": object_key},
            ExpiresIn=expires_in,
        )

    def generate_presigned_url(self, object_key: str) -> str:
        """Generate a pre-signed GET URL, expiring exactly at the prepared deadline if any.

        botocore stamps the signature with the whole second it signs in (SigV4
        ``X-Amz-Date``; SigV2 ``Expires = int(time.time() + ExpiresIn)``), read from
        the same system clock as :func:`time.time`. ``ExpiresIn`` is computed from
        that second, and the URL is kept only if the clock is still in it after
        signing — so the link dies at the deadline itself, the instant the page and
        the record show. A call that straddles a second boundary (for example, a
        role-session refresh) is signed again. The URL is never parsed to check:
        it is a bearer credential.
        """
        if self._deadline is None:
            url = self._sign(object_key, self._ttl)
            logger.debug("Pre-signed URL generated for %s (TTL: %ds)", object_key, self._ttl)
            return url
        for _ in range(_EXACT_SIGNING_ATTEMPTS):
            second = int(_epoch_now())
            expires_in = self._expires_in(second)
            url = self._sign(object_key, expires_in)
            if int(_epoch_now()) == second:
                logger.debug("Pre-signed URL generated for %s (TTL: %ds)", object_key, expires_in)
                return url
        raise SigningWindowError("could not sign a pre-signed URL to the exact deadline")

    # ── Write-once objects (DD-019 first-delivery anchor, board CORE #350) ──

    def _named_key(self, name: str) -> str:
        return f"{self._prefix}/{name}" if self._prefix else name

    @staticmethod
    def _error_code(err: Exception) -> str:
        return str(getattr(err, "response", {}).get("Error", {}).get("Code", ""))

    def read_object(self, name: str) -> bytes | None:
        """The object's bytes, or None when it does not exist."""
        from botocore.exceptions import ClientError

        try:
            response = self._client.get_object(Bucket=self._bucket, Key=self._named_key(name))
        except ClientError as err:
            if self._error_code(err) in {"NoSuchKey", "404", "NotFound"}:
                return None
            raise
        return response["Body"].read()

    def object_exists(self, name: str) -> bool:
        from botocore.exceptions import ClientError

        try:
            self._client.head_object(Bucket=self._bucket, Key=self._named_key(name))
        except ClientError as err:
            if self._error_code(err) in {"NoSuchKey", "404", "NotFound"}:
                return False
            raise
        return True

    def create_object_if_absent(self, name: str, body: bytes) -> bool:
        """Create the object only if absent (``If-None-Match: *``). False if it exists."""
        from botocore.exceptions import ClientError

        conflict: ClientError | None = None
        for _ in range(_CONDITIONAL_WRITE_ATTEMPTS):
            try:
                self._client.put_object(
                    Bucket=self._bucket,
                    Key=self._named_key(name),
                    Body=body,
                    ContentType="application/json",
                    IfNoneMatch="*",
                )
            except ClientError as err:
                code = self._error_code(err)
                if code in {"PreconditionFailed", "412"}:
                    return False
                # 409: a concurrent conditional write was in flight; S3 asks for a retry.
                if code != "ConditionalRequestConflict":
                    raise
                conflict = err
                continue
            return True
        assert conflict is not None
        raise conflict

    def delete_prefix(self, prefix: str, keep: frozenset[str] = frozenset()) -> int:
        """Delete all objects under prefix except names in ``keep``. Returns count deleted.

        RetentionEngine keeps the DD-019 first-delivery marker, so an expired
        engagement cannot be republished into a fresh window (board CORE #350).
        """
        paginator = self._client.get_paginator("list_objects_v2")
        deleted = 0
        for page in paginator.paginate(Bucket=self._bucket, Prefix=prefix):
            objects = [
                {"Key": obj["Key"]}
                for obj in page.get("Contents", [])
                if obj["Key"].rsplit("/", 1)[-1] not in keep
            ]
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
