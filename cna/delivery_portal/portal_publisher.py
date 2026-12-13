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

**The signed-URL lifetime problem, and what CORE #260 did about it.** An S3
pre-signed URL is signed with the caller's credentials, so it stops working
when those credentials expire even if its own expiry is later. The appliance's
ECS task role hands out ~6-hour sessions, so a 168-hour *direct* portal link
on AWS is in practice good only for the remainder of the signing session,
while an Azure user delegation SAS lasts its TTL but can never exceed 7 days.
Neither cloud can serve a 30-day object URL at all.

CORE #260 therefore stopped trying to make the object URL long-lived.
``upload_unsigned`` / ``publish_portal_unsigned`` publish the same objects
without signing anything, and the caller hands the client an **appliance** URL
carrying a signed portal access token. The appliance validates that token and
mints a short-lived SAS or pre-signed URL per request. The link lives 30 days;
the object credential lives minutes; and the same design works on both clouds,
which a CloudFront signed URL would not (Azure Front Door has no equivalent).

``upload_all`` / ``publish_portal`` keep signing directly and are unchanged:
``cna publish`` and workflow 320 are not appliance-mediated and have no 30-day
requirement.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import quote, urlsplit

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


#: Longest accepted appliance portal link base. A portal access token is well
#: under 300 characters; this bounds what can be baked into every link of a
#: generated ``index.html``.
MAX_PORTAL_LINK_BASE_LENGTH = 512

#: The path segment the appliance serves one deliverable under. The redirect
#: endpoint is ``<base>/d/<object name>``; ``<base>`` alone is the portal page.
PORTAL_OBJECT_PATH_SEGMENT = "d"

#: The one route on the appliance a portal link base may address. Mirrors
#: ``PORTAL_ROUTE_PREFIX`` in ``apps/cna-web/lib/portal-token.ts``, which is
#: what builds the value this module receives.
PORTAL_ROUTE_PATH_PREFIX = "/api/portal/"

#: ``<prefix>/<token>`` and nothing else. The token's own alphabet is
#: ``v1.<base64url>.<base64url>``, so a single segment of unreserved
#: characters is the whole of what a legitimate base can carry after the
#: prefix.
_PORTAL_LINK_PATH_RE = re.compile(r"^/api/portal/[A-Za-z0-9._~-]{1,900}$")


class InvalidPortalLinkBase(ValueError):
    """The caller-supplied appliance portal link base is not usable."""


def validate_portal_link_base(value: str) -> str:
    """Return ``value`` if it is a safe appliance portal link base.

    The base is supplied by the appliance's web tier over the authenticated
    internal API call, and it is baked into every link of the generated
    ``index.html``. It is still validated here rather than trusted: a malformed
    or attacker-influenced base would turn the delivered portal into an open
    redirect toward another origin, and the portal is the one artifact that
    leaves the appliance for an external client.

    HTTPS only, no credentials in the authority, no query, no fragment, no
    whitespace or control characters, no trailing slash, and bounded length.
    """
    if not value or len(value) > MAX_PORTAL_LINK_BASE_LENGTH:
        raise InvalidPortalLinkBase("Portal link base is missing or too long.")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise InvalidPortalLinkBase("Portal link base contains whitespace or control characters.")
    parsed = urlsplit(value)
    if parsed.scheme != "https":
        raise InvalidPortalLinkBase("Portal link base must be an https URL.")
    if not parsed.hostname or parsed.username or parsed.password:
        raise InvalidPortalLinkBase("Portal link base must be a plain https origin and path.")
    if parsed.query or parsed.fragment:
        raise InvalidPortalLinkBase("Portal link base must carry no query string or fragment.")
    if not parsed.path or parsed.path.endswith("/"):
        raise InvalidPortalLinkBase("Portal link base must be a path without a trailing slash.")
    # A dot segment would let the deliverable links climb out of the token's
    # own path and address another endpoint of the appliance.
    if any(part in (".", "..") for part in parsed.path.split("/")):
        raise InvalidPortalLinkBase("Portal link base must not contain a dot segment.")
    # The path must address the redirect endpoint and only it. Host trust
    # rests on the authenticated internal API call (``CNA_API_TOKEN``), but the
    # PATH is pinned here as well: the base is baked into every link of a page
    # that leaves the appliance for an external client, so a base pointing at
    # any other route — a sign-in page, an authenticated API — would turn the
    # delivered portal into a link farm aimed at the appliance's own surface.
    if not _PORTAL_LINK_PATH_RE.fullmatch(parsed.path):
        raise InvalidPortalLinkBase(
            f"Portal link base path must be {PORTAL_ROUTE_PATH_PREFIX}<token>."
        )
    return value


