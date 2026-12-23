"""End-to-end CLI pipeline tests (TODO.md T-412).

The registered `cna` commands were stubs that printed "Phase X: TODO" while
the real implementations sat unwired in `cna/cli/*.py` behind
NotImplementedError guards. These tests drive the now-wired registry with
`click.testing.CliRunner` against a real `EngagementStore` on `tmp_path` —
no network: init → mocked AWS discovery or seeded checkpoints → analyze →
review complete → report generate → publish status, plus friendly gates
in between.
"""

from __future__ import annotations

import json
from unittest.mock import Mock, patch

import pytest
from botocore.exceptions import ClientError
from click.testing import CliRunner

from cna.cli.main import cli
from cna.core.persistence import EngagementStore
from cna.core.topology_schema import (
    AWSRegionTopology,
    AWSSkippedAccount,
    AzureNSG,
    AzureSubnet,
    AzureSubscriptionTopology,
    NSGSecurityRule,
    VNet,
)

ENGAGEMENT_ID = "acme-20260828-0001"
TENANT_ID = "11111111-1111-1111-1111-111111111111"
SUB_ID = "00000000-0000-0000-0000-000000000001"
AWS_MANAGEMENT_ID = "111111111111"
AWS_MEMBER_ID = "222222222222"
AWS_PROVIDER_MESSAGE = "provider detail not for the CLI or sidecar"
AWS_DISCOVERY_MODULE = "cna.modules.network.discovery.aws_discovery"


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def data_dir(tmp_path):
    return tmp_path


@pytest.fixture
def store(data_dir):
    return EngagementStore(data_dir=data_dir)


def invoke(runner, data_dir, *args):
    return runner.invoke(cli, [*args, "--data-dir", str(data_dir)], catch_exceptions=False)


def seed_azure_checkpoint(store):
    """One subscription with an any-source SSH allow — enough to yield findings."""
    sub = AzureSubscriptionTopology(
        subscription_id=SUB_ID,
        subscription_name="acme-prod",
        tenant_id=TENANT_ID,
        vnets=[
            VNet(
                id="/subscriptions/sub1/vnets/vnet1",
                name="vnet1",
                location="eastus",
                resource_group="rg1",
                subscription_id=SUB_ID,
                address_space=["10.0.0.0/16"],
                subnets=[
                    AzureSubnet(id="/sub1/vnet1/s1", name="default", address_prefix="10.0.1.0/24")
                ],
            )
        ],
        nsgs=[
            AzureNSG(
                id="/subscriptions/sub1/nsgs/nsg1",
                name="nsg1",
                location="eastus",
                resource_group="rg1",
                security_rules=[
                    NSGSecurityRule(
                        name="allow-ssh-any",
                        priority=100,
                        direction="Inbound",
                        access="Allow",
                        protocol="*",
                        source_address_prefix="*",
                        destination_port_range="22",
                    )
                ],
            )
        ],
    )
    store.write_discovery_checkpoint(
        ENGAGEMENT_ID, "azure", SUB_ID, json.loads(sub.model_dump_json())
    )


def init_engagement(runner, data_dir):
    return invoke(
        runner,
        data_dir,
        "init",
        "--client",
        "Acme Corp",
        "--engagement-id",
        ENGAGEMENT_ID,
    )


def run_analyze(runner, data_dir):
    return invoke(
        runner,
        data_dir,
        "analyze",
        "--engagement-id",
        ENGAGEMENT_ID,
        "--azure",
        "--no-recommendations",
    )


def run_discover_aws(runner, data_dir, *args):
    return invoke(
        runner,
        data_dir,
        "discover",
        "aws",
        "--engagement-id",
        ENGAGEMENT_ID,
        "--org-role",
        f"arn:aws:iam::{AWS_MANAGEMENT_ID}:role/CNA-ReadOnly",
        "--regions",
        "us-east-1",
        *args,
    )


