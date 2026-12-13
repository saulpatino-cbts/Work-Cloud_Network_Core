"""Cloud selection for the appliance's client-portal publisher.

The appliance API publishes an engagement's deliverables and a generated
``index.html`` to private object storage and hands back one time-limited signed
URL. Both clouds have had a deployer for this since Phase F
(:mod:`cna.delivery_portal.azure_blob_deployer`,
:mod:`cna.delivery_portal.s3_deployer`), but only the Azure one was ever wired
into ``apps/cna-api``'s ``/publish`` handler, so an AWS appliance had no portal
at all (the web tier disabled the control rather than fail — board CORE #70).

This module is the ONE place where that cloud is chosen. ``/publish`` asks for a
target and a publisher and never names a cloud itself, so a call site cannot
drift from the contract:

* :func:`resolve_portal_storage` is pure configuration. It reads
  ``CNA_APPLIANCE_CLOUD`` through the same normaliser the AI engine rules use
  (:func:`cna.ai_engine.chat_agent.resolve_appliance_cloud`, the Python half of
  ``lib/ai-engine-rules.ts``), validates the cloud's storage variable, and
  returns a :class:`PortalStorageTarget`. It loads no SDK, reads no credential
  and contacts no cloud, so the API can reject a misconfigured appliance with a
  503 before it queries anything.
* :func:`build_portal_publisher` turns that target into a live publisher,
  importing the cloud SDK lazily — older API images may not carry both.

**No new environment variable.** The AWS appliance already injects
``CNA_STORAGE_BUCKET`` and ``AWS_REGION`` into the api task, and its task role
already holds ``s3:GetObject``, ``s3:PutObject``, ``s3:DeleteObject`` and
``s3:ListBucket`` on that bucket plus ``kms:Decrypt``/``kms:GenerateDataKey`` on
the CMK. The runtime environment contract (``CLAUDE.md`` item 4) is unchanged.

**Credentials.** Neither path takes key material. Azure uses
``DefaultAzureCredential``; AWS uses boto3's default chain, which on the
appliance resolves the ECS task role. Nothing here reads an access key, and no
secret is accepted as an argument.

**The portal scope.** Azure publishes to a per-engagement container and AWS to
the matching ``portal-<engagement id>/`` key prefix inside the artifacts bucket
— the same scope ``apps/cna-web/lib/blob.ts`` deletes (``deleteContainer``
deletes that container on Azure and exactly that prefix on AWS), so engagement
teardown already cleans up both clouds. The scope is therefore the *exact*
string ``portal-<engagement id>``: nothing is case-folded and nothing is
truncated. Both of those are many-to-one, and the deleter applies neither, so
folding would let two engagements share one scope — the second publish
overwriting the first behind an already-issued signed URL — while leaving a
scope the deleter can never name, so retention would quietly never complete. An
engagement id that cannot make a valid scope is refused instead (422).

**Known AWS limitation, deliberately not papered over.** An S3 pre-signed URL
is signed with the caller's credentials, so it stops working when those
credentials expire even if its own expiry is later. The appliance's ECS task
role hands out ~6-hour sessions, so a 168-hour portal link on AWS is in
practice good for the remainder of the signing session, while an Azure user
delegation SAS really does last its TTL. Making the two equal needs a longer
signing identity or a CloudFront signed URL, which is an appliance-side change
and its own piece of work.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from cna.ai_engine.chat_agent import resolve_appliance_cloud

logger = logging.getLogger("cna.portal.publisher")

CLOUD_AWS = "aws"
CLOUD_AZURE = "azure"

APPLIANCE_CLOUD_ENV = "CNA_APPLIANCE_CLOUD"
AWS_BUCKET_ENV = "CNA_STORAGE_BUCKET"
AZURE_ACCOUNT_ENV = "AZURE_STORAGE_ACCOUNT_NAME"

#: Container name on Azure, key prefix on AWS. ``apps/cna-web/lib/blob.ts``
#: builds the same string when it tears an engagement's portal down.
PORTAL_SCOPE_PREFIX = "portal-"
#: Azure container names cap at 63 characters, so a longer scope is refused
#: rather than truncated. Engagement ids are cuids (~25 lowercase
#: alphanumerics), so this is a guard, not a routine path.
MAX_PORTAL_SCOPE_LENGTH = 63

#: Mirrors ``validateEngagement`` in ``apps/cna-web/lib/blob.ts``. Keeps a path
#: separator or dot segment out of the S3 key prefix and the container name.
#: ``fullmatch`` rather than ``match``: Python's ``$`` also matches before a
#: trailing newline, which the TypeScript regex does not, and a newline in a
#: key prefix forges a second line in this module's log output.
_ENGAGEMENT_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")

#: The resulting scope must also be a legal Azure container name. Byte for byte
#: the ``AZURE_CONTAINER`` rule of ``apps/cna-web/lib/storage.ts``: no ``--``,
#: no leading or trailing ``-``, lowercase, no ``_``. Checked on both clouds so
#: the two never diverge in what they will publish.
_PORTAL_SCOPE_RE = re.compile(r"(?!.*--)[a-z0-9][a-z0-9-]{1,61}[a-z0-9]")

#: Mirrors the Azure account check in ``apps/cna-web/lib/storage.ts``.
_AZURE_ACCOUNT_RE = re.compile(r"[a-z0-9]{3,24}")

#: Mirrors the S3 bucket check in ``apps/cna-web/lib/storage.ts``: a plain
#: general-purpose bucket NAME, never a URL, ARN, directory bucket, access-point
#: alias or Multi-Region Access Point.
_S3_BUCKET_RE = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
_S3_BUCKET_FORBIDDEN_SUBSTRINGS = ("..", ".-", "-.")
_S3_BUCKET_FORBIDDEN_PREFIXES = ("xn--", "sthree-", "amzn-s3-demo-")
_S3_BUCKET_FORBIDDEN_SUFFIXES = ("-s3alias", "--ol-s3", ".mrap", "--x-s3", "--table-s3")
_IPV4_RE = re.compile(r"^\d+\.\d+\.\d+\.\d+$")

#: The appliance task role deliberately holds no ``s3:PutBucketCors``, and the
#: shared artifacts bucket's CORS is not this code's to write: the CLI
#: deployer's per-run write replaces the whole CORS document with
#: ``AllowedOrigins: ["*"]``, which publishing one engagement's portal must
#: never do to a bucket every engagement shares. Nothing in the portal needs
#: it either — the index and its links are navigations and downloads over
#: signed URLs, not cross-origin requests.
APPLIANCE_CONFIGURES_BUCKET_CORS = False


class PortalStorageNotConfigured(RuntimeError):
    """The appliance's portal storage variable is missing or malformed."""