def portal_object_link(link_base: str, object_name: str) -> str:
    """Build the appliance URL that serves one portal object.

    ``object_name`` is percent-encoded whole — it is a single path segment, so
    a ``/`` in it must not become a separator.
    """
    encoded = quote(object_name, safe="")
    return f"{link_base}/{PORTAL_OBJECT_PATH_SEGMENT}/{encoded}"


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
    """Upload deliverables, then publish the portal page.

    Two modes, and a publisher implements both (board CORE #260):

    * **Direct** — ``upload_all`` / ``publish_portal`` sign every object as
      they go. The client resolves those URLs against cloud storage, so their
      lifetime is the storage platform's, capped at 7 days on Azure and in
      practice at the signing session (~6 hours) on the appliance's AWS task
      role. This is what ``cna publish`` and workflow 320 use, unchanged.
    * **Appliance-mediated** — ``upload_unsigned`` / ``publish_portal_unsigned``
      upload the same objects and sign **nothing**. The caller publishes
      appliance URLs instead, and the appliance mints a short-lived object
      credential per request after validating a portal access token. Nothing
      long-lived is signed here, so no signing credential is spent on a URL
      nobody will use.
    """

    def upload_all(self, file_paths: list[Path]) -> dict[str, str]:
        """Upload each file and return ``{local path: signed download URL}``."""
        ...

    def publish_portal(self, portal_path: Path) -> str:
        """Upload the portal page and return its single time-limited URL."""
        ...

    def upload_unsigned(self, file_paths: list[Path]) -> dict[str, str]:
        """Upload each file and return ``{local path: object name in scope}``.

        The name is relative to the engagement's portal scope on both clouds —
        the blob name inside the Azure container, and the key *after* the
        ``portal-<id>/`` prefix on S3 — because that is the one identifier the
        appliance's redirect endpoint can use on either cloud.
        """
        ...

    def publish_portal_unsigned(self, portal_path: Path) -> str:
        """Upload the portal page and return its object name in scope."""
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

    def upload_unsigned(self, file_paths: list[Path]) -> dict[str, str]:
        # upload_all() calls this itself; the unsigned path must too, or the
        # first publication into a new engagement writes into no container.
        self._deployer.ensure_container()
        return {str(fp): self._deployer.upload(fp) for fp in file_paths}

    def publish_portal_unsigned(self, portal_path: Path) -> str:
        self._deployer.ensure_container()
        return self._deployer.upload(portal_path)


class _S3PortalPublisher:
    """S3: the ``portal-<engagement id>/`` prefix of the artifacts bucket."""

    def __init__(self, bucket: str, prefix: str, ttl_hours: int) -> None:
        from cna.delivery_portal.s3_deployer import S3Deployer

        self._prefix = prefix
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

    def _name_in_scope(self, object_key: str) -> str:
        """Strip the ``portal-<id>/`` prefix S3 keys carry and Azure names do not.

        Fails closed rather than returning a name outside the scope: the
        appliance's redirect endpoint rebuilds the key from scope and name, so
        a name that did not come from this scope would address another object.
        """
        if not self._prefix:
            return object_key
        marker = f"{self._prefix}/"
        if not object_key.startswith(marker):
            raise PortalStorageNotConfigured(
                "S3 returned an object key outside the engagement's portal scope."
            )
        return object_key[len(marker) :]

    def upload_unsigned(self, file_paths: list[Path]) -> dict[str, str]:
        return {str(fp): self._name_in_scope(self._deployer.upload(fp)) for fp in file_paths}

    def publish_portal_unsigned(self, portal_path: Path) -> str:
        return self._name_in_scope(self._deployer.upload(portal_path))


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