@pytest.fixture
def aws_provider():
    """Fake SDK clients; discovery's orchestration and denial mapping remain real."""
    sts = Mock(spec_set=["get_caller_identity", "assume_role"])
    sts.get_caller_identity.return_value = {"Account": AWS_MANAGEMENT_ID}
    sts.assume_role.side_effect = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": AWS_PROVIDER_MESSAGE}}, "AssumeRole"
    )
    orgs = Mock(spec_set=["list_accounts"])
    orgs.list_accounts.return_value = {
        "Accounts": [
            {"Id": AWS_MEMBER_ID, "Name": "member", "Status": "ACTIVE"},
            {"Id": AWS_MANAGEMENT_ID, "Name": "management", "Status": "ACTIVE"},
        ]
    }
    ec2 = Mock(spec_set=["describe_regions"])
    ec2.describe_regions.return_value = {"Regions": [{"RegionName": "us-east-1"}]}
    clients = {"sts": sts, "organizations": orgs, "ec2": ec2}
    with patch(f"{AWS_DISCOVERY_MODULE}.boto3.Session", autospec=True) as session:
        session.return_value.region_name = "us-east-1"
        session.return_value.client.side_effect = lambda service_name, **kwargs: clients[
            service_name
        ]
        yield clients


def complete_review(runner, data_dir):
    return invoke(
        runner,
        data_dir,
        "review",
        "complete",
        "--engagement-id",
        ENGAGEMENT_ID,
        "--operator",
        "test-op",
    )


class TestInit:
    def test_creates_engagement_state_on_disk(self, runner, data_dir, store):
        result = init_engagement(runner, data_dir)

        assert result.exit_code == 0
        assert ENGAGEMENT_ID in result.output
        config = store.load(ENGAGEMENT_ID)
        assert config.client_name == "Acme Corp"
        assert config.client_slug == "acme-corp"

    def test_is_idempotent(self, runner, data_dir):
        assert init_engagement(runner, data_dir).exit_code == 0
        assert init_engagement(runner, data_dir).exit_code == 0


class TestDiscoverAWS:
    @staticmethod
    def _seed_previous_skip(store):
        return store.write_aws_skipped_accounts(
            ENGAGEMENT_ID, [AWSSkippedAccount(account_id="333333333333", reason="auth_error")]
        )

    def test_reports_and_reloads_all_skipped_then_clears_on_repeat(
        self, runner, data_dir, store, aws_provider
    ):
        init_engagement(runner, data_dir)

        result = run_discover_aws(runner, data_dir, "--accounts", AWS_MEMBER_ID)

        assert result.exit_code == 0
        assert "Skipped  : 1" in result.output
        assert f"{AWS_MEMBER_ID}: assume_role_denied" in result.output
        assert AWS_PROVIDER_MESSAGE not in result.output
        path = data_dir / ENGAGEMENT_ID / "discovery" / "aws-skipped-accounts.json"
        skipped = [{"account_id": AWS_MEMBER_ID, "reason": "assume_role_denied"}]
        assert json.loads(path.read_text(encoding="utf-8"))["skipped_accounts"] == skipped
        topology = store.load_aws_topology(ENGAGEMENT_ID)
        assert topology.regions == []
        assert [s.model_dump() for s in topology.skipped_accounts] == skipped
        assert store.list_completed_checkpoints(ENGAGEMENT_ID, "aws") == []

        with patch(
            f"{AWS_DISCOVERY_MODULE}.AWSDiscovery._discover_region",
            autospec=True,
            return_value=AWSRegionTopology(account_id=AWS_MANAGEMENT_ID, region="us-east-1"),
        ):
            result = run_discover_aws(runner, data_dir, "--accounts", AWS_MANAGEMENT_ID)

        assert result.exit_code == 0
        assert "Skipped  : 0" in result.output
        assert AWS_MEMBER_ID not in result.output
        assert json.loads(path.read_text(encoding="utf-8"))["skipped_accounts"] == []
        topology = store.load_aws_topology(ENGAGEMENT_ID)
        assert len(topology.regions) == 1
        assert topology.skipped_accounts == []

    def test_does_not_rewrite_unchanged_skips_after_success(self, runner, data_dir, aws_provider):
        with (
            patch(
                f"{AWS_DISCOVERY_MODULE}.AWSDiscovery._discover_region",
                autospec=True,
                return_value=AWSRegionTopology(account_id=AWS_MANAGEMENT_ID, region="us-east-1"),
            ),
            patch.object(
                EngagementStore,
                "write_aws_skipped_accounts",
                autospec=True,
                side_effect=EngagementStore.write_aws_skipped_accounts,
            ) as write,
        ):
            result = run_discover_aws(runner, data_dir)

        assert result.exit_code == 0
        assert "Skipped  : 1" in result.output
        assert "Regions  : 1" in result.output
        assert write.call_count == 2  # Initial reset, then one denial before a successful scan.

    def test_interrupt_after_denial_keeps_current_run_skips(
        self, runner, data_dir, store, aws_provider
    ):
        self._seed_previous_skip(store)
        with patch.object(
            EngagementStore, "write_audit_event", autospec=True, side_effect=KeyboardInterrupt
        ):
            result = run_discover_aws(runner, data_dir, "--accounts", AWS_MEMBER_ID)

        assert result.exit_code == 130
        assert store.load_aws_skipped_accounts(ENGAGEMENT_ID) == [
            AWSSkippedAccount(account_id=AWS_MEMBER_ID, reason="assume_role_denied")
        ]

    def test_startup_auth_failure_does_not_clear_previous_run(
        self, runner, data_dir, store, aws_provider
    ):
        path = self._seed_previous_skip(store)
        previous = path.read_bytes()
        aws_provider["organizations"].list_accounts.side_effect = ClientError(
            {"Error": {"Code": "AccessDenied", "Message": AWS_PROVIDER_MESSAGE}}, "ListAccounts"
        )

        with pytest.raises(ClientError, match="ListAccounts"):
            run_discover_aws(runner, data_dir)

        assert path.read_bytes() == previous