class InvalidPortalScope(ValueError):
    """The engagement id cannot be turned into a safe storage scope."""


def _is_valid_bucket(bucket: str) -> bool:
    return bool(
        _S3_BUCKET_RE.fullmatch(bucket)
        and not any(part in bucket for part in _S3_BUCKET_FORBIDDEN_SUBSTRINGS)
        and not bucket.startswith(_S3_BUCKET_FORBIDDEN_PREFIXES)
        and not bucket.endswith(_S3_BUCKET_FORBIDDEN_SUFFIXES)
        and not _IPV4_RE.fullmatch(bucket)
    )


def portal_scope(engagement_id: str) -> str:
    """Return the per-engagement portal scope: container name, or S3 key prefix.

    Always exactly ``portal-<engagement id>`` — the string
    ``apps/cna-web/lib/blob.ts`` deletes on teardown. Raises
    :class:`InvalidPortalScope` for an id that could escape its own scope,
    collide with another engagement's, or make a scope one of the two clouds
    would refuse.
    """
    if not _ENGAGEMENT_ID_RE.fullmatch(engagement_id or ""):
        raise InvalidPortalScope("Engagement id is not a valid portal storage scope")
    scope = f"{PORTAL_SCOPE_PREFIX}{engagement_id}"
    if len(scope) > MAX_PORTAL_SCOPE_LENGTH or not _PORTAL_SCOPE_RE.fullmatch(scope):
        raise InvalidPortalScope("Engagement id does not make a valid portal storage scope")
    return scope


@dataclass(frozen=True)
class PortalStorageTarget:
    """Where one engagement's portal is published. Configuration only."""

    cloud: str
    scope: str
    bucket: str = ""
    account: str = ""

    @property
    def storage_location(self) -> str:
        """The location recorded against the publication (never a signed URL)."""
        if self.cloud == CLOUD_AWS:
            return f"s3://{self.bucket}/{self.scope}"
        return f"https://{self.account}.blob.core.windows.net/{self.scope}"


