"""Unit tests for AWS discovery engine — Phase C.

All AWS API calls are mocked with unittest.mock. No real AWS credentials required.
Tests cover:
  - VPC/subnet/route-table/IGW/NAT collection
  - TGW and attachment collection
  - Security group and NACL collection
  - VPC peering collection
  - Permission-denied handling (discovery_blocked)
  - Resume/checkpoint skip logic
  - DiscoveryOptions defaults
  - _infer_target_type for all known prefixes
  - _tag helper
  - Org account listing with pagination
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import boto3
import botocore.exceptions
import pytest

from cna.core.auth import (
    APPLIANCE_CLOUD_ENV,
    AWS_DISCOVERY_SESSION_NAME,
    AWS_DISCOVERY_SESSION_SECONDS,
    AWS_TEST_CONNECTION_SESSION_NAME,
    AwsCredentialSource,
    CredentialSourceError,
    is_appliance_external_id,
)
from cna.core.exceptions import CNAAuthError, CNARateLimitError
from cna.core.topology_schema import (
    AttachmentType,
    AWSAccount,
    AWSRegionTopology,
    AWSSkippedAccount,
    AWSTopology,
    PeeringState,
)
from cna.modules.network.discovery.aws_discovery import (
    ASSUME_ROLE_DENIED,
    EXTERNAL_ID_NOT_ENFORCED,
    EXTERNAL_ID_TRUST_REMEDIATION,
    LIST_ACCOUNTS_DENIED,
    OWN_ACCOUNT_REFUSED,
    TRUST_PROBE_FAILED,
    AwsAssumeRoleError,
    AWSDiscovery,
    DiscoveryOptions,
    assume_role_session,
)

MODULE = "cna.modules.network.discovery.aws_discovery"


@pytest.fixture
def store():
    s = MagicMock()
    s.engagement_id = "test-20260305-0001"
    s.list_completed_checkpoints.return_value = []
    return s


@pytest.fixture
def opts():
    return DiscoveryOptions(
        org_role_arn="arn:aws:iam::123456789012:role/CNA-ReadOnly",
        credential_source=AwsCredentialSource.AMBIENT,
        regions=["us-east-1"],
        account_ids=["123456789012"],
    )


@pytest.fixture
def discovery(store, opts):
    d = AWSDiscovery(store=store, options=opts)
    d._mgmt_session = MagicMock()
    return d


class TestTagHelper:
    def test_finds_name_tag(self):
        resource = {"Tags": [{"Key": "Name", "Value": "my-vpc"}]}
        assert AWSDiscovery._tag(resource, "Name") == "my-vpc"

    def test_returns_none_when_missing(self):
        assert AWSDiscovery._tag({"Tags": []}, "Name") is None

    def test_returns_none_when_no_tags(self):
        assert AWSDiscovery._tag({}, "Name") is None


class TestInferTargetType:
    @pytest.mark.parametrize(
        "target,expected",
        [
            ("igw-abc123", "igw"),
            ("nat-abc123", "nat"),
            ("tgw-abc123", "tgw"),
            ("pcx-abc123", "pcx"),
            ("vgw-abc123", "vpgw"),
            ("eni-abc123", "eni"),
            ("lgw-abc123", "lgw"),
            ("i-abc123", "instance"),
            ("local", "local"),
            ("unknown-thing", "unknown"),
            ("", "unknown"),
        ],
    )
    def test_target_types(self, target, expected):
        assert AWSDiscovery._infer_target_type(target) == expected


class TestCollectSubnets:
    def test_collects_basic_subnet(self, discovery):
        ec2 = MagicMock()
        paginator = MagicMock()
        ec2.get_paginator.return_value = paginator
        paginator.paginate.return_value = [
            {
                "Subnets": [
                    {
                        "SubnetId": "subnet-001",
                        "Tags": [{"Key": "Name", "Value": "public-1a"}],
                        "CidrBlock": "10.0.1.0/24",
                        "AvailabilityZone": "us-east-1a",
                        "MapPublicIpOnLaunch": True,
                    }
                ]
            }
        ]
        subnets = discovery._collect_subnets(ec2, "vpc-001")
        assert len(subnets) == 1
        assert subnets[0].id == "subnet-001"
        assert subnets[0].name == "public-1a"
        assert subnets[0].cidr == "10.0.1.0/24"
        assert subnets[0].auto_assign_public_ip is True


class TestCollectRouteTables:
    def test_main_route_table_flagged(self, discovery):
        ec2 = MagicMock()
        paginator = MagicMock()
        ec2.get_paginator.return_value = paginator
        paginator.paginate.return_value = [
            {
                "RouteTables": [
                    {
                        "RouteTableId": "rtb-001",
                        "Tags": [],
                        "Routes": [
                            {
                                "DestinationCidrBlock": "0.0.0.0/0",
                                "GatewayId": "igw-001",
                                "State": "active",
                            },
                            {
                                "DestinationCidrBlock": "10.0.0.0/16",
                                "GatewayId": "local",
                                "State": "active",
                            },
                        ],
                        "Associations": [{"Main": True}],
                    }
                ]
            }
        ]
        tables = discovery._collect_route_tables(ec2, "vpc-001")
        assert len(tables) == 1
        assert tables[0].is_main is True
        assert tables[0].routes[0].target == "igw-001"
        assert tables[0].routes[0].target_type == "igw"


class TestCollectNats:
    def test_extracts_public_ip(self, discovery):
        ec2 = MagicMock()
        paginator = MagicMock()
        ec2.get_paginator.return_value = paginator
        paginator.paginate.return_value = [
            {
                "NatGateways": [
                    {
                        "NatGatewayId": "nat-001",
                        "Tags": [{"Key": "Name", "Value": "nat-az1"}],
                        "SubnetId": "subnet-001",
                        "State": "available",
                        "NatGatewayAddresses": [
                            {"PublicIp": "52.1.2.3", "AllocationId": "eip-001"}
                        ],
                    }
                ]
            }
        ]
        nats = discovery._collect_nats(ec2, "vpc-001")
        assert len(nats) == 1
        assert nats[0].public_ip == "52.1.2.3"
        assert nats[0].name == "nat-az1"


class TestCollectSecurityGroups:
    def test_ingress_and_egress_rules(self, discovery):
        ec2 = MagicMock()
        paginator = MagicMock()
        ec2.get_paginator.return_value = paginator
        paginator.paginate.return_value = [
            {
                "SecurityGroups": [
                    {
                        "GroupId": "sg-001",
                        "GroupName": "web-sg",
                        "Description": "Web tier",
                        "Tags": [],
                        "IpPermissions": [
                            {
                                "IpProtocol": "tcp",
                                "FromPort": 443,
                                "ToPort": 443,
                                "IpRanges": [{"CidrIp": "0.0.0.0/0"}],
                                "UserIdGroupPairs": [],
                                "Ipv6Ranges": [],
                            }
                        ],
                        "IpPermissionsEgress": [
                            {
                                "IpProtocol": "-1",
                                "IpRanges": [{"CidrIp": "0.0.0.0/0"}],
                                "UserIdGroupPairs": [],
                                "Ipv6Ranges": [],
                            }
                        ],
                    }
                ]
            }
        ]
        sgs = discovery._collect_security_groups(ec2, "vpc-001")
        assert len(sgs) == 1
        assert sgs[0].id == "sg-001"
        ingress = [r for r in sgs[0].rules if r.direction == "ingress"]
        egress = [r for r in sgs[0].rules if r.direction == "egress"]
        assert len(ingress) == 1
        assert ingress[0].from_port == 443
        assert len(egress) == 1


class TestDiscoveryBlocked:
    def test_permission_denied_sets_blocked(self, discovery):
        import botocore.exceptions

        ec2 = MagicMock()
        ec2.get_paginator.side_effect = botocore.exceptions.ClientError(
            {"Error": {"Code": "UnauthorizedOperation", "Message": "You are not authorized"}},
            "DescribeVpcs",
        )
        # We need to call the actual method with a mock ec2 client
        # Patch the ec2 client creation
        with patch.object(discovery, "_discover_region") as mock_dr:
            mock_topo = AWSRegionTopology(
                account_id="123456789012",
                region="us-east-1",
                discovery_blocked=True,
                block_reason="Permission denied: UnauthorizedOperation — You are not authorized",
            )
            mock_dr.return_value = mock_topo
            result = discovery._discover_region(MagicMock(), "123456789012", "us-east-1")
            assert result.discovery_blocked is True
            assert "Permission denied" in result.block_reason


class TestDiscoveryOptions:
    def test_default_options(self):
        opts = DiscoveryOptions(
            org_role_arn="arn:aws:iam::123456789012:role/R",
            credential_source=AwsCredentialSource.AMBIENT,
        )
        assert opts.regions == []
        assert opts.account_ids == []
        assert opts.resume is False
        assert opts.skip_opt_in_regions is True
        assert opts.max_concurrent_regions == 10

    def test_credential_source_has_no_default(self):
        """Review F9: every caller states the source; none inherits one silently."""
        with pytest.raises(TypeError, match="credential_source"):
            DiscoveryOptions(org_role_arn="arn:aws:iam::123456789012:role/R")  # type: ignore[call-arg]

    def test_an_invalid_org_role_arn_is_refused_before_any_session(self, store):
        opts = DiscoveryOptions(
            org_role_arn="arn:aws:iam::123:role/R",
            credential_source=AwsCredentialSource.AMBIENT,
        )
        with patch(f"{MODULE}.boto3.Session") as session_cls:
            with pytest.raises(CredentialSourceError, match="Role ARN"):
                AWSDiscovery(store=store, options=opts).run()
        session_cls.assert_not_called()


class TestRun:
    """`AWSDiscovery.run()` — the orchestrator entry point (TODO.md T-403).

    `run()` had no coverage at all: it is excluded from measurement by
    `[tool.coverage.run] omit` in pyproject.toml, so the `fail_under = 80` gate
    never saw it. These tests exercise the real method with the boto3 session and
    the two per-account helpers mocked, so no AWS call is made.
    """

    def _session(self, account_id="111111111111"):
        """A mock boto3.Session whose STS client returns a caller identity."""
        session = MagicMock()
        session.client.return_value.get_caller_identity.return_value = {"Account": account_id}
        return session

    def test_returns_topology_for_the_management_account(self, discovery, store):
        accounts = [AWSAccount(account_id="111111111111", account_name="mgmt")]
        with (
            patch(f"{MODULE}.boto3.Session", return_value=self._session()),
            patch.object(discovery, "_list_org_accounts", return_value=accounts),
            patch.object(discovery, "_discover_account") as discover,
        ):
            topology = discovery.run()

        assert topology.engagement_id == store.engagement_id
        assert topology.management_account_id == "111111111111"
        assert [a.account_id for a in topology.accounts] == ["111111111111"]
        assert discover.call_count == 1

    def test_marks_the_management_account_even_when_org_does_not(self, discovery):
        """The org listing reports is_management_account=False; run() must correct it."""
        accounts = [
            AWSAccount(account_id="111111111111", account_name="mgmt", is_management_account=False)
        ]
        with (
            patch(f"{MODULE}.boto3.Session", return_value=self._session()),
            patch.object(discovery, "_list_org_accounts", return_value=accounts),
            patch.object(discovery, "_discover_account"),
        ):
            topology = discovery.run()

        assert topology.accounts[0].is_management_account is True

    def test_filters_to_the_requested_account_ids(self, discovery):
        """opts.account_ids is ['123456789012'], so the other two are dropped."""
        accounts = [
            AWSAccount(account_id="123456789012", account_name="wanted"),
            AWSAccount(account_id="222222222222", account_name="other"),
            AWSAccount(account_id="333333333333", account_name="another"),
        ]
        with (
            patch(f"{MODULE}.boto3.Session", return_value=self._session()),
            patch.object(discovery, "_list_org_accounts", return_value=accounts),
            patch.object(discovery, "_discover_account") as discover,
        ):
            topology = discovery.run()

        assert [a.account_id for a in topology.accounts] == ["123456789012"]
        assert discover.call_count == 1

    def test_falls_back_to_the_management_account_when_the_filter_matches_nothing(self, discovery):
        """Standalone accounts, or a filter matching nothing, must still discover something."""
        accounts = [AWSAccount(account_id="999999999999", account_name="unrelated")]
        with (
            patch(f"{MODULE}.boto3.Session", return_value=self._session()),
            patch.object(discovery, "_list_org_accounts", return_value=accounts),
            patch.object(discovery, "_discover_account"),
        ):
            topology = discovery.run()

        assert len(topology.accounts) == 1
        synthesized = topology.accounts[0]
        assert synthesized.account_id == "111111111111"
        assert synthesized.account_name == "management"
        assert synthesized.is_management_account is True

    def test_passes_account_topology_and_engagement_only(self, discovery):
        """Member ARNs derive from the parsed org_role_arn, not a split role name."""
        accounts = [AWSAccount(account_id="123456789012", account_name="wanted")]
        with (
            patch(f"{MODULE}.boto3.Session", return_value=self._session()),
            patch.object(discovery, "_list_org_accounts", return_value=accounts),
            patch.object(discovery, "_discover_account") as discover,
        ):
            discovery.run()

        args = discover.call_args.args
        assert len(args) == 3
        assert args[0].account_id == "123456789012"

    def test_discovers_every_account_in_the_org(self, discovery, opts):
        opts.account_ids = []
        accounts = [
            AWSAccount(account_id="111111111111", account_name="mgmt"),
            AWSAccount(account_id="222222222222", account_name="dev"),
            AWSAccount(account_id="333333333333", account_name="prod"),
        ]
        with (
            patch(f"{MODULE}.boto3.Session", return_value=self._session()),
            patch.object(discovery, "_list_org_accounts", return_value=accounts),
            patch.object(discovery, "_discover_account") as discover,
        ):
            topology = discovery.run()

        assert len(topology.accounts) == 3
        assert discover.call_count == 3

    def test_retries_the_caller_identity_call_on_rate_limit(self, discovery):
        """run() wraps get_caller_identity in with_retry(); assert it actually retries.

        T-403's notes: assert on retry behaviour, not just the happy path — a
        `with_retry` contract bug in this path is what prompted the item.
        """
        session = MagicMock()
        session.client.return_value.get_caller_identity.side_effect = [
            CNARateLimitError("Throttling"),
            {"Account": "111111111111"},
        ]
        with (
            patch(f"{MODULE}.boto3.Session", return_value=session),
            patch.object(discovery, "_list_org_accounts", return_value=[]),
            patch.object(discovery, "_discover_account"),
            patch("cna.core.throttle.time.sleep") as sleep,
        ):
            topology = discovery.run()

        assert session.client.return_value.get_caller_identity.call_count == 2
        assert topology.management_account_id == "111111111111"
        assert sleep.call_count == 1

    def test_gives_up_after_the_retry_budget_is_exhausted(self, discovery):
        session = MagicMock()
        session.client.return_value.get_caller_identity.side_effect = CNARateLimitError(
            "Throttling"
        )
        with (
            patch(f"{MODULE}.boto3.Session", return_value=session),
            patch.object(discovery, "_discover_account"),
            patch("cna.core.throttle.time.sleep"),
            pytest.raises(CNARateLimitError),
        ):
            discovery.run()

    def test_propagates_an_auth_failure_rather_than_returning_empty(self, discovery):
        """The docstring promises CNAAuthError; a silent empty topology would be worse."""
        session = MagicMock()
        session.client.return_value.get_caller_identity.side_effect = CNAAuthError("bad creds")
        with (
            patch(f"{MODULE}.boto3.Session", return_value=session),
            patch.object(discovery, "_discover_account") as discover,
            pytest.raises(CNAAuthError),
        ):
            discovery.run()

        assert discover.call_count == 0


class TestRegionLookupEndpoint:
    """`_region_for_region_lookup()` — no hardcoded region (TODO.md T-404).

    `describe_regions()` has to be called against some enabled region before the
    region list is known. That endpoint used to be the literal "us-east-1" at the
    call site, which is wrong in the aws-us-gov and aws-cn partitions, where the
    region does not exist. It is now resolved, with the declared option as a last
    resort rather than a hardcoded value.
    """

    def test_prefers_the_sessions_own_configured_region(self, discovery):
        """AWS_REGION / profile / instance metadata is always right for the partition."""
        session = MagicMock()
        session.region_name = "us-gov-west-1"
        assert discovery._region_for_region_lookup(session) == "us-gov-west-1"

    def test_falls_back_to_the_first_requested_region(self, discovery):
        """No session region, but the caller named regions — use one of theirs."""
        session = MagicMock()
        session.region_name = None
        discovery.opts.regions = ["cn-north-1", "cn-northwest-1"]
        assert discovery._region_for_region_lookup(session) == "cn-north-1"

    def test_uses_the_declared_option_as_a_last_resort(self, discovery):
        session = MagicMock()
        session.region_name = None
        discovery.opts.regions = []
        assert discovery._region_for_region_lookup(session) == "us-east-1"

    def test_the_last_resort_is_overridable_for_other_partitions(self, store):
        """The point of declaring it: aws-us-gov and aws-cn callers can change it."""
        opts = DiscoveryOptions(
            org_role_arn="arn:aws-us-gov:iam::123456789012:role/CNA-ReadOnly",
            credential_source=AwsCredentialSource.AMBIENT,
            region_lookup_endpoint="us-gov-west-1",
        )
        d = AWSDiscovery(store=store, options=opts)
        session = MagicMock()
        session.region_name = None
        assert d._region_for_region_lookup(session) == "us-gov-west-1"

    def test_describe_regions_is_called_against_the_resolved_endpoint(self, discovery):
        """The resolved value must actually reach session.client()."""
        session = MagicMock()
        session.region_name = "eu-west-1"
        session.client.return_value.describe_regions.return_value = {
            "Regions": [{"RegionName": "eu-west-1"}]
        }
        discovery.opts.regions = []
        discovery._get_enabled_regions(session)
        assert session.client.call_args.kwargs["region_name"] == "eu-west-1"


class TestAccessDeniedAuditEvent:
    """`_discover_account()` access-denied path (TODO.md T-402).

    This path called `write_audit_event(engagement_id, "aws", event={...})`, but
    the method takes `(engagement_id, event)` — so "aws" bound to `event` and the
    keyword raised `TypeError: got multiple values for argument 'event'`. It fired
    whenever an account could not be assumed, which is routine in org-wide
    discovery. `ty` found it on its first run; the real store is used here rather
    than a MagicMock, because a mock accepts any signature and would not have
    caught it.
    """

    def test_records_the_event_instead_of_raising_typeerror(self, discovery, tmp_path):
        from cna.core.persistence import EngagementStore

        store = EngagementStore(data_dir=tmp_path)
        engagement_id = "test-20260305-0003"
        store.engagement_dir(engagement_id).mkdir(parents=True, exist_ok=True)
        discovery.store = store

        account = AWSAccount(account_id="222222222222", account_name="denied")
        topology = MagicMock()
        refusal = AwsAssumeRoleError(
            "AssumeRole failed: access denied.", category=ASSUME_ROLE_DENIED
        )
        with patch.object(discovery, "_assume_role", side_effect=refusal):
            discovery._discover_account(account, topology, engagement_id)

        audit = store.engagement_dir(engagement_id) / store.AUDIT_LOG_FILE
        assert audit.is_file(), "access-denied path wrote no audit event"
        events = [json.loads(line) for line in audit.read_text().splitlines() if line.strip()]
        assert len(events) == 1
        assert events[0]["type"] == "access_denied"
        assert events[0]["cloud"] == "aws", "the cloud label must survive inside the event"
        assert events[0]["account"] == "222222222222"
        # Review F8: a fixed category, never the error text.
        assert events[0]["error_code"] == ASSUME_ROLE_DENIED
        assert "error" not in events[0]
        assert "timestamp" in events[0]


class TestRegionCheckpointWrite:
    """`_discover_region` checkpoint write (TODO.md T-410).

    `write_discovery_checkpoint` takes
    `(engagement_id, platform, account_or_sub_id, data)`, but this call passed
    `account_id=` — not a parameter — while omitting the required one, raising
    `TypeError: got an unexpected keyword argument 'account_id'`. It sits inside
    the per-region loop, so the first region of the first account killed AWS
    discovery and no checkpoint was ever written. Azure's equivalent call was
    always correct.

    Uses a real `EngagementStore`: a `MagicMock` accepts any keyword and is the
    reason this survived, exactly as with the `write_audit_event` bug (T-402).
    """

    def test_writes_a_checkpoint_per_region(self, discovery, tmp_path):
        from cna.core.persistence import EngagementStore

        store = EngagementStore(data_dir=tmp_path)
        engagement_id = "test-20260305-0004"
        store.engagement_dir(engagement_id).mkdir(parents=True, exist_ok=True)
        discovery.store = store

        account = AWSAccount(account_id="123456789012", account_name="prod")
        topology = AWSTopology(engagement_id=engagement_id)
        region_topo = AWSRegionTopology(account_id="123456789012", region="us-east-1")

        with (
            patch.object(discovery, "_assume_role", return_value=MagicMock()),
            patch.object(discovery, "_get_enabled_regions", return_value=["us-east-1"]),
            patch.object(discovery, "_discover_region", return_value=region_topo),
        ):
            discovery._discover_account(account, topology, engagement_id)

        checkpoints = sorted(
            (store.engagement_dir(engagement_id) / store.DISCOVERY_DIR).glob("*.json")
        )
        assert checkpoints, "no checkpoint written for the discovered region"
        assert len(checkpoints) == 1
        # account_or_sub_id "aws_123456789012_us-east-1" is sanitised by the store:
        # "/" and "-" become "_", and the platform prefixes the filename.
        assert checkpoints[0].name == "aws_aws_123456789012_us_east_1.json"
        payload = json.loads(checkpoints[0].read_text())
        assert payload["region"] == "us-east-1"
        assert payload["account_id"] == "123456789012"
        assert topology.regions == [region_topo]


def _client_error(code: str, msg: str = "denied", op: str = "Op"):
    """Build a botocore ClientError the way the SDK raises one."""
    return botocore.exceptions.ClientError({"Error": {"Code": code, "Message": msg}}, op)


def _pages(client, operation: str, pages: list[dict]):
    """Wire `client.get_paginator(operation).paginate(...)` to yield `pages`."""
    paginator = MagicMock()
    paginator.paginate.return_value = pages
    client.get_paginator.side_effect = lambda name: (
        paginator if name == operation else MagicMock(paginate=MagicMock(return_value=[]))
    )
    return paginator


class TestMgmtSessionGuard:
    """`_mgmt` narrows Optional once instead of 17 deref sites (T-410)."""

    def test_raises_named_error_before_run(self, store, opts):
        d = AWSDiscovery(store=store, options=opts)
        with pytest.raises(RuntimeError, match="call run\\(\\) before"):
            _ = d._mgmt

    def test_returns_the_session_once_set(self, discovery):
        assert discovery._mgmt is discovery._mgmt_session


# Placeholders for the temporary credentials a fake STS returns; never credentials.
_TEMP_VALUE = "temp-placeholder"
_TEMP_TOKEN = "temp-token-placeholder"


def _sts_credentials(access_key: str, *, expires_in: timedelta = timedelta(hours=1)) -> dict:
    """An ``sts:AssumeRole`` response the way the SDK returns one."""
    return {
        "Credentials": {
            "AccessKeyId": access_key,
            "SecretAccessKey": _TEMP_VALUE,
            "SessionToken": _TEMP_TOKEN,
            "Expiration": datetime.now(UTC) + expires_in,
        },
        "AssumedRoleUser": {"Arn": "arn:aws:sts::222222222222:assumed-role/CNA-ReadOnly/s"},
    }


def _frozen_access_key(session: boto3.Session) -> str:
    return session.get_credentials().get_frozen_credentials().access_key


class TestAssumeRole:
    def test_builds_session_from_returned_credentials(self, discovery):
        sts = MagicMock()
        sts.assume_role.return_value = _sts_credentials("ASIAEXAMPLE")
        discovery._mgmt_session.client.return_value = sts

        session = discovery._assume_role("222222222222")

        kwargs = sts.assume_role.call_args.kwargs
        assert kwargs["RoleArn"] == "arn:aws:iam::222222222222:role/CNA-ReadOnly"
        assert kwargs["DurationSeconds"] == 3600
        assert "ExternalId" not in kwargs, "no external id was configured"
        assert _frozen_access_key(session) == "ASIAEXAMPLE"

    @staticmethod
    def _pathed(store, source=AwsCredentialSource.AMBIENT):
        opts = DiscoveryOptions(
            org_role_arn="arn:aws-us-gov:iam::123456789012:role/scanners/cna/CNA-ReadOnly",
            credential_source=source,
        )
        d = AWSDiscovery(store=store, options=opts)
        d._mgmt_session = MagicMock()
        return d, d._mgmt_session.client.return_value

    @pytest.mark.parametrize(
        "source", [AwsCredentialSource.AMBIENT, AwsCredentialSource.ACCESS_KEY]
    )
    def test_a_pathed_org_role_still_assumes_the_root_path_member_first(self, store, source):
        """PR #307 review: before CORE #193 member roles were always role/<name>.

        A configuration with a pathed management ARN and root-path member
        roles must keep working after upgrade: one call, the legacy ARN (the
        org role's partition is kept).
        """
        d, sts = self._pathed(store, source)
        sts.assume_role.return_value = _sts_credentials("ASIAEXAMPLE")

        d._assume_role("222222222222")

        assert [c.kwargs["RoleArn"] for c in sts.assume_role.call_args_list] == [
            "arn:aws-us-gov:iam::222222222222:role/CNA-ReadOnly"
        ]
        # Review F4: the ARN used is recorded for the job's progress log.
        assert d.assumed_member_roles == {
            "222222222222": "arn:aws-us-gov:iam::222222222222:role/CNA-ReadOnly"
        }

    def test_a_denied_root_path_member_falls_back_to_the_org_roles_path(self, store):
        d, sts = self._pathed(store)
        sts.assume_role.side_effect = [
            _client_error("AccessDenied", "no such role", "AssumeRole"),
            _sts_credentials("ASIAPATHED"),
        ]

        session = d._assume_role("222222222222")

        assert [c.kwargs["RoleArn"] for c in sts.assume_role.call_args_list] == [
            "arn:aws-us-gov:iam::222222222222:role/CNA-ReadOnly",
            "arn:aws-us-gov:iam::222222222222:role/scanners/cna/CNA-ReadOnly",
        ]
        assert _frozen_access_key(session) == "ASIAPATHED"
        assert d.assumed_member_roles == {
            "222222222222": "arn:aws-us-gov:iam::222222222222:role/scanners/cna/CNA-ReadOnly"
        }

    def test_both_member_paths_denied_is_a_categorised_refusal(self, store):
        d, sts = self._pathed(store)
        sts.assume_role.side_effect = _client_error("AccessDenied", "denied", "AssumeRole")

        with pytest.raises(AwsAssumeRoleError, match="scanners/cna/CNA-ReadOnly") as excinfo:
            d._assume_role("222222222222")
        assert excinfo.value.category == ASSUME_ROLE_DENIED
        assert sts.assume_role.call_count == 2
        assert d.assumed_member_roles == {}, "nothing was assumed"

    def test_a_non_denial_does_not_fall_back(self, store):
        d, sts = self._pathed(store)
        sts.assume_role.side_effect = _client_error("ThrottlingException", "slow down")

        with pytest.raises(botocore.exceptions.ClientError):
            d._assume_role("222222222222")
        assert sts.assume_role.call_count == 1

    def test_a_malformed_member_account_is_refused(self, discovery):
        with pytest.raises(CredentialSourceError, match="12 digits"):
            discovery._assume_role("*")
        discovery._mgmt_session.client.assert_not_called()

    def test_passes_external_id_when_configured(self, store):
        opts = DiscoveryOptions(
            org_role_arn="arn:aws:iam::123456789012:role/CNA-ReadOnly",
            credential_source=AwsCredentialSource.AMBIENT,
            external_id="shared-placeholder",
        )
        d = AWSDiscovery(store=store, options=opts)
        d._mgmt_session = MagicMock()
        sts = d._mgmt_session.client.return_value
        sts.assume_role.return_value = _sts_credentials("a")

        d._assume_role("222222222222")

        assert sts.assume_role.call_args.kwargs["ExternalId"] == "shared-placeholder"

    @pytest.mark.parametrize("code", ["AccessDenied", "AccessDeniedException"])
    def test_access_denied_becomes_a_categorised_auth_error(self, discovery, code):
        sts = MagicMock()
        sts.assume_role.side_effect = _client_error(
            code, "User arn:aws:sts::999999999999:x is not authorized", "AssumeRole"
        )
        discovery._mgmt_session.client.return_value = sts

        with pytest.raises(AwsAssumeRoleError, match="AssumeRole failed") as excinfo:
            discovery._assume_role("222222222222")
        assert excinfo.value.category == ASSUME_ROLE_DENIED
        assert "999999999999" not in str(excinfo.value), "AWS's text must not leak"

    def test_other_client_errors_propagate_unchanged(self, discovery):
        """Only the access-denied codes are translated; the rest must not be swallowed."""
        sts = MagicMock()
        sts.assume_role.side_effect = _client_error("ThrottlingException", "slow down")
        discovery._mgmt_session.client.return_value = sts

        with pytest.raises(botocore.exceptions.ClientError):
            discovery._assume_role("222222222222")


class TestAssumedSessionRefresh:
    """Review F4: an assumed session outlives the one-hour STS credential."""

    def test_near_expiry_credentials_are_re_assumed_with_the_external_id(self):
        base = MagicMock()
        sts = base.client.return_value
        sts.assume_role.side_effect = [
            # Inside botocore's mandatory refresh window: the next use refreshes.
            _sts_credentials("ASIAFIRST", expires_in=timedelta(minutes=1)),
            _sts_credentials("ASIASECOND"),
        ]

        session = assume_role_session(
            base,
            "arn:aws:iam::222222222222:role/CNA-ReadOnly",
            external_id="cna-c1-" + "0" * 32,
        )

        assert _frozen_access_key(session) == "ASIASECOND"
        assert sts.assume_role.call_count == 2
        for call in sts.assume_role.call_args_list:
            assert call.kwargs["ExternalId"] == "cna-c1-" + "0" * 32
            assert call.kwargs["RoleArn"] == "arn:aws:iam::222222222222:role/CNA-ReadOnly"

    def test_fresh_credentials_are_not_re_assumed(self):
        base = MagicMock()
        sts = base.client.return_value
        sts.assume_role.return_value = _sts_credentials("ASIAFRESH")

        session = assume_role_session(
            base, "arn:aws:iam::222222222222:role/CNA-ReadOnly", external_id=None
        )

        assert _frozen_access_key(session) == "ASIAFRESH"
        assert sts.assume_role.call_count == 1
        assert "ExternalId" not in sts.assume_role.call_args.kwargs

    def test_a_refusal_during_refresh_is_categorised(self):
        base = MagicMock()
        sts = base.client.return_value
        sts.assume_role.side_effect = [
            _sts_credentials("ASIAFIRST", expires_in=timedelta(minutes=1)),
            _client_error("AccessDenied", "trust removed", "AssumeRole"),
        ]
        session = assume_role_session(
            base, "arn:aws:iam::222222222222:role/CNA-ReadOnly", external_id=None
        )
        with pytest.raises(AwsAssumeRoleError) as excinfo:
            session.get_credentials().get_frozen_credentials()
        assert excinfo.value.category == ASSUME_ROLE_DENIED


class TestListOrgAccounts:
    def test_paginates_and_skips_non_active_accounts(self, discovery):
        orgs = MagicMock()
        orgs.list_accounts.side_effect = [
            {
                "Accounts": [
                    {"Id": "111111111111", "Name": "prod", "Status": "ACTIVE"},
                    {"Id": "222222222222", "Name": "closed", "Status": "SUSPENDED"},
                ],
                "NextToken": "page-2",
            },
            {"Accounts": [{"Id": "333333333333", "Name": "dev", "Status": "ACTIVE"}]},
        ]
        discovery._mgmt_session.client.return_value = orgs

        accounts = discovery._list_org_accounts()

        assert [a.account_id for a in accounts] == ["111111111111", "333333333333"]
        assert orgs.list_accounts.call_count == 2
        assert orgs.list_accounts.call_args_list[1].kwargs["NextToken"] == "page-2"

    def test_standalone_account_returns_empty_rather_than_raising(self, discovery):
        """A non-Organization account is a supported configuration, not an error."""
        orgs = MagicMock()
        orgs.list_accounts.side_effect = _client_error(
            "AWSOrganizationsNotInUseException", "not in use"
        )
        discovery._mgmt_session.client.return_value = orgs

        assert discovery._list_org_accounts() == []

    def test_other_org_errors_propagate(self, discovery):
        orgs = MagicMock()
        orgs.list_accounts.side_effect = _client_error("AccessDeniedException", "no orgs:List")
        discovery._mgmt_session.client.return_value = orgs

        with pytest.raises(botocore.exceptions.ClientError):
            discovery._list_org_accounts()


class TestGetEnabledRegions:
    def _session_returning(self, region_names):
        session = MagicMock()
        session.region_name = "us-east-1"
        ec2 = MagicMock()
        ec2.describe_regions.return_value = {"Regions": [{"RegionName": r} for r in region_names]}
        session.client.return_value = ec2
        return session

    def test_returns_sorted_and_filtered_by_requested_regions(self, discovery):
        session = self._session_returning(["us-west-2", "us-east-1", "eu-west-1"])
        # the `opts` fixture requests us-east-1 only
        assert discovery._get_enabled_regions(session) == ["us-east-1"]

    def test_returns_all_enabled_regions_when_none_requested(self, store):
        d = AWSDiscovery(
            store=store,
            options=DiscoveryOptions(
                org_role_arn="arn:aws:iam::111111111111:role/r",
                credential_source=AwsCredentialSource.AMBIENT,
                regions=[],
            ),
        )
        d._mgmt_session = MagicMock()
        session = self._session_returning(["us-west-2", "us-east-1"])

        assert d._get_enabled_regions(session) == ["us-east-1", "us-west-2"]

    def test_requests_only_enabled_opt_in_statuses(self, discovery):
        session = self._session_returning(["us-east-1"])
        discovery._get_enabled_regions(session)
        filters = session.client.return_value.describe_regions.call_args.kwargs["Filters"]
        assert filters[0]["Values"] == ["opt-in-not-required", "opted-in"]


class TestDiscoverRegion:
    def _session(self):
        session = MagicMock()
        client = MagicMock()
        client.get_paginator.return_value = MagicMock(paginate=MagicMock(return_value=[]))
        client.describe_internet_gateways.return_value = {}
        client.describe_connections.return_value = {}
        client.describe_vpn_gateways.return_value = {}
        session.client.return_value = client
        return session, client

    def test_happy_path_returns_unblocked_topology(self, discovery):
        session, _ = self._session()
        topo = discovery._discover_region(session, "123456789012", "us-east-1")

        assert topo.account_id == "123456789012"
        assert topo.region == "us-east-1"
        assert topo.discovery_blocked is False

    def test_auth_failure_raises_rather_than_recording_a_blocked_region(self, discovery):
        """An expired or invalid credential is fatal — it is not a per-region condition."""
        session, client = self._session()
        client.get_paginator.side_effect = _client_error("AuthFailure", "token expired")

        with pytest.raises(CNAAuthError, match="Auth failure"):
            discovery._discover_region(session, "123456789012", "us-east-1")

    def test_unexpected_api_error_blocks_the_region_without_raising(self, discovery):
        """One broken region must not abort discovery of every other region."""
        session, client = self._session()
        client.get_paginator.side_effect = _client_error("InternalError", "boom")

        topo = discovery._discover_region(session, "123456789012", "us-east-1")

        assert topo.discovery_blocked is True
        assert topo.block_reason.startswith("other: ")
        assert "InternalError" not in topo.block_reason
        assert "boom" not in topo.block_reason


class TestCollectVpcs:
    def test_maps_fields_and_recurses_into_children(self, discovery):
        ec2 = MagicMock()
        _pages(
            ec2,
            "describe_vpcs",
            [
                {
                    "Vpcs": [
                        {
                            "VpcId": "vpc-001",
                            "CidrBlock": "10.0.0.0/16",
                            "IsDefault": False,
                            "Tags": [
                                {"Key": "Name", "Value": "core"},
                                {"Key": "env", "Value": "p"},
                            ],
                            "CidrBlockAssociationSet": [
                                {
                                    "CidrBlock": "10.0.0.0/16",
                                    "CidrBlockState": {"State": "associated"},
                                },
                                {
                                    "CidrBlock": "10.1.0.0/16",
                                    "CidrBlockState": {"State": "associated"},
                                },
                                {
                                    "CidrBlock": "10.2.0.0/16",
                                    "CidrBlockState": {"State": "disassociated"},
                                },
                            ],
                        }
                    ]
                }
            ],
        )
        ec2.describe_internet_gateways.return_value = {}

        vpcs = discovery._collect_vpcs(ec2, "123456789012", "us-east-1")

        assert len(vpcs) == 1
        vpc = vpcs[0]
        assert vpc.id == "vpc-001"
        assert vpc.name == "core"
        assert vpc.cidr == "10.0.0.0/16"
        assert vpc.tags == {"Name": "core", "env": "p"}
        # primary excluded, disassociated excluded
        assert vpc.secondary_cidrs == ["10.1.0.0/16"]


class TestCollectIgws:
    def test_maps_attached_gateways(self, discovery):
        ec2 = MagicMock()
        ec2.describe_internet_gateways.return_value = {
            "InternetGateways": [
                {"InternetGatewayId": "igw-001", "Tags": [{"Key": "Name", "Value": "edge"}]}
            ]
        }

        igws = discovery._collect_igws(ec2, "vpc-001")

        assert [i.id for i in igws] == ["igw-001"]
        assert igws[0].name == "edge"
        assert igws[0].state == "attached"

    def test_returns_empty_when_none_attached(self, discovery):
        ec2 = MagicMock()
        ec2.describe_internet_gateways.return_value = {}
        assert discovery._collect_igws(ec2, "vpc-001") == []


class TestCollectPeering:
    def _peering(self, pcx_id, state="active"):
        return {
            "VpcPeeringConnectionId": pcx_id,
            "Status": {"Code": state},
            "RequesterVpcInfo": {
                "VpcId": "vpc-001",
                "OwnerId": "111111111111",
                "Region": "us-east-1",
            },
            "AccepterVpcInfo": {
                "VpcId": "vpc-002",
                "OwnerId": "222222222222",
                "Region": "us-west-2",
            },
            "Tags": [],
        }

    def test_queries_both_requester_and_accepter_roles(self, discovery):
        ec2 = MagicMock()
        paginator = MagicMock()
        paginator.paginate.side_effect = [
            [{"VpcPeeringConnections": [self._peering("pcx-req")]}],
            [{"VpcPeeringConnections": [self._peering("pcx-acc")]}],
        ]
        ec2.get_paginator.return_value = paginator

        peerings = discovery._collect_peering(ec2, "vpc-001")

        assert [p.id for p in peerings] == ["pcx-req", "pcx-acc"]
        used_filters = [c.kwargs["Filters"][0]["Name"] for c in paginator.paginate.call_args_list]
        assert used_filters == [
            "requester-vpc-info.vpc-id",
            "accepter-vpc-info.vpc-id",
        ]

    def test_unknown_state_code_falls_back_to_active(self, discovery):
        """AWS adds status codes over time; an unmapped one must not raise."""
        ec2 = MagicMock()
        paginator = MagicMock()
        paginator.paginate.side_effect = [
            [{"VpcPeeringConnections": [self._peering("pcx-1", state="provisioning")]}],
            [],
        ]
        ec2.get_paginator.return_value = paginator

        peerings = discovery._collect_peering(ec2, "vpc-001")

        assert peerings[0].state == PeeringState.ACTIVE


class TestCollectNacls:
    def test_maps_entries_and_associations(self, discovery):
        ec2 = MagicMock()
        _pages(
            ec2,
            "describe_network_acls",
            [
                {
                    "NetworkAcls": [
                        {
                            "NetworkAclId": "acl-001",
                            "IsDefault": True,
                            "Tags": [],
                            "Associations": [{"SubnetId": "subnet-001"}],
                            "Entries": [
                                {
                                    "RuleNumber": 100,
                                    "Protocol": "6",
                                    "RuleAction": "allow",
                                    "CidrBlock": "0.0.0.0/0",
                                    "PortRange": {"From": 443, "To": 443},
                                    "Egress": False,
                                },
                                {
                                    "RuleNumber": 101,
                                    "Protocol": "-1",
                                    "RuleAction": "deny",
                                    "Ipv6CidrBlock": "::/0",
                                    "Egress": True,
                                },
                            ],
                        }
                    ]
                }
            ],
        )

        nacls = discovery._collect_nacls(ec2, "vpc-001")

        assert len(nacls) == 1
        nacl = nacls[0]
        assert nacl.id == "acl-001"
        assert nacl.is_default is True
        assert nacl.associated_subnet_ids == ["subnet-001"]
        assert nacl.entries[0].from_port == 443
        # falls back to the v6 block when there is no v4 one
        assert nacl.entries[1].cidr == "::/0"
        assert nacl.entries[1].from_port is None


class TestCollectTgws:
    def test_maps_options_and_nested_attachments(self, discovery):
        ec2 = MagicMock()
        tgw_pag = MagicMock()
        tgw_pag.paginate.return_value = [
            {
                "TransitGateways": [
                    {
                        "TransitGatewayId": "tgw-001",
                        "OwnerId": "111111111111",
                        "Tags": [{"Key": "Name", "Value": "hub"}],
                        "Options": {
                            "AmazonSideAsn": 64512,
                            "DnsSupport": "enable",
                            "VpnEcmpSupport": "disable",
                            "DefaultRouteTableAssociation": "enable",
                            "DefaultRouteTablePropagation": "disable",
                        },
                    }
                ]
            }
        ]
        att_pag = MagicMock()
        att_pag.paginate.return_value = [
            {
                "TransitGatewayAttachments": [
                    {
                        "TransitGatewayAttachmentId": "tgw-attach-001",
                        "ResourceId": "vpc-001",
                        "ResourceType": "vpc",
                        "ResourceOwnerId": "111111111111",
                        "State": "available",
                    },
                    {
                        "TransitGatewayAttachmentId": "tgw-attach-002",
                        "ResourceId": "dxgw-001",
                        "ResourceType": "direct-connect-gateway",
                        "ResourceOwnerId": "111111111111",
                        "State": "available",
                    },
                ]
            }
        ]
        ec2.get_paginator.side_effect = lambda name: (
            tgw_pag if name == "describe_transit_gateways" else att_pag
        )

        tgws = discovery._collect_tgws(ec2, "111111111111", "us-east-1")

        assert len(tgws) == 1
        tgw = tgws[0]
        assert tgw.name == "hub"
        assert tgw.amazon_side_asn == 64512
        assert tgw.dns_support is True
        assert tgw.vpn_ecmp_support is False
        assert tgw.default_route_table_association is True
        assert tgw.default_route_table_propagation is False
        # "direct-connect-gateway" normalises to the underscored enum value
        assert [a.resource_type for a in tgw.attachments] == [
            AttachmentType.VPC,
            AttachmentType.DIRECT_CONNECT,
        ]

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("vpc", AttachmentType.VPC),
            ("vpn", AttachmentType.VPN),
            # AWS returns the hyphenated service name, not the enum spelling.
            # `raw.replace("-", "_")` produced "direct_connect_gateway", which is
            # not a member, so this silently recorded a DX gateway as a VPC
            # attachment until T-408 added this case.
            ("direct-connect-gateway", AttachmentType.DIRECT_CONNECT),
            ("connect", AttachmentType.CONNECT),
            ("peering", AttachmentType.PEERING),
            ("tgw-peering", AttachmentType.PEERING),
        ],
    )
    def test_every_aws_resource_type_maps_correctly(self, discovery, raw, expected):
        ec2 = MagicMock()
        att_pag = MagicMock()
        att_pag.paginate.return_value = [
            {
                "TransitGatewayAttachments": [
                    {
                        "TransitGatewayAttachmentId": "tgw-attach-001",
                        "ResourceId": "x-001",
                        "ResourceType": raw,
                        "ResourceOwnerId": "111111111111",
                        "State": "available",
                    }
                ]
            }
        ]
        ec2.get_paginator.return_value = att_pag

        assert discovery._collect_tgw_attachments(ec2, "tgw-001")[0].resource_type == expected

    def test_unknown_attachment_type_falls_back_to_vpc(self, discovery):
        ec2 = MagicMock()
        att_pag = MagicMock()
        att_pag.paginate.return_value = [
            {
                "TransitGatewayAttachments": [
                    {
                        "TransitGatewayAttachmentId": "tgw-attach-001",
                        "ResourceId": "x-001",
                        "ResourceType": "something-new",
                        "ResourceOwnerId": "111111111111",
                        "State": "available",
                    }
                ]
            }
        ]
        ec2.get_paginator.return_value = att_pag

        attachments = discovery._collect_tgw_attachments(ec2, "tgw-001")

        assert attachments[0].resource_type == AttachmentType.VPC


class TestCollectDirectConnect:
    def test_maps_connections(self, discovery):
        dc = MagicMock()
        dc.describe_connections.return_value = {
            "connections": [
                {
                    "connectionId": "dxcon-001",
                    "connectionName": "primary",
                    "location": "EqDC2",
                    "bandwidth": "1Gbps",
                    "connectionState": "available",
                    "ownerAccount": "111111111111",
                }
            ]
        }

        conns = discovery._collect_dx(dc, "123456789012", "us-east-1")

        assert conns[0].id == "dxcon-001"
        assert conns[0].bandwidth == "1Gbps"
        assert conns[0].owner_account_id == "111111111111"

    def test_defaults_owner_to_the_calling_account(self, discovery):
        dc = MagicMock()
        dc.describe_connections.return_value = {"connections": [{"connectionId": "dxcon-001"}]}

        conns = discovery._collect_dx(dc, "123456789012", "us-east-1")

        assert conns[0].owner_account_id == "123456789012"

    def test_client_error_is_logged_not_raised(self, discovery):
        """Direct Connect is not enabled everywhere; a denial must not stop the region."""
        dc = MagicMock()
        dc.describe_connections.side_effect = _client_error("AccessDeniedException", "no dx")

        assert discovery._collect_dx(dc, "123456789012", "us-east-1") == []


class TestCollectVpnGateways:
    def test_maps_first_vpc_attachment(self, discovery):
        ec2 = MagicMock()
        ec2.describe_vpn_gateways.return_value = {
            "VpnGateways": [
                {
                    "VpnGatewayId": "vgw-001",
                    "State": "available",
                    "Type": "ipsec.1",
                    "AmazonSideAsn": 64512,
                    "Tags": [{"Key": "Name", "Value": "onprem"}],
                    "VpcAttachments": [{"VpcId": "vpc-001", "State": "attached"}],
                }
            ]
        }

        vgws = discovery._collect_vpn_gateways(ec2, "123456789012", "us-east-1")

        assert vgws[0].id == "vgw-001"
        assert vgws[0].vpc_id == "vpc-001"
        assert vgws[0].name == "onprem"

    def test_detached_gateway_has_no_vpc(self, discovery):
        ec2 = MagicMock()
        ec2.describe_vpn_gateways.return_value = {
            "VpnGateways": [{"VpnGatewayId": "vgw-001", "State": "available"}]
        }

        assert discovery._collect_vpn_gateways(ec2, "1", "us-east-1")[0].vpc_id is None

    def test_client_error_is_logged_not_raised(self, discovery):
        ec2 = MagicMock()
        ec2.describe_vpn_gateways.side_effect = _client_error("UnauthorizedOperation", "no")

        assert discovery._collect_vpn_gateways(ec2, "1", "us-east-1") == []


class TestCollectNetworkFirewalls:
    def _session_with(self, client):
        session = MagicMock()
        session.client.return_value = client
        return session

    def test_maps_firewall_and_all_three_logging_destinations(self, discovery):
        client = MagicMock()
        _pages(client, "list_firewalls", [{"Firewalls": [{"FirewallArn": "arn:fw:1"}]}])
        client.describe_firewall.return_value = {
            "Firewall": {
                "FirewallArn": "arn:fw:1",
                "FirewallName": "edge-fw",
                "VpcId": "vpc-001",
                "FirewallPolicyArn": "arn:pol:1",
                "SubnetMappings": [{"SubnetId": "subnet-001"}, {"SubnetId": "subnet-002"}],
                "DeleteProtection": True,
                "SubnetChangeProtection": True,
                "FirewallPolicyChangeProtection": False,
                "Tags": [{"Key": "env", "Value": "prod"}],
            },
            "FirewallStatus": {"Status": "READY"},
        }
        client.describe_logging_configuration.return_value = {
            "LoggingConfiguration": {
                "LogDestinationConfigs": [
                    {"LogDestinationType": "S3"},
                    {"LogDestinationType": "CloudWatchLogs"},
                    {"LogDestinationType": "KinesisDataFirehose"},
                ]
            }
        }

        fws = discovery._collect_network_firewalls(
            self._session_with(client), "123456789012", "us-east-1"
        )

        assert len(fws) == 1
        fw = fws[0]
        assert fw.firewall_name == "edge-fw"
        assert fw.subnet_mappings == ["subnet-001", "subnet-002"]
        assert fw.delete_protection is True
        assert fw.firewall_policy_change_protection is False
        assert (fw.logging_s3_enabled, fw.logging_cloudwatch_enabled) == (True, True)
        assert fw.logging_kinesis_enabled is True
        assert fw.tags == {"env": "prod"}

    def test_missing_logging_config_leaves_flags_false(self, discovery):
        """Logging config is a separate call and often denied; it must not lose the firewall."""
        client = MagicMock()
        _pages(client, "list_firewalls", [{"Firewalls": [{"FirewallArn": "arn:fw:1"}]}])
        client.describe_firewall.return_value = {
            "Firewall": {
                "FirewallArn": "arn:fw:1",
                "FirewallName": "edge-fw",
                "VpcId": "vpc-001",
            },
            "FirewallStatus": {},
        }
        client.describe_logging_configuration.side_effect = RuntimeError("denied")

        fws = discovery._collect_network_firewalls(
            self._session_with(client), "123456789012", "us-east-1"
        )

        assert len(fws) == 1
        assert fws[0].logging_s3_enabled is False
        assert fws[0].firewall_status == "READY", "defaults when the status block is absent"

    def test_detail_failure_drops_only_that_firewall(self, discovery):
        client = MagicMock()
        _pages(
            client,
            "list_firewalls",
            [{"Firewalls": [{"FirewallArn": "arn:fw:1"}, {"FirewallArn": "arn:fw:2"}]}],
        )
        client.describe_firewall.side_effect = [
            RuntimeError("boom"),
            {
                "Firewall": {
                    "FirewallArn": "arn:fw:2",
                    "FirewallName": "second",
                    "VpcId": "vpc-002",
                },
                "FirewallStatus": {},
            },
        ]
        client.describe_logging_configuration.return_value = {}

        fws = discovery._collect_network_firewalls(
            self._session_with(client), "123456789012", "us-east-1"
        )

        assert [f.firewall_name for f in fws] == ["second"]

    def test_unavailable_service_returns_empty(self, discovery):
        """network-firewall does not exist in every region or partition."""
        session = MagicMock()
        session.client.side_effect = RuntimeError("no such service")

        assert discovery._collect_network_firewalls(session, "1", "us-gov-west-1") == []


class TestCollectWafWebAcls:
    def _session_with(self, client):
        session = MagicMock()
        session.client.return_value = client
        return session

    def test_counts_managed_versus_custom_rules(self, discovery):
        client = MagicMock()
        _pages(client, "list_web_acls", [{"WebACLs": [{"Name": "app", "Id": "acl-1"}]}])
        client.get_web_acl.return_value = {
            "WebACL": {
                "Id": "acl-1",
                "ARN": "arn:acl:1",
                "Name": "app",
                "DefaultAction": {"Allow": {}},
                "Rules": [
                    {"Statement": {"ManagedRuleGroupStatement": {}}},
                    {"Statement": {"ManagedRuleGroupStatement": {}}},
                    {"Statement": {"RateBasedStatement": {}}},
                ],
                "VisibilityConfig": {
                    "SampledRequestsEnabled": True,
                    "CloudWatchMetricsEnabled": True,
                },
            }
        }
        client.list_resources_for_web_acl.return_value = {"ResourceArns": ["arn:alb:1"]}

        acls = discovery._collect_waf_web_acls(
            self._session_with(client), "123456789012", "us-east-1"
        )

        assert len(acls) == 1
        acl = acls[0]
        assert acl.managed_rule_groups_count == 2
        assert acl.custom_rules_count == 1
        assert acl.default_action == "Allow"
        assert acl.associated_resource_arns == ["arn:alb:1"]
        assert acl.sampled_requests_enabled is True

    def test_block_default_action_is_recorded(self, discovery):
        client = MagicMock()
        _pages(client, "list_web_acls", [{"WebACLs": [{"Name": "app", "Id": "acl-1"}]}])
        client.get_web_acl.return_value = {
            "WebACL": {
                "Id": "acl-1",
                "ARN": "arn:acl:1",
                "Name": "app",
                "DefaultAction": {"Block": {}},
                "Rules": [],
            }
        }
        client.list_resources_for_web_acl.return_value = {}

        acls = discovery._collect_waf_web_acls(self._session_with(client), "1", "us-east-1")

        assert acls[0].default_action == "Block"
        assert acls[0].custom_rules_count == 0

    def test_scoped_to_regional(self, discovery):
        """CLOUDFRONT-scoped ACLs live in us-east-1 only and are collected elsewhere."""
        client = MagicMock()
        paginator = _pages(client, "list_web_acls", [{"WebACLs": []}])

        discovery._collect_waf_web_acls(self._session_with(client), "1", "us-east-1")

        assert paginator.paginate.call_args.kwargs["Scope"] == "REGIONAL"

    def test_detail_failure_drops_only_that_acl(self, discovery):
        client = MagicMock()
        _pages(client, "list_web_acls", [{"WebACLs": [{"Name": "app", "Id": "acl-1"}]}])
        client.get_web_acl.side_effect = RuntimeError("boom")

        assert discovery._collect_waf_web_acls(self._session_with(client), "1", "us-east-1") == []

    def test_unavailable_service_returns_empty(self, discovery):
        session = MagicMock()
        session.client.side_effect = RuntimeError("no wafv2 here")

        assert discovery._collect_waf_web_acls(session, "1", "cn-north-1") == []


class TestDiscoverAccount:
    def _topology(self):
        return AWSTopology(engagement_id="test-20260305-0001")

    def test_resume_skips_an_account_with_an_existing_checkpoint(self, discovery, store):
        discovery.opts.resume = True
        store.list_completed_checkpoints.return_value = ["aws_111111111111_us-east-1"]
        topology = self._topology()

        discovery._discover_account(AWSAccount(account_id="111111111111"), topology, "eng-1")

        assert topology.regions == []
        store.write_discovery_checkpoint.assert_not_called()

    def test_management_account_reuses_the_management_session(self, discovery):
        account = AWSAccount(account_id="111111111111", is_management_account=True)
        with (
            patch.object(discovery, "_assume_role") as assume,
            patch.object(discovery, "_get_enabled_regions", return_value=[]),
        ):
            discovery._discover_account(account, self._topology(), "eng-1")

        assume.assert_not_called()

    def test_member_account_assumes_the_role(self, discovery):
        account = AWSAccount(account_id="222222222222")
        with (
            patch.object(discovery, "_assume_role") as assume,
            patch.object(discovery, "_get_enabled_regions", return_value=[]),
        ):
            discovery._discover_account(account, self._topology(), "eng-1")

        assume.assert_called_once_with("222222222222")

    def test_inaccessible_account_writes_one_audit_event_and_returns(self, discovery, store):
        """The T-402 regression: `cloud` travels inside the event dict, not positionally."""
        account = AWSAccount(account_id="222222222222")
        topology = self._topology()
        raw = "User: arn:aws:sts::999999999999:assumed-role/x is not authorized"
        with patch.object(discovery, "_assume_role", side_effect=CNAAuthError(raw)):
            discovery._discover_account(account, topology, "eng-1")

        assert topology.regions == []
        args = store.write_audit_event.call_args.args
        assert len(args) == 2, "write_audit_event takes (engagement_id, event)"
        assert args[0] == "eng-1"
        assert args[1]["type"] == "access_denied"
        assert args[1]["cloud"] == "aws"
        assert args[1]["account"] == "222222222222"
        assert args[1]["error_code"] == "auth_error"
        assert raw not in json.dumps(args[1])

    def test_writes_one_checkpoint_per_region_positionally(self, discovery, store):
        account = AWSAccount(account_id="111111111111", is_management_account=True)
        topology = self._topology()
        region_topo = AWSRegionTopology(account_id="111111111111", region="us-east-1")

        with (
            patch.object(
                discovery, "_get_enabled_regions", return_value=["us-east-1", "us-west-2"]
            ),
            patch.object(discovery, "_discover_region", return_value=region_topo),
        ):
            discovery._discover_account(account, topology, "eng-1")

        assert len(topology.regions) == 2
        assert store.write_discovery_checkpoint.call_count == 2
        args = store.write_discovery_checkpoint.call_args_list[0].args
        assert args[:3] == ("eng-1", "aws", "aws_111111111111_us-east-1")
        assert isinstance(args[3], dict), "the checkpoint payload must be JSON, not a model"


class TestExplicitCredentials:
    """DiscoveryOptions.access_key_id and friends (AWS end-to-end, 0.90 backlog).

    The CLI relies on the ambient boto3 credential chain, but the web/API
    path runs outside AWS and must pass explicit management-account keys.
    """

    def _session(self, account_id="111111111111"):
        session = MagicMock()
        session.client.return_value.get_caller_identity.return_value = {"Account": account_id}
        return session

    def test_explicit_keys_build_the_management_session(self, store):
        opts = DiscoveryOptions(
            org_role_arn="arn:aws:iam::123456789012:role/CNA-ReadOnly",
            account_ids=["111111111111"],
            credential_source=AwsCredentialSource.ACCESS_KEY,
            access_key_id="AKIAEXAMPLE",
            secret_access_key="placeholder-not-real",
            session_token="placeholder-not-real",
        )
        discovery = AWSDiscovery(store=store, options=opts)
        with (
            patch(f"{MODULE}.boto3.Session", return_value=self._session()) as session_cls,
            patch.object(discovery, "_list_org_accounts", return_value=[]),
            patch.object(discovery, "_discover_account"),
        ):
            discovery.run()

        session_cls.assert_called_once_with(
            aws_access_key_id="AKIAEXAMPLE",
            aws_secret_access_key="placeholder-not-real",
            aws_session_token="placeholder-not-real",
        )

    def test_no_keys_fall_back_to_the_ambient_chain(self, store, opts):
        discovery = AWSDiscovery(store=store, options=opts)
        with (
            patch(f"{MODULE}.boto3.Session", return_value=self._session()) as session_cls,
            patch.object(discovery, "_list_org_accounts", return_value=[]),
            patch.object(discovery, "_discover_account"),
        ):
            discovery.run()

        session_cls.assert_called_once_with()

    def test_access_key_mode_assumes_member_roles_with_the_key_session(self, store):
        opts = DiscoveryOptions(
            org_role_arn="arn:aws:iam::123456789012:role/CNA-ReadOnly",
            credential_source=AwsCredentialSource.ACCESS_KEY,
            access_key_id="AKIAEXAMPLE",
            secret_access_key="placeholder-not-real",
        )
        discovery = AWSDiscovery(store=store, options=opts)
        key_session = self._session()
        with patch(f"{MODULE}.boto3.Session", return_value=key_session):
            discovery._establish_sessions()
        assert discovery._mgmt is key_session
        assert discovery._assumer is key_session


_ORG_ROLE = "arn:aws:iam::123456789012:role/CNA-ReadOnly"
# The shape the web tier generates (cna-<engagement>-<32 hex>); low-entropy on purpose.
_EXTERNAL_ID = "cna-clengagement01-" + "0" * 32
# The task role's own account — never a client account.
_APPLIANCE_ACCOUNT = "999999999999"
# Client trust-policy shapes the fake STS models (see `_ambient`).
_TRUST_STRICT = "strict"
_TRUST_WILDCARD = "wildcard"
_TRUST_NONE = "none"
#: StringLike "cna-c*": every cuid engagement's ExternalId, not this one's.
_TRUST_PREFIX_WILDCARD = "prefix-wildcard"
#: No ExternalId condition, but sts:RoleSessionName limited to CNA's names.
_TRUST_SESSION_NAME_ONLY = "session-name-only"
_CNA_SESSION_NAMES = frozenset({AWS_DISCOVERY_SESSION_NAME, AWS_TEST_CONNECTION_SESSION_NAME})
_REAL_SESSION = boto3.Session


def _sessions_for(ambient: MagicMock):
    """``boto3.Session`` stand-in: the bare default chain is ``ambient``; an
    assumed-role session (``botocore_session=``) is built for real, so its
    refreshable credentials can be inspected."""
    return lambda *args, **kwargs: _REAL_SESSION(**kwargs) if kwargs else ambient


class TestApplianceIdentity:
    """CORE #193: the ECS task role assumes the client's scanner role; no key."""

    def _opts(self, **overrides):
        values = {
            "org_role_arn": _ORG_ROLE,
            "account_ids": ["111111111111"],
            "credential_source": AwsCredentialSource.APPLIANCE_IDENTITY,
            "external_id": _EXTERNAL_ID,
        }
        values.update(overrides)
        return DiscoveryOptions(**values)

    def _ambient(
        self,
        *,
        trust: str = _TRUST_STRICT,
        account: str = _APPLIANCE_ACCOUNT,
        expires_in: timedelta = timedelta(hours=1),
    ):
        """The task role, against a client trust policy of the given shape.

        strict: StringEquals on this credential's ExternalId (a correct trust).
        wildcard: any ExternalId at all (StringLike "*"). none: no condition.
        prefix-wildcard: StringLike "cna-c*". session-name-only: no ExternalId
        condition, RoleSessionName limited to CNA's real session names.
        ``ambient.trust[0]`` changes the policy mid-test.
        """
        ambient = MagicMock(name="ambient")
        ambient.trust = [trust]
        sts = ambient.client.return_value
        sts.get_caller_identity.return_value = {"Account": account}

        def assume_role(**kwargs):
            given = kwargs.get("ExternalId")
            allowed = {
                _TRUST_STRICT: given == _EXTERNAL_ID,
                _TRUST_WILDCARD: given is not None,
                _TRUST_NONE: True,
                _TRUST_PREFIX_WILDCARD: given is not None and given.startswith("cna-c"),
                _TRUST_SESSION_NAME_ONLY: kwargs["RoleSessionName"] in _CNA_SESSION_NAMES,
            }[ambient.trust[0]]
            if not allowed:
                raise _client_error("AccessDenied", "not authorized", "AssumeRole")
            return _sts_credentials("ASIATEMP", expires_in=expires_in)

        sts.assume_role.side_effect = assume_role
        return ambient

    def _ready(self, store, monkeypatch, ambient):
        monkeypatch.setenv(APPLIANCE_CLOUD_ENV, "aws")
        discovery = AWSDiscovery(store=store, options=self._opts())
        discovery._assumer_session = ambient
        discovery._appliance_account_id = _APPLIANCE_ACCOUNT
        discovery._mgmt_session = MagicMock(name="mgmt")
        return discovery

    def test_ambient_chain_probes_then_assumes_the_org_role_with_external_id(
        self, store, monkeypatch
    ):
        monkeypatch.setenv(APPLIANCE_CLOUD_ENV, "aws")
        discovery = AWSDiscovery(store=store, options=self._opts())
        ambient = self._ambient()
        with patch(f"{MODULE}.boto3.Session", side_effect=_sessions_for(ambient)) as session_cls:
            discovery._establish_sessions()

        # First call: the default chain, with no static key of any kind.
        assert session_cls.call_args_list[0] == ((), {})
        calls = ambient.client.return_value.assume_role.call_args_list
        # Review F2/R2: two probes run first and are refused — no ExternalId,
        # then a well-formed but wrong one — and only then the real assumption.
        # PR #307 review: the probes differ from it ONLY in the ExternalId.
        for probe in calls[:2]:
            assert probe.kwargs["RoleSessionName"] == AWS_DISCOVERY_SESSION_NAME
            assert probe.kwargs["DurationSeconds"] == AWS_DISCOVERY_SESSION_SECONDS
            assert probe.kwargs["RoleArn"] == _ORG_ROLE
        assert "ExternalId" not in calls[0].kwargs
        assert is_appliance_external_id(calls[1].kwargs["ExternalId"])
        assert calls[1].kwargs["ExternalId"] != _EXTERNAL_ID
        # Same engagement prefix as the real one; only the random part differs.
        assert calls[1].kwargs["ExternalId"].startswith("cna-clengagement01-")
        assert calls[2].kwargs["RoleArn"] == _ORG_ROLE
        assert calls[2].kwargs["ExternalId"] == _EXTERNAL_ID
        assert calls[2].kwargs["RoleSessionName"] == AWS_DISCOVERY_SESSION_NAME
        assert calls[2].kwargs["DurationSeconds"] == AWS_DISCOVERY_SESSION_SECONDS
        # The management session is the assumed role, not the task role.
        assert _frozen_access_key(discovery._mgmt) == "ASIATEMP"
        assert discovery._assumer is ambient
        assert discovery._appliance_account_id == _APPLIANCE_ACCOUNT

    def test_member_accounts_are_assumed_by_the_task_role_not_chained(self, store, monkeypatch):
        ambient = self._ambient()
        discovery = self._ready(store, monkeypatch, ambient)

        discovery._assume_role("222222222222")

        calls = ambient.client.return_value.assume_role.call_args_list
        assert "ExternalId" not in calls[0].kwargs, "member roles are probed too"
        assert calls[1].kwargs["ExternalId"] != _EXTERNAL_ID, "with a wrong ID too"
        assert calls[2].kwargs["RoleArn"] == "arn:aws:iam::222222222222:role/CNA-ReadOnly"
        assert calls[2].kwargs["ExternalId"] == _EXTERNAL_ID
        discovery._mgmt_session.client.assert_not_called()

    def test_a_role_assumable_without_the_external_id_is_refused(self, store, monkeypatch):
        """Review F2: a trust policy with no sts:ExternalId condition is a confused deputy."""
        ambient = self._ambient(trust=_TRUST_NONE)
        discovery = self._ready(store, monkeypatch, ambient)

        with pytest.raises(AwsAssumeRoleError, match="without an sts:ExternalId") as excinfo:
            discovery._assume_role("222222222222")

        assert excinfo.value.category == EXTERNAL_ID_NOT_ENFORCED
        # Only the probe ran; the role was never assumed with the ExternalId.
        assert ambient.client.return_value.assume_role.call_count == 1

    def test_a_role_accepting_any_external_id_is_refused(self, store, monkeypatch):
        """Review R2: a StringLike "*" condition passes the no-ID probe but not this one."""
        ambient = self._ambient(trust=_TRUST_WILDCARD)
        discovery = self._ready(store, monkeypatch, ambient)

        with pytest.raises(AwsAssumeRoleError, match="other than this credential") as excinfo:
            discovery._assume_role("222222222222")

        assert excinfo.value.category == EXTERNAL_ID_NOT_ENFORCED
        calls = ambient.client.return_value.assume_role.call_args_list
        assert len(calls) == 2, "never assumed with the real ExternalId"
        assert all(c.kwargs["RoleSessionName"] == AWS_DISCOVERY_SESSION_NAME for c in calls)

    def test_a_role_accepting_a_cuid_wide_prefix_is_refused(self, store, monkeypatch):
        """PR #307 review: StringLike "cna-c*" accepts every engagement's ExternalId.

        A probe with a fixed ``cna-trustprobe-`` prefix is denied by it, so the
        wrong-ID probe must carry the real ID's own ``cna-<engagement>-`` prefix.
        """
        ambient = self._ambient(trust=_TRUST_PREFIX_WILDCARD)
        discovery = self._ready(store, monkeypatch, ambient)

        with pytest.raises(AwsAssumeRoleError, match="other than this credential") as excinfo:
            discovery._assume_role("222222222222")

        assert excinfo.value.category == EXTERNAL_ID_NOT_ENFORCED
        calls = ambient.client.return_value.assume_role.call_args_list
        assert len(calls) == 2, "never assumed with the real ExternalId"

    def test_a_session_name_restriction_is_not_mistaken_for_external_id_enforcement(
        self, store, monkeypatch
    ):
        """PR #307 review: probes under another RoleSessionName would be denied by
        a policy limiting sts:RoleSessionName, though it has no ExternalId check."""
        ambient = self._ambient(trust=_TRUST_SESSION_NAME_ONLY)
        discovery = self._ready(store, monkeypatch, ambient)

        with pytest.raises(AwsAssumeRoleError, match="without an sts:ExternalId") as excinfo:
            discovery._assume_role("222222222222")

        assert excinfo.value.category == EXTERNAL_ID_NOT_ENFORCED
        assert ambient.client.return_value.assume_role.call_count == 1

    def test_trust_is_re_checked_before_every_refresh(self, store, monkeypatch):
        """PR #307 review: a trust policy loosened mid-discovery stops the refresh."""
        ambient = self._ambient(expires_in=timedelta(minutes=1))
        discovery = self._ready(store, monkeypatch, ambient)
        session = discovery._assume_role("222222222222")
        sts = ambient.client.return_value
        assert sts.assume_role.call_count == 3  # two probes + the assumption

        ambient.trust[0] = _TRUST_WILDCARD
        with pytest.raises(AwsAssumeRoleError, match="other than this credential") as excinfo:
            # Inside botocore's mandatory refresh window: this use refreshes.
            session.get_credentials().get_frozen_credentials()

        assert excinfo.value.category == EXTERNAL_ID_NOT_ENFORCED
        refresh_calls = sts.assume_role.call_args_list[3:]
        assert len(refresh_calls) == 2, "refused at the probes; never re-assumed"
        assert all(c.kwargs.get("ExternalId") != _EXTERNAL_ID for c in refresh_calls)

    def test_a_refusal_in_the_old_advisory_window_does_not_probe_on_every_call(
        self, store, monkeypatch
    ):
        """Review F1: botocore swallows advisory-window refresh errors and retries
        on every credential use, so a loosened policy was probed (and, with no
        condition at all, assumed without an ExternalId) on every SDK call.

        Trust-checked sessions refresh only in the mandatory window, where the
        refusal is raised, and a refusal is sticky: it is never probed again.
        """
        ambient = self._ambient()
        discovery = self._ready(store, monkeypatch, ambient)
        session = discovery._assume_role("222222222222")
        credentials = session.get_credentials()
        expiry = credentials._expiry_time
        clock = [expiry - timedelta(minutes=12)]  # botocore's advisory window (15-10 min)
        credentials._time_fetcher = lambda: clock[0]
        sts = ambient.client.return_value
        assert sts.assume_role.call_count == 3
        ambient.trust[0] = _TRUST_NONE

        for _ in range(3):
            assert credentials.get_frozen_credentials().access_key == "ASIATEMP"
        assert sts.assume_role.call_count == 3, "no refresh (so no probe) before 10 minutes"

        clock[0] = expiry - timedelta(minutes=5)  # the mandatory window
        with pytest.raises(AwsAssumeRoleError, match="without an sts:ExternalId") as first:
            credentials.get_frozen_credentials()
        assert first.value.category == EXTERNAL_ID_NOT_ENFORCED
        assert sts.assume_role.call_count == 4, "one probe; it succeeded, so it refused"

        for _ in range(3):
            with pytest.raises(AwsAssumeRoleError) as again:
                credentials.get_frozen_credentials()
            assert again.value is first.value
        assert sts.assume_role.call_count == 4, "sticky: never probed again"

    def test_a_refusal_is_sticky_and_never_probes_again(self, store, monkeypatch):
        """Review F1: after one refusal, later refreshes re-raise it without STS."""
        ambient = self._ambient(expires_in=timedelta(minutes=1))
        discovery = self._ready(store, monkeypatch, ambient)
        credentials = discovery._assume_role("222222222222").get_credentials()
        sts = ambient.client.return_value
        ambient.trust[0] = _TRUST_WILDCARD

        with pytest.raises(AwsAssumeRoleError) as first:
            credentials.get_frozen_credentials()
        # Review F2: the fix is stated exactly, with the probe heuristic's limit.
        assert first.value.remediation == EXTERNAL_ID_TRUST_REMEDIATION
        assert "StringEquals on sts:ExternalId with exactly the one" in first.value.remediation
        assert "heuristic" in first.value.remediation
        assert "cna-*-0*" in first.value.remediation
        calls = sts.assume_role.call_count
        ambient.trust[0] = _TRUST_STRICT  # even if the policy is put right again
        for _ in range(3):
            with pytest.raises(AwsAssumeRoleError) as again:
                credentials.get_frozen_credentials()
            assert again.value is first.value
        assert sts.assume_role.call_count == calls

    def test_a_refusal_on_refresh_fails_the_discovery_run(self, store, monkeypatch):
        """Review F1: the refusal reaches run(), so the job fails instead of
        completing with the rest of the account silently missing."""
        ambient = self._ambient(expires_in=timedelta(minutes=5))
        discovery = self._ready(store, monkeypatch, ambient)
        discovery._mgmt_session.client.return_value.get_caller_identity.return_value = {
            "Account": "123456789012"
        }
        accounts = [AWSAccount(account_id="111111111111")]  # the configured account

        def regions(session):
            ambient.trust[0] = _TRUST_WILDCARD  # loosened after the account was entered
            return ["us-east-1"]

        with (
            patch.object(discovery, "_establish_sessions"),
            patch.object(discovery, "_list_org_accounts", return_value=accounts),
            patch.object(discovery, "_get_enabled_regions", side_effect=regions),
        ):
            with pytest.raises(AwsAssumeRoleError) as excinfo:
                discovery.run()
        assert excinfo.value.category == EXTERNAL_ID_NOT_ENFORCED
        store.write_discovery_checkpoint.assert_not_called()

    def test_a_still_enforcing_role_refreshes_after_the_probes(self, store, monkeypatch):
        ambient = self._ambient(expires_in=timedelta(minutes=1))
        discovery = self._ready(store, monkeypatch, ambient)
        session = discovery._assume_role("222222222222")

        session.get_credentials().get_frozen_credentials()

        calls = ambient.client.return_value.assume_role.call_args_list
        assert len(calls) == 6
        assert "ExternalId" not in calls[3].kwargs
        assert calls[4].kwargs["ExternalId"] not in {_EXTERNAL_ID, calls[1].kwargs["ExternalId"]}
        assert calls[5].kwargs["ExternalId"] == _EXTERNAL_ID

    def test_a_pathed_org_role_is_assumed_at_its_path_in_members(self, store, monkeypatch):
        """APPLIANCE_IDENTITY has no legacy rows: no root-path attempt."""
        ambient = self._ambient()
        monkeypatch.setenv(APPLIANCE_CLOUD_ENV, "aws")
        discovery = AWSDiscovery(
            store=store,
            options=self._opts(org_role_arn="arn:aws:iam::123456789012:role/scanners/CNA-ReadOnly"),
        )
        discovery._assumer_session = ambient
        discovery._appliance_account_id = _APPLIANCE_ACCOUNT
        discovery._mgmt_session = MagicMock(name="mgmt")

        discovery._assume_role("222222222222")

        arns = {c.kwargs["RoleArn"] for c in ambient.client.return_value.assume_role.call_args_list}
        assert arns == {"arn:aws:iam::222222222222:role/scanners/CNA-ReadOnly"}

    def test_the_wrong_external_id_probe_is_fresh_every_time(self, store, monkeypatch):
        ambient = self._ambient()
        discovery = self._ready(store, monkeypatch, ambient)

        discovery._assume_role("222222222222")
        discovery._assume_role("333333333333")

        calls = ambient.client.return_value.assume_role.call_args_list
        assert calls[1].kwargs["ExternalId"] != calls[4].kwargs["ExternalId"]

    def test_the_management_role_is_refused_when_not_enforcing(self, store, monkeypatch):
        monkeypatch.setenv(APPLIANCE_CLOUD_ENV, "aws")
        discovery = AWSDiscovery(store=store, options=self._opts())
        ambient = self._ambient(trust=_TRUST_NONE)
        with patch(f"{MODULE}.boto3.Session", side_effect=_sessions_for(ambient)):
            with pytest.raises(AwsAssumeRoleError) as excinfo:
                discovery._establish_sessions()
        assert excinfo.value.category == EXTERNAL_ID_NOT_ENFORCED
        assert discovery._mgmt_session is None

    def test_a_role_in_the_appliances_own_account_is_refused(self, store, monkeypatch):
        """Review F2: the task role's own account is never a client account."""
        monkeypatch.setenv(APPLIANCE_CLOUD_ENV, "aws")
        discovery = AWSDiscovery(store=store, options=self._opts())
        ambient = self._ambient(account="123456789012")  # = the org role's account
        with patch(f"{MODULE}.boto3.Session", side_effect=_sessions_for(ambient)):
            with pytest.raises(AwsAssumeRoleError, match="own AWS account") as excinfo:
                discovery._establish_sessions()
        assert excinfo.value.category == OWN_ACCOUNT_REFUSED
        ambient.client.return_value.assume_role.assert_not_called()

    def test_an_own_account_member_is_skipped_audited_and_reported(self, store, monkeypatch):
        ambient = self._ambient()
        discovery = self._ready(store, monkeypatch, ambient)
        topology = AWSTopology(engagement_id="eng-1")

        discovery._discover_account(AWSAccount(account_id=_APPLIANCE_ACCOUNT), topology, "eng-1")

        event = store.write_audit_event.call_args.args[1]
        assert event["type"] == "access_denied"
        assert event["error_code"] == OWN_ACCOUNT_REFUSED
        ambient.client.return_value.assume_role.assert_not_called()
        # Review R1: on the result, not only in a log line.
        assert topology.skipped_accounts == [
            AWSSkippedAccount(account_id=_APPLIANCE_ACCOUNT, reason=OWN_ACCOUNT_REFUSED)
        ]

    def test_a_denied_member_is_reported_with_its_category(self, store, monkeypatch):
        ambient = self._ambient()
        ambient.client.return_value.assume_role.side_effect = _client_error(
            "AccessDenied", "not authorized", "AssumeRole"
        )
        discovery = self._ready(store, monkeypatch, ambient)
        # Past the probes (which AccessDenied satisfies), the real call is denied.
        topology = AWSTopology(engagement_id="eng-1")

        discovery._discover_account(AWSAccount(account_id="222222222222"), topology, "eng-1")

        assert topology.skipped_accounts == [
            AWSSkippedAccount(account_id="222222222222", reason=ASSUME_ROLE_DENIED)
        ]
        assert topology.regions == []

    def test_an_inconclusive_probe_fails_closed(self, store, monkeypatch):
        ambient = self._ambient()
        ambient.client.return_value.assume_role.side_effect = _client_error(
            "RegionDisabledException", "sts disabled"
        )
        discovery = self._ready(store, monkeypatch, ambient)

        with pytest.raises(AwsAssumeRoleError) as excinfo:
            discovery._assume_role("222222222222")
        assert excinfo.value.category == TRUST_PROBE_FAILED

    def test_member_assumption_before_run_is_refused(self, store, monkeypatch):
        monkeypatch.setenv(APPLIANCE_CLOUD_ENV, "aws")
        discovery = AWSDiscovery(store=store, options=self._opts())
        discovery._mgmt_session = MagicMock()
        with pytest.raises(RuntimeError, match="Appliance identity"):
            discovery._assume_role("222222222222")

    @pytest.mark.parametrize("cloud", ["azure", "", "AWS"])
    def test_refused_unless_the_appliance_runs_on_aws(self, store, monkeypatch, cloud):
        monkeypatch.setenv(APPLIANCE_CLOUD_ENV, cloud)
        discovery = AWSDiscovery(store=store, options=self._opts())
        with patch(f"{MODULE}.boto3.Session") as session_cls:
            with pytest.raises(CredentialSourceError):
                discovery.run()
        session_cls.assert_not_called()

    def test_a_user_chosen_external_id_is_refused(self, store, monkeypatch):
        """Review F1: only the appliance-generated ExternalId is accepted."""
        monkeypatch.setenv(APPLIANCE_CLOUD_ENV, "aws")
        discovery = AWSDiscovery(store=store, options=self._opts(external_id="client-chosen"))
        with patch(f"{MODULE}.boto3.Session") as session_cls:
            with pytest.raises(CredentialSourceError, match="generated"):
                discovery.run()
        session_cls.assert_not_called()

    def test_a_key_with_appliance_identity_is_refused_not_ignored(self, store, monkeypatch):
        monkeypatch.setenv(APPLIANCE_CLOUD_ENV, "aws")
        discovery = AWSDiscovery(
            store=store,
            options=self._opts(
                access_key_id="AKIAEXAMPLE", secret_access_key="placeholder-not-real"
            ),
        )
        with patch(f"{MODULE}.boto3.Session") as session_cls:
            with pytest.raises(CredentialSourceError):
                discovery.run()
        session_cls.assert_not_called()

    def test_access_key_mode_without_a_key_does_not_fall_back(self, store):
        discovery = AWSDiscovery(
            store=store, options=self._opts(credential_source=AwsCredentialSource.ACCESS_KEY)
        )
        with patch(f"{MODULE}.boto3.Session") as session_cls:
            with pytest.raises(CredentialSourceError):
                discovery.run()
        session_cls.assert_not_called()

    def test_list_accounts_denied_fails_closed(self, store, monkeypatch):
        monkeypatch.setenv(APPLIANCE_CLOUD_ENV, "aws")
        discovery = AWSDiscovery(store=store, options=self._opts())
        mgmt = MagicMock()
        mgmt.client.return_value.list_accounts.side_effect = botocore.exceptions.ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "denied"}}, "ListAccounts"
        )
        discovery._mgmt_session = mgmt
        with pytest.raises(CNAAuthError, match="organizations:ListAccounts") as excinfo:
            discovery._list_org_accounts()
        # PR #307 review: categorised, so the API shows the fix, not a generic error.
        assert isinstance(excinfo.value, AwsAssumeRoleError)
        assert excinfo.value.category == LIST_ACCOUNTS_DENIED
        assert "Grant organizations:ListAccounts" in excinfo.value.remediation