class TestAnalyze:
    def test_fails_friendly_without_checkpoints(self, runner, data_dir):
        init_engagement(runner, data_dir)

        result = run_analyze(runner, data_dir)

        assert result.exit_code == 1
        assert "Run `cna discover azure` first" in result.output

    def test_requires_a_platform_flag(self, runner, data_dir):
        result = invoke(runner, data_dir, "analyze", "--engagement-id", ENGAGEMENT_ID)

        assert result.exit_code == 1
        assert "--aws or --azure" in result.output

    @pytest.mark.parametrize("malformed_sidecar", [False, True])
    @pytest.mark.parametrize(
        ("also_azure", "has_azure_checkpoint", "exit_code"),
        [(False, False, 1), (True, False, 1), (True, True, 0)],
    )
    def test_all_skipped_aws_is_not_analyzable_without_azure(
        self,
        runner,
        data_dir,
        store,
        also_azure,
        has_azure_checkpoint,
        exit_code,
        malformed_sidecar,
    ):
        init_engagement(runner, data_dir)
        path = store.write_aws_skipped_accounts(
            ENGAGEMENT_ID,
            [AWSSkippedAccount(account_id=AWS_MEMBER_ID, reason="assume_role_denied")],
        )
        if malformed_sidecar:
            path.write_text("{", encoding="utf-8")
        if has_azure_checkpoint:
            seed_azure_checkpoint(store)

        result = invoke(
            runner,
            data_dir,
            "analyze",
            "--engagement-id",
            ENGAGEMENT_ID,
            "--aws",
            "--no-recommendations",
            *(["--azure"] if also_azure else []),
        )

        assert result.exit_code == exit_code
        assert "No AWS checkpoints found" in result.output
        if has_azure_checkpoint:
            assert "Analysis complete" in result.output
            assert store.load_findings_report(ENGAGEMENT_ID).total_count > 0
        else:
            assert "Analysis complete" not in result.output
            with pytest.raises(FileNotFoundError):
                store.load_findings_report(ENGAGEMENT_ID)

    def test_writes_findings_report_from_checkpoints(self, runner, data_dir, store):
        init_engagement(runner, data_dir)
        seed_azure_checkpoint(store)

        result = run_analyze(runner, data_dir)

        assert result.exit_code == 0
        report = store.load_findings_report(ENGAGEMENT_ID)
        assert report.total_count > 0
        assert report.review_complete is False