def resolve_portal_storage(
    engagement_id: str, env: Mapping[str, str] | None = None
) -> PortalStorageTarget:
    """Resolve the portal storage target from the appliance's environment.

    Pure: no SDK import, no credential, no network. Raises
    :class:`PortalStorageNotConfigured` when the selected cloud's storage
    variable is absent or malformed, and :class:`InvalidPortalScope` when the
    engagement id is not a safe scope.
    """
    environment = os.environ if env is None else env
    scope = portal_scope(engagement_id)
    cloud = resolve_appliance_cloud(environment.get(APPLIANCE_CLOUD_ENV))
    # Not trimmed: apps/cna-web/lib/storage.ts does not trim either, and a value
    # one tier accepts and the other rejects is the drift this mirroring exists
    # to prevent.
    if cloud == CLOUD_AWS:
        bucket = environment.get(AWS_BUCKET_ENV) or ""
        if not _is_valid_bucket(bucket):
            raise PortalStorageNotConfigured(
                f"{AWS_BUCKET_ENV} must be a valid S3 bucket name on an AWS appliance."
            )
        return PortalStorageTarget(cloud=CLOUD_AWS, scope=scope, bucket=bucket)
    account = environment.get(AZURE_ACCOUNT_ENV) or ""
    if not _AZURE_ACCOUNT_RE.fullmatch(account):
        raise PortalStorageNotConfigured(
            f"{AZURE_ACCOUNT_ENV} must be a valid storage account name on an Azure appliance."
        )
    return PortalStorageTarget(cloud=CLOUD_AZURE, scope=scope, account=account)


class PortalPublisher(Protocol):
    """Upload deliverables, then publish the portal page and sign it once."""

    def upload_all(self, file_paths: list[Path]) -> dict[str, str]:
        """Upload each file and return ``{local path: signed download URL}``."""
        ...

    def publish_portal(self, portal_path: Path) -> str:
        """Upload the portal page and return its single time-limited URL."""
        ...


class _AzurePortalPublisher:
    """Azure Blob Storage: a private container per engagement, SAS per blob."""

    def __init__(self, account_name: str, container_name: str, ttl_hours: int) -> None:
        from cna.delivery_portal.azure_blob_deployer import AzureBlobDeployer

        self._deployer = AzureBlobDeployer(
            account_name=account_name,
            container_name=container_name,
            sas_ttl_hours=ttl_hours,
        )

    def upload_all(self, file_paths: list[Path]) -> dict[str, str]:
        return self._deployer.upload_all(file_paths)

    def publish_portal(self, portal_path: Path) -> str:
        return self._deployer.generate_sas_token(self._deployer.upload(portal_path))


class _S3PortalPublisher:
    """S3: the ``portal-<engagement id>/`` prefix of the artifacts bucket."""

    def __init__(self, bucket: str, prefix: str, ttl_hours: int) -> None:
        from cna.delivery_portal.s3_deployer import S3Deployer

        self._deployer = S3Deployer(
            bucket=bucket,
            prefix=prefix,
            presigned_ttl_seconds=ttl_hours * 3600,
            configure_cors_on_upload=APPLIANCE_CONFIGURES_BUCKET_CORS,
        )

    def upload_all(self, file_paths: list[Path]) -> dict[str, str]:
        return self._deployer.upload_all(file_paths)

    def publish_portal(self, portal_path: Path) -> str:
        return self._deployer.generate_presigned_url(self._deployer.upload(portal_path))


def build_portal_publisher(target: PortalStorageTarget, ttl_hours: int) -> PortalPublisher:
    """Build the publisher for an already-resolved ``target``.

    The cloud SDK is imported here, not at module import: an API image that
    carries only one cloud's SDK still serves every other endpoint.
    """
    if target.cloud == CLOUD_AWS:
        logger.info("Publishing portal to s3://%s/%s", target.bucket, target.scope)
        return _S3PortalPublisher(target.bucket, target.scope, ttl_hours)
    if target.cloud == CLOUD_AZURE:
        logger.info("Publishing portal to Azure container %s", target.scope)
        return _AzurePortalPublisher(target.account, target.scope, ttl_hours)
    # resolve_portal_storage cannot produce this, but a publisher that fell back
    # to one cloud on an unrecognised value would publish somewhere the caller
    # did not choose. Fail closed instead.
    raise PortalStorageNotConfigured("No portal publisher for the resolved appliance cloud.")