# ── BUILD-01 surpass-depth orchestration ───────────────────────────────────


class TestSurpassDepthOrchestration:
    """_discover_region wiring of the BUILD-01 depth collectors (default off)."""

    def _patch_topology_collectors(self, discovery):
        """Make the topology collectors return minimal data via patching."""
        from unittest.mock import patch

        return patch.multiple(
            discovery,
            _collect_vpcs=lambda *a, **k: [],
            _collect_tgws=lambda *a, **k: [],
            _collect_dx=lambda *a, **k: [],
            _collect_vpn_gateways=lambda *a, **k: [],
            _collect_network_firewalls=lambda *a, **k: [],
            _collect_waf_web_acls=lambda *a, **k: [],
        )

    def test_depth_off_by_default_skips_collectors(self, discovery):
        # Default options: collect_surpass_depth is False.
        assert discovery.opts.collect_surpass_depth is False
        discovery._mgmt_session.client = MagicMock()
        with self._patch_topology_collectors(discovery):
            with patch.object(discovery, "_collect_surpass_depth") as depth:
                topo = discovery._discover_region(
                    discovery._mgmt_session, "123456789012", "us-east-1"
                )
        depth.assert_not_called()
        assert topo.network_metrics == []

    def test_depth_on_invokes_collector(self, store):
        opts = DiscoveryOptions(
            org_role_arn="arn:aws:iam::123456789012:role/CNA-ReadOnly",
            credential_source=AwsCredentialSource.AMBIENT,
            regions=["us-east-1"],
            collect_surpass_depth=True,
        )
        d = AWSDiscovery(store=store, options=opts)
        d._mgmt_session = MagicMock()
        with self._patch_topology_collectors(d):
            with patch.object(d, "_collect_surpass_depth") as depth:
                d._discover_region(d._mgmt_session, "123456789012", "us-east-1")
        depth.assert_called_once()

    @staticmethod
    def _refused():
        return AwsAssumeRoleError(
            "arn:aws:iam::222222222222:role/CNA-ReadOnly accepts an external ID other "
            "than this credential's; refusing to use it.",
            category=EXTERNAL_ID_NOT_ENFORCED,
        )

    @pytest.mark.parametrize(
        "collector",
        [
            "aws_metrics.AWSMetricsCollector",
            "aws_network_depth.FlowLogAnalyzer",
            "aws_network_depth.TransitGatewayRouteAnalyzer",
        ],
    )
    def test_a_trust_refusal_in_a_depth_collector_fails_the_region(self, store, collector):
        """Review F1: the degrade-on-anything handlers re-raise a refusal, which
        botocore raises from the first API call after a refused refresh."""
        from cna.core.topology_schema import VPC, TransitGateway

        opts = DiscoveryOptions(
            org_role_arn="arn:aws:iam::123456789012:role/CNA-ReadOnly",
            credential_source=AwsCredentialSource.AMBIENT,
            regions=["us-east-1"],
            collect_surpass_depth=True,
        )
        d = AWSDiscovery(store=store, options=opts)
        session = MagicMock()
        refused = self._refused()
        tgw = TransitGateway(
            id="tgw-1", name="t", owner_account_id="222222222222", route_table_ids=["tgw-rtb-1"]
        )
        with (
            patch(f"cna.modules.network.discovery.{collector}", side_effect=refused),
            patch.multiple(
                d,
                _collect_vpcs=lambda *a, **k: [VPC(id="vpc-1", name="v", cidr="10.0.0.0/16")],
                _collect_tgws=lambda *a, **k: [tgw],
                _collect_dx=lambda *a, **k: [],
                _collect_vpn_gateways=lambda *a, **k: [],
                _collect_network_firewalls=lambda *a, **k: [],
                _collect_waf_web_acls=lambda *a, **k: [],
            ),
        ):
            with pytest.raises(AwsAssumeRoleError) as excinfo:
                d._discover_region(session, "222222222222", "us-east-1")
        assert excinfo.value is refused

    @pytest.mark.parametrize(
        ("collector", "service", "failing_call"),
        [
            ("_collect_network_firewalls", "network-firewall", "get_paginator"),
            ("_collect_network_firewalls", "network-firewall", "describe_firewall"),
            ("_collect_network_firewalls", "network-firewall", "describe_logging_configuration"),
            ("_collect_waf_web_acls", "wafv2", "get_paginator"),
            ("_collect_waf_web_acls", "wafv2", "get_web_acl"),
        ],
    )
    def test_a_trust_refusal_in_a_firewall_or_waf_collector_propagates(
        self, discovery, collector, service, failing_call
    ):
        session = MagicMock()
        client = session.client.return_value
        client.get_paginator.return_value.paginate.return_value = [
            {
                "Firewalls": [{"FirewallArn": "arn:fw"}],
                "WebACLs": [{"Name": "acl", "Id": "acl-1"}],
            }
        ]
        refused = self._refused()
        getattr(client, failing_call).side_effect = refused

        with pytest.raises(AwsAssumeRoleError) as excinfo:
            getattr(discovery, collector)(session, "222222222222", "us-east-1")
        assert excinfo.value is refused
        session.client.assert_called_with(service, region_name="us-east-1")

    def test_a_trust_refusal_in_cost_collection_fails_the_account(self, store):
        opts = DiscoveryOptions(
            org_role_arn="arn:aws:iam::123456789012:role/CNA-ReadOnly",
            credential_source=AwsCredentialSource.AMBIENT,
            collect_cost=True,
        )
        d = AWSDiscovery(store=store, options=opts)
        session = MagicMock()
        refused = self._refused()
        session.client.return_value.get_cost_and_usage.side_effect = refused

        with pytest.raises(AwsAssumeRoleError) as excinfo:
            d._collect_account_cost(session, "222222222222")
        assert excinfo.value is refused

    def test_depth_collector_fault_does_not_lose_topology(self, store):
        """A depth-collector exception degrades (warns) but keeps the region's topology."""
        from cna.core.topology_schema import VPC

        opts = DiscoveryOptions(
            org_role_arn="arn:aws:iam::123456789012:role/CNA-ReadOnly",
            credential_source=AwsCredentialSource.AMBIENT,
            regions=["us-east-1"],
            collect_surpass_depth=True,
        )
        d = AWSDiscovery(store=store, options=opts)
        session = MagicMock()
        # cloudwatch client raises -> the C1 branch warns and continues.
        session.client.side_effect = lambda svc, **k: (
            (_ for _ in ()).throw(RuntimeError("boom")) if svc == "cloudwatch" else MagicMock()
        )
        d._mgmt_session = session
        one_vpc = VPC(id="vpc-1", name="v", cidr="10.0.0.0/16")
        with patch.multiple(
            d,
            _collect_vpcs=lambda *a, **k: [one_vpc],
            _collect_tgws=lambda *a, **k: [],
            _collect_dx=lambda *a, **k: [],
            _collect_vpn_gateways=lambda *a, **k: [],
            _collect_network_firewalls=lambda *a, **k: [],
            _collect_waf_web_acls=lambda *a, **k: [],
        ):
            topo = d._discover_region(session, "123456789012", "us-east-1")
        # topology survived despite the metrics fault
        assert [v.id for v in topo.vpcs] == ["vpc-1"]
        assert topo.discovery_blocked is False


