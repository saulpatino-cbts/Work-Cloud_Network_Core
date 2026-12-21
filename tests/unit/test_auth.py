"""Unit tests for cna.core.auth — the AWS credential-source rules (CORE #193).

Every mismatch between the chosen source and the inputs supplied with it must be
refused before any session exists; none may fall back to another source.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from cna.core.auth import (
    API_AWS_CREDENTIAL_SOURCES,
    APPLIANCE_CLOUD_ENV,
    AwsCredentialSource,
    CredentialSourceError,
    appliance_cloud_is_aws,
    is_appliance_external_id,
    is_valid_external_id,
    parse_aws_role_arn,
    trust_probe_external_id,
    validate_aws_credential_source,
)

# Shared with apps/cna-web/lib/aws-auth-mode.test.ts: both tiers must agree.
_VECTORS_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "aws_credential_vectors.json"
_VECTORS: dict[str, Any] = json.loads(_VECTORS_PATH.read_text(encoding="utf-8"))


def _expand(value: Any) -> Any:
    """Expand the fixture's ``repeat`` / ``concat`` encodings into a string."""
    if isinstance(value, dict) and "repeat" in value:
        return value["repeat"] * value["count"]
    if isinstance(value, dict) and "concat" in value:
        return "".join(_expand(part) for part in value["concat"])
    return value


def _rows(name: str) -> list[dict[str, Any]]:
    return [{k: _expand(v) for k, v in row.items()} for row in _VECTORS[name]]


_AWS = {APPLIANCE_CLOUD_ENV: "aws"}
_AZURE = {APPLIANCE_CLOUD_ENV: "azure"}
# Placeholders, never credentials. Bound to neutral names so no secret-named
# identifier sits beside a quoted literal (the detect-secrets keyword shape).
_KEY_ID = "AKIAEXAMPLEONLY"
_STATIC_VALUE = "not-a-real-credential"
# The shape the web tier generates; low-entropy on purpose.
_APPLIANCE_EXT = "cna-clengagement01-" + "0" * 32


# Member account IDs that must be rejected (wrong length, wildcard, non-digit).
_SHORT_ACCOUNT_ID = "12345678901"  # pragma: allowlist secret
_MALFORMED_MEMBER_ACCOUNT_IDS = ("", _SHORT_ACCOUNT_ID, "*", _SHORT_ACCOUNT_ID + "a")


class TestApplianceCloudIsAws:
    @pytest.mark.parametrize("row", _rows("appliance_cloud"), ids=repr)
    def test_shared_vectors(self, row):
        env = {} if row["value"] is None else {APPLIANCE_CLOUD_ENV: row["value"]}
        assert appliance_cloud_is_aws(env) is row["is_aws"]

    @pytest.mark.parametrize(
        "env",
        [
            {},
            {APPLIANCE_CLOUD_ENV: ""},
            _AZURE,
            {APPLIANCE_CLOUD_ENV: "aws-gov"},
            {APPLIANCE_CLOUD_ENV: "AWS"},
        ],
    )
    def test_unset_or_other_values_refuse(self, env):
        assert appliance_cloud_is_aws(env) is False

    def test_reads_process_environment_by_default(self, monkeypatch):
        monkeypatch.setenv(APPLIANCE_CLOUD_ENV, "aws")
        assert appliance_cloud_is_aws() is True
        monkeypatch.delenv(APPLIANCE_CLOUD_ENV)
        assert appliance_cloud_is_aws() is False


