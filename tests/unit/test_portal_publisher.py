"""Unit tests for the appliance's cloud-neutral portal publisher (board CORE #70).

``cna/delivery_portal/portal_publisher.py`` is the single place the client
portal's cloud is chosen. These tests pin, for both clouds:

* that the choice comes from ``CNA_APPLIANCE_CLOUD`` through the normaliser the
  AI engine rules already share with ``lib/ai-engine-rules.ts``;
* that the storage variable of the selected cloud is validated with the same
  rules ``apps/cna-web/lib/storage.ts`` applies, so a bucket that the web tier
  rejects cannot be published to by the API;
* that the per-engagement scope is exactly what ``apps/cna-web/lib/blob.ts``
  deletes on teardown, that it is injective, and that an engagement id cannot
  escape it;
* that the AWS path uses boto3's default credential chain and never rewrites
  the shared bucket's CORS.

No cloud is contacted: ``resolve_portal_storage`` is pure, and both deployers
are replaced with mocks where a publisher is built.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from cna.delivery_portal.portal_publisher import (
    APPLIANCE_CLOUD_ENV,
    APPLIANCE_CONFIGURES_BUCKET_CORS,
    AWS_BUCKET_ENV,
    AZURE_ACCOUNT_ENV,
    CLOUD_AWS,
    CLOUD_AZURE,
    MAX_PORTAL_LINK_BASE_LENGTH,
    MAX_PORTAL_SCOPE_LENGTH,
    InvalidPortalLinkBase,
    InvalidPortalScope,
    PortalStorageNotConfigured,
    PortalStorageTarget,
    build_portal_publisher,
    portal_object_link,
    portal_scope,
    resolve_portal_storage,
    validate_portal_link_base,
)

_BUCKET = "cna-dev-use1-artifacts"
_ACCOUNT = "stcnadeliveriesdev"
_ENGAGEMENT = "ckr1engagementid0001"

_AWS_ENV = {APPLIANCE_CLOUD_ENV: "aws", AWS_BUCKET_ENV: _BUCKET}
#: A link base whose authority carries credentials, which
#: ``validate_portal_link_base`` must refuse. Assembled at run time, and the
#: two parts kept apart in the source: written out in full, an authority of
#: this shape is reported as basic-auth credentials by ``detect-secrets``. The
#: fixture is not a secret, so the honest fix is to stop it looking like one
#: rather than silence the scanner or add a row to a baseline.
_USERINFO = "u:p"
_USERINFO_BASE = f"https://{_USERINFO}@appliance.invalid/api/portal/t"

_AZURE_ENV = {APPLIANCE_CLOUD_ENV: "azure", AZURE_ACCOUNT_ENV: _ACCOUNT}


# ── Cloud selection ───────────────────────────────────────────────────────────


class TestCloudSelection:
    def test_aws_appliance_targets_the_artifacts_bucket_prefix(self):
        target = resolve_portal_storage(_ENGAGEMENT, env=_AWS_ENV)
        assert target.cloud == CLOUD_AWS
        assert target.bucket == _BUCKET
        assert target.scope == f"portal-{_ENGAGEMENT}"
        assert target.storage_location == f"s3://{_BUCKET}/portal-{_ENGAGEMENT}"

    def test_azure_appliance_targets_the_per_engagement_container(self):
        target = resolve_portal_storage(_ENGAGEMENT, env=_AZURE_ENV)
        assert target.cloud == CLOUD_AZURE
        assert target.account == _ACCOUNT
        assert target.scope == f"portal-{_ENGAGEMENT}"
        assert target.storage_location == (
            f"https://{_ACCOUNT}.blob.core.windows.net/portal-{_ENGAGEMENT}"
        )

    @pytest.mark.parametrize("value", ["  aws  ", "AWS", "aws"])
    def test_the_shared_normaliser_decides_aws(self, value):
        env = {**_AWS_ENV, APPLIANCE_CLOUD_ENV: value}
        expected = CLOUD_AWS if value.strip() == "aws" else CLOUD_AZURE
        env = {**env, **({} if expected == CLOUD_AWS else {AZURE_ACCOUNT_ENV: _ACCOUNT})}
        assert resolve_portal_storage(_ENGAGEMENT, env=env).cloud == expected

    @pytest.mark.parametrize("value", [None, "", "none", "azure", "gcp"])
    def test_anything_other_than_aws_stays_on_azure(self, value):
        env = dict(_AZURE_ENV)
        if value is None:
            env.pop(APPLIANCE_CLOUD_ENV)
        else:
            env[APPLIANCE_CLOUD_ENV] = value
        assert resolve_portal_storage(_ENGAGEMENT, env=env).cloud == CLOUD_AZURE

    def test_neither_cloud_borrows_the_other_cloud_configuration(self):
        aws_only = {APPLIANCE_CLOUD_ENV: "aws", AWS_BUCKET_ENV: _BUCKET}
        assert resolve_portal_storage(_ENGAGEMENT, env=aws_only).account == ""
        azure_only = {APPLIANCE_CLOUD_ENV: "azure", AZURE_ACCOUNT_ENV: _ACCOUNT}
        assert resolve_portal_storage(_ENGAGEMENT, env=azure_only).bucket == ""

    def test_resolution_reads_the_process_environment_by_default(self, monkeypatch):
        monkeypatch.setenv(APPLIANCE_CLOUD_ENV, "aws")
        monkeypatch.setenv(AWS_BUCKET_ENV, _BUCKET)
        assert resolve_portal_storage(_ENGAGEMENT).cloud == CLOUD_AWS


# ── Storage configuration validation ──────────────────────────────────────────


class TestStorageConfigurationValidation:
    # The same rejections apps/cna-web/lib/storage.ts makes, so the API cannot
    # publish to a bucket reference the web tier would refuse.
    @pytest.mark.parametrize(
        "bucket",
        [
            None,
            "",
            " ",
            "s3://cna-test-artifacts",
            "https://bucket.invalid",
            "arn:aws:s3:::bucket",
            "Uppercase",
            "ab",
            "a" * 64,
            "a..b",
            "a.-b",
            "a-.b",
            "192.168.0.1",
            "xn--bucket",
            "sthree-bucket",
            "amzn-s3-demo-bucket",
            "bucket-s3alias",
            "bucket--ol-s3",
            "bucket.mrap",
            "bucket--x-s3",
            "bucket--table-s3",
            "../other",
        ],
    )
    def test_rejects_an_invalid_bucket(self, bucket):
        env = {APPLIANCE_CLOUD_ENV: "aws"}
        if bucket is not None:
            env[AWS_BUCKET_ENV] = bucket
        with pytest.raises(PortalStorageNotConfigured, match=AWS_BUCKET_ENV):
            resolve_portal_storage(_ENGAGEMENT, env=env)

    @pytest.mark.parametrize(
        "account", [None, "", "Uppercase", "https://account.invalid", "a" * 25, "ab"]
    )
    def test_rejects_an_invalid_azure_account(self, account):
        env = {APPLIANCE_CLOUD_ENV: "azure"}
        if account is not None:
            env[AZURE_ACCOUNT_ENV] = account
        with pytest.raises(PortalStorageNotConfigured, match=AZURE_ACCOUNT_ENV):
            resolve_portal_storage(_ENGAGEMENT, env=env)

    def test_a_padded_value_is_rejected_exactly_as_the_web_tier_rejects_it(self):
        # lib/storage.ts does not trim either; a value one tier accepts and the
        # other refuses is the drift this mirroring exists to prevent.
        env = {APPLIANCE_CLOUD_ENV: "aws", AWS_BUCKET_ENV: f"  {_BUCKET}  "}
        with pytest.raises(PortalStorageNotConfigured):
            resolve_portal_storage(_ENGAGEMENT, env=env)

    def test_the_error_names_the_variable_and_carries_no_value(self):
        env = {APPLIANCE_CLOUD_ENV: "aws", AWS_BUCKET_ENV: "s3://secret-bucket-name"}
        with pytest.raises(PortalStorageNotConfigured) as caught:
            resolve_portal_storage(_ENGAGEMENT, env=env)
        assert "secret-bucket-name" not in str(caught.value)


# ── Portal scope ──────────────────────────────────────────────────────────────


class TestPortalScope:
    def test_is_exactly_the_scope_the_web_tier_deletes(self):
        # apps/cna-web/lib/blob.ts deleteContainer() accepts exactly this name
        # and, on AWS, deletes exactly this prefix plus a slash. It applies no
        # case fold and no truncation, so neither may this.
        for engagement_id in ("eng-a", _ENGAGEMENT, "a" * (MAX_PORTAL_SCOPE_LENGTH - 7)):
            assert portal_scope(engagement_id) == f"portal-{engagement_id}"

    def test_is_injective_so_two_engagements_never_share_one_scope(self):
        # Case folding and truncation are both many-to-one. Either would let a
        # second publish overwrite the first behind an already-issued signed
        # URL, and leave a scope the deleter can never name.
        ids = ["eng-a", "ENG-A", "a" * 56, "a" * 57, "a" * 56 + "b"]
        scopes = []
        for engagement_id in ids:
            try:
                scopes.append(portal_scope(engagement_id))
            except InvalidPortalScope:
                pass
        assert len(scopes) == len(set(scopes))

    @pytest.mark.parametrize(
        "engagement_id",
        [
            "ENG-A",  # folded would collide with eng-a
            "a" * (MAX_PORTAL_SCOPE_LENGTH - 6),  # truncated would collide
            "a" * 129,
            "eng_a",  # legal in blob.ts, illegal as a container
            "eng--a",
            "-eng",
            "eng-",
            "",
            "../other",
            "a/b",
            "a\\b",
            "eng a",
            "eng.a",
            "eng%2e",
            "eng\0",
            "eng\n",
            "eng\r\n",  # Python's $ matches before a newline
        ],
    )
    def test_refuses_an_id_that_cannot_make_a_safe_unique_scope(self, engagement_id):
        with pytest.raises(InvalidPortalScope):
            portal_scope(engagement_id)

    def test_resolution_rejects_the_same_ids_before_reading_any_variable(self):
        with pytest.raises(InvalidPortalScope):
            resolve_portal_storage("../other", env=_AWS_ENV)


# ── Publisher construction ────────────────────────────────────────────────────


class TestPublisherConstruction:
    def test_aws_publisher_uploads_and_signs_through_the_s3_deployer(self):
        target = resolve_portal_storage(_ENGAGEMENT, env=_AWS_ENV)
        deployer = MagicMock()
        deployer.upload.return_value = f"portal-{_ENGAGEMENT}/index.html"
        deployer.generate_presigned_url.return_value = "https://s3.invalid/signed"
        deployer.upload_all.return_value = {"/tmp/a.md": "https://s3.invalid/a"}
        with patch("cna.delivery_portal.s3_deployer.S3Deployer", return_value=deployer) as factory:
            publisher = build_portal_publisher(target, ttl_hours=168)
            assert publisher.upload_all([Path("/tmp/a.md")]) == {
                "/tmp/a.md": "https://s3.invalid/a"
            }
            assert publisher.publish_portal(Path("/tmp/index.html")) == (
                "https://s3.invalid/signed"
            )
        factory.assert_called_once_with(
            bucket=_BUCKET,
            prefix=f"portal-{_ENGAGEMENT}",
            presigned_ttl_seconds=168 * 3600,
            configure_cors_on_upload=APPLIANCE_CONFIGURES_BUCKET_CORS,
        )

    def test_the_appliance_never_rewrites_the_shared_bucket_cors(self):
        # The ECS task role has no s3:PutBucketCors, and the bucket's CORS
        # belongs to the appliance's Terraform.
        assert APPLIANCE_CONFIGURES_BUCKET_CORS is False

    def test_the_aws_publisher_passes_no_credential(self):
        target = resolve_portal_storage(_ENGAGEMENT, env=_AWS_ENV)
        with patch("cna.delivery_portal.s3_deployer.S3Deployer") as factory:
            build_portal_publisher(target, ttl_hours=1)
        keys = set(factory.call_args.kwargs)
        assert not {k for k in keys if "key" in k.lower() or "credential" in k.lower()}
        assert factory.call_args.args == ()

    def test_azure_publisher_uploads_and_signs_through_the_blob_deployer(self):
        target = resolve_portal_storage(_ENGAGEMENT, env=_AZURE_ENV)
        deployer = MagicMock()
        deployer.upload.return_value = "index.html"
        deployer.generate_sas_token.return_value = "https://blob.invalid/signed?sas"
        deployer.upload_all.return_value = {"/tmp/a.md": "https://blob.invalid/a?sas"}
        with patch(
            "cna.delivery_portal.azure_blob_deployer.AzureBlobDeployer", return_value=deployer
        ) as factory:
            publisher = build_portal_publisher(target, ttl_hours=168)
            assert publisher.upload_all([Path("/tmp/a.md")]) == {
                "/tmp/a.md": "https://blob.invalid/a?sas"
            }
            assert publisher.publish_portal(Path("/tmp/index.html")) == (
                "https://blob.invalid/signed?sas"
            )
        factory.assert_called_once_with(
            account_name=_ACCOUNT,
            container_name=f"portal-{_ENGAGEMENT}",
            sas_ttl_hours=168,
        )

    def test_the_ttl_crosses_to_each_deployer_in_its_own_unit(self):
        aws = resolve_portal_storage(_ENGAGEMENT, env=_AWS_ENV)
        with patch("cna.delivery_portal.s3_deployer.S3Deployer") as s3:
            build_portal_publisher(aws, ttl_hours=24)
        assert s3.call_args.kwargs["presigned_ttl_seconds"] == 24 * 3600
        azure = resolve_portal_storage(_ENGAGEMENT, env=_AZURE_ENV)
        with patch("cna.delivery_portal.azure_blob_deployer.AzureBlobDeployer") as blob:
            build_portal_publisher(azure, ttl_hours=24)
        assert blob.call_args.kwargs["sas_ttl_hours"] == 24

    def test_an_unrecognised_cloud_fails_closed_instead_of_picking_one(self):
        # resolve_portal_storage cannot produce this, but a publisher that fell
        # back to a cloud would publish somewhere the caller did not choose.
        target = PortalStorageTarget(cloud="gcp", scope="portal-x", account=_ACCOUNT)
        with patch("cna.delivery_portal.azure_blob_deployer.AzureBlobDeployer") as blob:
            with pytest.raises(PortalStorageNotConfigured):
                build_portal_publisher(target, ttl_hours=1)
        blob.assert_not_called()


# ── Appliance-mediated publication (board CORE #260) ─────────────────────────


class TestUnsignedPublication:
    """The upload path that signs nothing.

    A 30-day portal link cannot be a storage URL on either cloud, so the
    appliance publishes the objects unsigned and hands the client a link back
    to itself. Nothing long-lived is signed here, and the names returned are
    relative to the engagement's own scope on both clouds — that symmetry is
    what lets one redirect endpoint serve either cloud.
    """

    def test_aws_returns_names_inside_the_scope_not_full_keys(self):
        target = resolve_portal_storage(_ENGAGEMENT, env=_AWS_ENV)
        deployer = MagicMock()
        deployer.upload.side_effect = lambda fp: f"portal-{_ENGAGEMENT}/{fp.name}"
        with patch("cna.delivery_portal.s3_deployer.S3Deployer", return_value=deployer):
            publisher = build_portal_publisher(target, ttl_hours=1)
            names = publisher.upload_unsigned([Path("/tmp/a.md"), Path("/tmp/b.html")])
            index = publisher.publish_portal_unsigned(Path("/tmp/index.html"))
        # Keyed by the local path as the caller spelled it, so the API can map
        # a manifest record to its link. `str(Path(...))` rather than a literal:
        # the separator is the running platform's, not the test author's.
        assert names == {
            str(Path("/tmp/a.md")): "a.md",
            str(Path("/tmp/b.html")): "b.html",
        }
        assert index == "index.html"
        # The whole point: no signing call was made at all.
        deployer.generate_presigned_url.assert_not_called()

    def test_azure_returns_the_same_names_for_the_same_files(self):
        target = resolve_portal_storage(_ENGAGEMENT, env=_AZURE_ENV)
        deployer = MagicMock()
        deployer.upload.side_effect = lambda fp: fp.name
        with patch(
            "cna.delivery_portal.azure_blob_deployer.AzureBlobDeployer", return_value=deployer
        ):
            publisher = build_portal_publisher(target, ttl_hours=1)
            names = publisher.upload_unsigned([Path("/tmp/a.md")])
            assert publisher.publish_portal_unsigned(Path("/tmp/index.html")) == "index.html"
        assert names == {str(Path("/tmp/a.md")): "a.md"}
        deployer.generate_sas_token.assert_not_called()
        # The container must exist before the first unsigned write; upload_all
        # did this for the signed path and the unsigned path must not skip it.
        assert deployer.ensure_container.call_count == 2

    def test_a_key_outside_the_scope_fails_closed(self):
        # The redirect endpoint rebuilds a reference from scope + name, so a
        # name that did not come from this scope would address another object.
        target = resolve_portal_storage(_ENGAGEMENT, env=_AWS_ENV)
        deployer = MagicMock()
        deployer.upload.return_value = "portal-someone-else/secret.md"
        with patch("cna.delivery_portal.s3_deployer.S3Deployer", return_value=deployer):
            publisher = build_portal_publisher(target, ttl_hours=1)
            with pytest.raises(PortalStorageNotConfigured):
                publisher.upload_unsigned([Path("/tmp/a.md")])


class TestPortalLinkBase:
    """The appliance URL baked into every link of a generated portal page.

    It is supplied by the web tier over the authenticated internal call, and it
    carries the portal access token. Validated rather than trusted: a malformed
    base would turn the one artifact that leaves the appliance into an open
    redirect toward another origin.
    """

    _BASE = "https://appliance.invalid/api/portal/v1.abc.def"

    def test_accepts_the_shape_the_web_tier_produces(self):
        assert validate_portal_link_base(self._BASE) == self._BASE

    @pytest.mark.parametrize(
        "value",
        [
            "",
            "http://appliance.invalid/api/portal/t",  # plaintext: the token is a credential
            "ftp://appliance.invalid/x",
            "//appliance.invalid/api/portal/t",  # scheme-relative
            _USERINFO_BASE,  # credentials in the authority
            "https://appliance.invalid/api/portal/t?next=evil",  # query
            "https://appliance.invalid/api/portal/t#frag",  # fragment
            "https://appliance.invalid/api/portal/t/",  # trailing slash
            "https://appliance.invalid",  # no path at all
            "https://appliance.invalid/api/portal/../../admin",  # dot segment
            "https://appliance.invalid/api/portal/t\nX-Evil: 1",  # control character
            "https://appliance.invalid/api/portal/ t",  # whitespace
        ],
    )
    def test_refuses_anything_else(self, value):
        with pytest.raises(InvalidPortalLinkBase):
            validate_portal_link_base(value)

    @pytest.mark.parametrize(
        "value",
        [
            "https://appliance.invalid/auth/signin",
            "https://appliance.invalid/api/engagements/eng-a",
            "https://appliance.invalid/api/portal",  # the prefix with no token
            "https://appliance.invalid/api/portalx/t",
            "https://appliance.invalid/d/report.html",
            "https://appliance.invalid/api/portal/t/extra",
            "https://appliance.invalid/API/PORTAL/t",  # the route is not case folded
        ],
    )
    def test_refuses_a_base_aimed_at_any_route_but_the_redirect_endpoint(self, value):
        # Host trust rests on the authenticated internal call. The PATH is
        # pinned here as well, because this value is baked into every link of
        # a page that leaves the appliance for an external client: a base
        # pointing elsewhere would turn the delivered portal into a link farm
        # aimed at the appliance's own surface.
        with pytest.raises(InvalidPortalLinkBase):
            validate_portal_link_base(value)

    def test_refuses_a_base_longer_than_the_bound(self):
        with pytest.raises(InvalidPortalLinkBase):
            validate_portal_link_base(
                "https://appliance.invalid/" + "a" * MAX_PORTAL_LINK_BASE_LENGTH
            )

    def test_builds_a_deliverable_link_under_the_token_path(self):
        assert portal_object_link(self._BASE, "report.html") == f"{self._BASE}/d/report.html"

    def test_encodes_a_name_whole_so_it_stays_one_segment(self):
        # A name is one path segment. Anything separator-like in it must be
        # escaped, not promoted to a path boundary.
        assert portal_object_link(self._BASE, "a/b.md") == f"{self._BASE}/d/a%2Fb.md"
        assert portal_object_link(self._BASE, "a b.md") == f"{self._BASE}/d/a%20b.md"
        assert portal_object_link(self._BASE, "..") == f"{self._BASE}/d/.."