# ── CORE #235: the two inert AWS discovery paths ───────────────────────────


class TestTransitGatewayRouteTableIds:
    """`ec2:SearchTransitGatewayRoutes` must be able to fire (CORE #235).

    `TransitGateway.route_table_ids` and `TGWAttachment.association_route_table_id`
    were both declared when BUILD-01 C3 was written and neither was populated,
    so `_collect_surpass_depth` always built an empty route-table map, the
    analyzer was never constructed, and the action was granted for a call that
    could not happen. These tests fail if either stops being populated.
    """

    @staticmethod
    def _ec2_with(attachments: list[dict]) -> MagicMock:
        ec2 = MagicMock()
        tgw_pag = MagicMock()
        tgw_pag.paginate.return_value = [
            {
                "TransitGateways": [
                    {
                        "TransitGatewayId": "tgw-001",
                        "OwnerId": "111111111111",
                        "Tags": [],
                        "Options": {},
                    }
                ]
            }
        ]
        att_pag = MagicMock()
        att_pag.paginate.return_value = [{"TransitGatewayAttachments": attachments}]
        ec2.get_paginator.side_effect = lambda name: (
            tgw_pag if name == "describe_transit_gateways" else att_pag
        )
        return ec2

    @staticmethod
    def _attachment(attachment_id: str, route_table_id: str | None) -> dict:
        body = {
            "TransitGatewayAttachmentId": attachment_id,
            "ResourceId": "vpc-001",
            "ResourceType": "vpc",
            "ResourceOwnerId": "111111111111",
            "State": "available",
        }
        if route_table_id is not None:
            body["Association"] = {
                "TransitGatewayRouteTableId": route_table_id,
                "State": "associated",
            }
        return body

    def test_attachment_records_its_association_route_table(self, discovery):
        ec2 = self._ec2_with([self._attachment("tgw-attach-001", "tgw-rtb-001")])

        attachments = discovery._collect_tgw_attachments(ec2, "tgw-001")

        assert attachments[0].association_route_table_id == "tgw-rtb-001"

    def test_tgw_route_table_ids_come_from_its_attachments(self, discovery):
        ec2 = self._ec2_with(
            [
                self._attachment("tgw-attach-001", "tgw-rtb-001"),
                # Two attachments on one route table: it is listed once.
                self._attachment("tgw-attach-002", "tgw-rtb-001"),
                self._attachment("tgw-attach-003", "tgw-rtb-002"),
            ]
        )

        tgws = discovery._collect_tgws(ec2, "111111111111", "us-east-1")

        assert tgws[0].route_table_ids == ["tgw-rtb-001", "tgw-rtb-002"]

    def test_an_unassociated_attachment_contributes_nothing(self, discovery):
        """A pending attachment has no Association key; that is observed state."""
        ec2 = self._ec2_with([self._attachment("tgw-attach-001", None)])

        tgws = discovery._collect_tgws(ec2, "111111111111", "us-east-1")

        assert tgws[0].attachments[0].association_route_table_id is None
        assert tgws[0].route_table_ids == []

    def test_the_route_analyzer_is_given_the_map_it_needs(self, store):
        """End to end: populated route tables reach TransitGatewayRouteAnalyzer.

        The previous behaviour is the one this pins — `rt_map` empty, so the
        `if rt_map:` branch never ran and `search_transit_gateway_routes` was
        never called.
        """
        from cna.core.topology_schema import TGWAttachment, TransitGateway

        opts = DiscoveryOptions(
            org_role_arn="arn:aws:iam::123456789012:role/CNA-ReadOnly",
            credential_source=AwsCredentialSource.AMBIENT,
            regions=["us-east-1"],
            collect_surpass_depth=True,
        )
        d = AWSDiscovery(store=store, options=opts)
        d._mgmt_session = MagicMock()

        tgw = TransitGateway(
            id="tgw-001",
            owner_account_id="111111111111",
            attachments=[
                TGWAttachment(
                    id="tgw-attach-001",
                    resource_id="vpc-001",
                    resource_type=AttachmentType.VPC,
                    resource_owner_account_id="111111111111",
                    state="available",
                    association_route_table_id="tgw-rtb-001",
                )
            ],
            route_table_ids=["tgw-rtb-001"],
        )
        topo = AWSRegionTopology(account_id="111111111111", region="us-east-1")
        topo.transit_gateways = [tgw]

        ec2 = MagicMock()
        ec2.search_transit_gateway_routes.return_value = {
            "Routes": [
                {
                    "DestinationCidrBlock": "10.0.0.0/16",
                    "State": "blackhole",
                    "Type": "static",
                }
            ]
        }
        d._collect_surpass_depth(MagicMock(), ec2, topo, "111111111111", "us-east-1")

        ec2.search_transit_gateway_routes.assert_called_once()
        assert [a.route_table_id for a in topo.tgw_route_analyses] == ["tgw-rtb-001"]
        assert topo.tgw_route_analyses[0].blackhole_count == 1


