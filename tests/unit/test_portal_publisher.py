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
    MAX_PORTAL_SCOPE_LENGTH,
    InvalidPortalScope,
    PortalStorageNotConfigured,
    PortalStorageTarget,
    build_portal_publisher,
    portal_scope,
    resolve_portal_storage,
)

_BUCKET = "cna-dev-use1-artifacts"
_ACCOUNT = "stcnadeliveriesdev"
_ENGAGEMENT = "ckr1engagementid0001"

_AWS_ENV = {APPLIANCE_CLOUD_ENV: "aws", AWS_BUCKET_ENV: _BUCKET}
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