class TestAccessKeyMode:
    def test_full_key_pair_is_accepted_on_any_cloud(self):
        for env in (_AWS, _AZURE, {}):
            validate_aws_credential_source(
                AwsCredentialSource.ACCESS_KEY,
                access_key_id=_KEY_ID,
                secret_access_key=_STATIC_VALUE,
                external_id=None,
                env=env,
            )

    def test_user_chosen_external_id_is_allowed(self):
        validate_aws_credential_source(
            AwsCredentialSource.ACCESS_KEY,
            access_key_id=_KEY_ID,
            secret_access_key=_STATIC_VALUE,
            external_id="client-chosen-id",
            env=_AZURE,
        )

    def test_malformed_external_id_is_refused(self):
        with pytest.raises(CredentialSourceError, match="External ID"):
            validate_aws_credential_source(
                AwsCredentialSource.ACCESS_KEY,
                access_key_id=_KEY_ID,
                secret_access_key=_STATIC_VALUE,
                external_id="has space",
                env=_AZURE,
            )

    @pytest.mark.parametrize(
        ("key_id", "secret"), [(None, _STATIC_VALUE), (_KEY_ID, None), ("", "")]
    )
    def test_incomplete_key_pair_is_refused(self, key_id, secret):
        with pytest.raises(CredentialSourceError, match="ACCESS_KEY"):
            validate_aws_credential_source(
                AwsCredentialSource.ACCESS_KEY,
                access_key_id=key_id,
                secret_access_key=secret,
                external_id=None,
                env=_AWS,
            )


class TestApplianceIdentityMode:
    def test_accepted_on_aws_with_external_id(self):
        validate_aws_credential_source(
            AwsCredentialSource.APPLIANCE_IDENTITY,
            access_key_id=None,
            secret_access_key=None,
            external_id=_APPLIANCE_EXT,
            env=_AWS,
        )

    @pytest.mark.parametrize("env", [_AZURE, {}])
    def test_refused_off_aws(self, env):
        with pytest.raises(CredentialSourceError, match=APPLIANCE_CLOUD_ENV):
            validate_aws_credential_source(
                AwsCredentialSource.APPLIANCE_IDENTITY,
                access_key_id=None,
                secret_access_key=None,
                external_id=_APPLIANCE_EXT,
                env=env,
            )

    @pytest.mark.parametrize("external_id", [None, "", "   "])
    def test_external_id_is_mandatory(self, external_id):
        with pytest.raises(CredentialSourceError, match="external ID"):
            validate_aws_credential_source(
                AwsCredentialSource.APPLIANCE_IDENTITY,
                access_key_id=None,
                secret_access_key=None,
                external_id=external_id,
                env=_AWS,
            )

    @pytest.mark.parametrize(
        "external_id", ["client-chosen-id", "cna-engagement", "CNA-c1-" + "0" * 32]
    )
    def test_user_chosen_external_id_is_refused(self, external_id):
        """Review F1: only the appliance-generated ExternalId is accepted."""
        with pytest.raises(CredentialSourceError, match="generated") as excinfo:
            validate_aws_credential_source(
                AwsCredentialSource.APPLIANCE_IDENTITY,
                access_key_id=None,
                secret_access_key=None,
                external_id=external_id,
                env=_AWS,
            )
        assert external_id not in str(excinfo.value)

    @pytest.mark.parametrize(
        ("key_id", "secret"), [(_KEY_ID, None), (None, _STATIC_VALUE), (_KEY_ID, _STATIC_VALUE)]
    )
    def test_any_key_part_is_refused_not_ignored(self, key_id, secret):
        with pytest.raises(
            CredentialSourceError, match="must not be given an access key"
        ) as excinfo:
            validate_aws_credential_source(
                AwsCredentialSource.APPLIANCE_IDENTITY,
                access_key_id=key_id,
                secret_access_key=secret,
                external_id=_APPLIANCE_EXT,
                env=_AWS,
            )
        assert _KEY_ID not in str(excinfo.value)
        assert _STATIC_VALUE not in str(excinfo.value)