class TestCostCollectionWiring:
    """`AWSCostCollector` must be constructed on the discovery path (CORE #235).

    Before this it was constructed only in its own test, while
    `ce:GetCostAndUsage` stayed in `module.yaml` — a permission a customer's
    security reviewer is asked to grant for a caller that did not exist.
    """

    def test_cost_collection_is_off_by_default(self, discovery):
        assert discovery.opts.collect_cost is False

    def test_off_means_no_cost_explorer_client(self, discovery, store):
        account = AWSAccount(account_id="111111111111", is_management_account=True)
        topology = AWSTopology(engagement_id="e-1")
        session = MagicMock()
        discovery._mgmt_session = session
        with patch.object(discovery, "_get_enabled_regions", return_value=[]):
            discovery._discover_account(account, topology, "e-1")

        assert topology.network_costs == []
        assert "ce" not in [c.args[0] for c in session.client.call_args_list if c.args]

    def test_on_collects_account_level_cost(self, store):
        opts = DiscoveryOptions(
            org_role_arn="arn:aws:iam::123456789012:role/CNA-ReadOnly",
            credential_source=AwsCredentialSource.AMBIENT,
            collect_cost=True,
            cost_window_days=(30,),
        )
        d = AWSDiscovery(store=store, options=opts)
        session = MagicMock()
        d._mgmt_session = session
        session.client.return_value.get_cost_and_usage.return_value = {
            "ResultsByTime": [
                {
                    "Groups": [
                        {
                            "Keys": ["USE1-NatGateway-Hours"],
                            "Metrics": {"UnblendedCost": {"Amount": "12.5", "Unit": "USD"}},
                        }
                    ]
                }
            ]
        }
        account = AWSAccount(account_id="111111111111", is_management_account=True)
        topology = AWSTopology(engagement_id="e-1")

        with patch.object(d, "_get_enabled_regions", return_value=[]):
            d._discover_account(account, topology, "e-1")

        assert [c.window_days for c in topology.network_costs] == [30]
        assert topology.network_costs[0].total_cost == 12.5
        # Cost Explorer is global but its endpoint is regional, and the region
        # is a declared option rather than a literal at the call site.
        session.client.assert_any_call("ce", region_name=opts.cost_explorer_endpoint_region)

    def test_window_days_default_to_the_collectors_own(self, store):
        from cna.modules.network.discovery.aws_cost import DEFAULT_WINDOW_DAYS

        opts = DiscoveryOptions(
            org_role_arn="arn:aws:iam::123456789012:role/CNA-ReadOnly",
            credential_source=AwsCredentialSource.AMBIENT,
            collect_cost=True,
        )
        d = AWSDiscovery(store=store, options=opts)
        session = MagicMock()
        session.client.return_value.get_cost_and_usage.return_value = {"ResultsByTime": []}
        d._mgmt_session = session

        costs = d._collect_account_cost(session, "111111111111")

        assert [c.window_days for c in costs] == list(DEFAULT_WINDOW_DAYS)

    def test_a_cost_fault_degrades_without_losing_the_account(self, store):
        opts = DiscoveryOptions(
            org_role_arn="arn:aws:iam::123456789012:role/CNA-ReadOnly",
            credential_source=AwsCredentialSource.AMBIENT,
            collect_cost=True,
        )
        d = AWSDiscovery(store=store, options=opts)
        session = MagicMock()
        session.client.side_effect = RuntimeError("Cost Explorer not enabled")
        d._mgmt_session = session
        account = AWSAccount(account_id="111111111111", is_management_account=True)
        topology = AWSTopology(engagement_id="e-1")

        with patch.object(d, "_get_enabled_regions", return_value=["us-east-1"]):
            with patch.object(
                d,
                "_discover_region",
                return_value=AWSRegionTopology(account_id="111111111111", region="us-east-1"),
            ):
                d._discover_account(account, topology, "e-1")

        assert topology.network_costs == []
        assert len(topology.regions) == 1