class TestReviewComplete:
    def test_fails_friendly_without_findings_report(self, runner, data_dir):
        init_engagement(runner, data_dir)

        result = complete_review(runner, data_dir)

        assert result.exit_code == 1
        assert "Run `cna analyze` first" in result.output

    def test_signs_off_report_and_audits(self, runner, data_dir, store):
        init_engagement(runner, data_dir)
        seed_azure_checkpoint(store)
        run_analyze(runner, data_dir)

        result = complete_review(runner, data_dir)

        assert result.exit_code == 0
        report = store.load_findings_report(ENGAGEMENT_ID)
        assert report.review_complete is True
        assert all(f.human_reviewed for f in report.findings)
        assert store.load(ENGAGEMENT_ID).review_complete is True
        audit_lines = [
            json.loads(line)
            for line in (store.engagement_dir(ENGAGEMENT_ID) / store.AUDIT_LOG_FILE)
            .read_text()
            .splitlines()
        ]
        assert any(
            e["type"] == "review_complete" and e["operator"] == "test-op" for e in audit_lines
        )

    def test_second_run_is_a_noop(self, runner, data_dir, store):
        init_engagement(runner, data_dir)
        seed_azure_checkpoint(store)
        run_analyze(runner, data_dir)
        complete_review(runner, data_dir)

        result = complete_review(runner, data_dir)

        assert result.exit_code == 0
        assert "already complete" in result.output


class TestReport:
    def test_generate_fails_friendly_without_findings(self, runner, data_dir):
        init_engagement(runner, data_dir)

        result = invoke(runner, data_dir, "report", "generate", "--engagement-id", ENGAGEMENT_ID)

        assert result.exit_code == 1
        assert "Run `cna analyze` first" in result.output

    def test_generate_is_blocked_before_review(self, runner, data_dir, store):
        """DD-009: the render pipeline refuses an unreviewed report."""
        init_engagement(runner, data_dir)
        seed_azure_checkpoint(store)
        run_analyze(runner, data_dir)

        result = invoke(
            runner,
            data_dir,
            "report",
            "generate",
            "--engagement-id",
            ENGAGEMENT_ID,
            "--skip-pdf",
            "--no-pptx",
        )

        assert result.exit_code == 1
        assert "Review gate blocked render" in result.output

    def test_preview_works_before_review(self, runner, data_dir, store):
        init_engagement(runner, data_dir)
        seed_azure_checkpoint(store)
        run_analyze(runner, data_dir)

        result = invoke(runner, data_dir, "report", "preview", "--engagement-id", ENGAGEMENT_ID)

        assert result.exit_code == 0
        assert "(pre-review)" in result.output
        preview = data_dir / ENGAGEMENT_ID / "deliverables" / f"{ENGAGEMENT_ID}_preview.html"
        assert preview.is_file()

    def test_generate_after_review_writes_manifest_under_data_dir(self, runner, data_dir, store):
        init_engagement(runner, data_dir)
        seed_azure_checkpoint(store)
        run_analyze(runner, data_dir)
        complete_review(runner, data_dir)

        result = invoke(
            runner,
            data_dir,
            "report",
            "generate",
            "--engagement-id",
            ENGAGEMENT_ID,
            "--skip-pdf",
            "--no-pptx",
        )

        assert result.exit_code == 0
        manifest = store.load_deliverable_manifest(ENGAGEMENT_ID)
        assert manifest["records"], "render produced no deliverables"
        for record in manifest["records"]:
            # Regression: the pipeline used to hardcode ./engagements and
            # ignore --data-dir.
            assert str(data_dir) in record["path"]


class TestPublishStatus:
    def test_fails_friendly_before_any_publish(self, runner, data_dir):
        init_engagement(runner, data_dir)

        result = invoke(runner, data_dir, "publish", "status", "--engagement-id", ENGAGEMENT_ID)

        assert result.exit_code == 1
        assert "Run `cna publish run` first" in result.output

    def test_reads_back_a_written_access_record(self, runner, data_dir, store):
        from cna.delivery_portal.access_manager import AccessManager

        init_engagement(runner, data_dir)
        record = AccessManager.build_record(
            engagement_id=ENGAGEMENT_ID,
            cloud="azure",
            storage_location="https://acct.blob.core.windows.net/cont",
            deliverable_count=2,
            ttl_hours=24,
        )
        store.write_access_record(engagement_id=ENGAGEMENT_ID, record=record.to_dict())

        result = invoke(runner, data_dir, "publish", "status", "--engagement-id", ENGAGEMENT_ID)

        assert result.exit_code == 0
        assert "Portal active" in result.output
        assert store.get_delivery_date(ENGAGEMENT_ID) == record.issued_at