class TestAmbientMode:
    def test_accepted_without_key_on_any_cloud(self):
        validate_aws_credential_source(
            AwsCredentialSource.AMBIENT,
            access_key_id=None,
            secret_access_key=None,
            external_id=None,
            env={},
        )

    def test_key_is_refused(self):
        with pytest.raises(CredentialSourceError, match="AMBIENT"):
            validate_aws_credential_source(
                AwsCredentialSource.AMBIENT,
                access_key_id=_KEY_ID,
                secret_access_key=_STATIC_VALUE,
                external_id=None,
                env={},
            )

    def test_api_never_accepts_ambient(self):
        assert AwsCredentialSource.AMBIENT not in API_AWS_CREDENTIAL_SOURCES
        assert API_AWS_CREDENTIAL_SOURCES == {
            AwsCredentialSource.ACCESS_KEY,
            AwsCredentialSource.APPLIANCE_IDENTITY,
        }


class TestSharedValidators:
    """Review F6: the vectors pin the same answers in cna-web's aws-auth-mode.ts."""

    @pytest.mark.parametrize("row", _rows("role_arns"), ids=repr)
    def test_role_arns(self, row):
        if not row["ok"]:
            with pytest.raises(CredentialSourceError, match="Role ARN") as excinfo:
                parse_aws_role_arn(row["value"])
            if row["value"].strip():
                assert row["value"] not in str(excinfo.value)
            return
        parsed = parse_aws_role_arn(row["value"])
        assert (parsed.partition, parsed.account_id, parsed.path, parsed.name) == (
            row["partition"],
            row["account_id"],
            row["path"],
            row["name"],
        )
        assert str(parsed) == row["value"]
        if "member_arn" in row:
            assert str(parsed.in_account(row["member_account_id"])) == row["member_arn"]

    @pytest.mark.parametrize("account_id", _MALFORMED_MEMBER_ACCOUNT_IDS)
    def test_member_account_must_be_twelve_digits(self, account_id):
        parsed = parse_aws_role_arn("arn:aws:iam::123456789012:role/CNA-ReadOnly")
        with pytest.raises(CredentialSourceError, match="12 digits"):
            parsed.in_account(account_id)

    @pytest.mark.parametrize("row", _rows("external_ids"), ids=lambda r: repr(r)[:60])
    def test_external_ids(self, row):
        assert is_valid_external_id(row["value"]) is row["ok"]

    @pytest.mark.parametrize("row", _rows("appliance_external_ids"), ids=repr)
    def test_appliance_external_ids(self, row):
        assert is_appliance_external_id(row["value"]) is row["ok"]
        if row["ok"]:
            assert is_valid_external_id(row["value"])


class TestTrustProbeExternalId:
    """Review R2 / PR #307: the wrong-ID probe is shaped exactly like the real ID."""

    _REAL = "cna-clengagement01-" + "ab" * 16

    def test_is_well_formed_and_valid_for_iam(self):
        value = trust_probe_external_id(self._REAL)
        assert is_appliance_external_id(value)
        assert is_valid_external_id(value)

    def test_keeps_the_real_ids_engagement_prefix_and_changes_only_the_suffix(self):
        """A StringLike "cna-c*" (or "cna-<engagement>-*") trust must accept it."""
        value = trust_probe_external_id(self._REAL)
        assert value.startswith("cna-clengagement01-")
        assert len(value) == len(self._REAL)
        assert value != self._REAL

    def test_is_fresh_on_every_call(self):
        assert trust_probe_external_id(self._REAL) != trust_probe_external_id(self._REAL)

    def test_never_returns_the_real_id(self, monkeypatch):
        draws = iter(["ab" * 16, "cd" * 16])
        monkeypatch.setattr("cna.core.auth.secrets.token_hex", lambda _n: next(draws))
        assert trust_probe_external_id(self._REAL) == "cna-clengagement01-" + "cd" * 16

    @pytest.mark.parametrize("value", ["", "client-chosen", "cna-x-" + "0" * 31])
    def test_refuses_a_value_the_appliance_did_not_generate(self, value):
        with pytest.raises(CredentialSourceError, match="generated") as excinfo:
            trust_probe_external_id(value)
        if value:
            assert value not in str(excinfo.value)