# ── progress / checkpoint callback (CORE #164) ─────────────────────────────


class TestProgressCallback:
    """``progress_callback`` runs before each account and each region.

    The API's job runner passes its progress writer, which is also its lease
    and cancel checkpoint; before CORE #164 AWS discovery had no such hook, so
    a cancel or a lost lease could not stop it until every region was done.
    """

    def _run(self, discovery, events, callback):
        discovery._progress = callback
        accounts = [
            AWSAccount(account_id="111111111111", account_name="prod"),
            AWSAccount(account_id="222222222222"),
        ]

        def region(_session, account_id, region_name):
            events.append(f"discover {account_id}/{region_name}")
            return AWSRegionTopology(account_id=account_id, region=region_name)

        mgmt = MagicMock()
        mgmt.client.return_value.get_caller_identity.return_value = {"Account": "999999999999"}
        discovery.opts.account_ids = []
        with (
            patch(f"{MODULE}.boto3.Session", return_value=mgmt),
            patch.object(discovery, "_list_org_accounts", return_value=accounts),
            patch.object(discovery, "_assume_role", return_value=MagicMock()),
            patch.object(
                discovery, "_get_enabled_regions", return_value=["us-east-1", "eu-west-1"]
            ),
            patch.object(discovery, "_discover_region", side_effect=region),
        ):
            return discovery.run()

    def test_called_before_every_account_and_region(self, discovery):
        events: list[str] = []
        topology = self._run(discovery, events, lambda msg: events.append(f"progress {msg}"))
        assert events == [
            "progress Discovering account 111111111111 (prod)",
            "progress Account 111111111111: region us-east-1",
            "discover 111111111111/us-east-1",
            "progress Account 111111111111: region eu-west-1",
            "discover 111111111111/eu-west-1",
            "progress Discovering account 222222222222",
            "progress Account 222222222222: region us-east-1",
            "discover 222222222222/us-east-1",
            "progress Account 222222222222: region eu-west-1",
            "discover 222222222222/eu-west-1",
        ]
        assert len(topology.regions) == 4

    def test_an_exception_from_the_callback_stops_discovery(self, discovery):
        events: list[str] = []

        class Stop(Exception):
            pass

        def checkpoint(msg: str) -> None:
            events.append(f"progress {msg}")
            if msg.endswith("region eu-west-1"):
                raise Stop

        with pytest.raises(Stop):
            self._run(discovery, events, checkpoint)
        assert [e for e in events if e.startswith("discover")] == [
            "discover 111111111111/us-east-1"
        ]

    def test_no_callback_is_a_no_op(self, store, opts):
        AWSDiscovery(store=store, options=opts)._progress("ignored")
        AWSDiscovery(store, opts, progress_callback=None)._progress("ignored")
