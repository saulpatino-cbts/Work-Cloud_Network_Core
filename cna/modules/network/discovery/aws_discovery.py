"""AWS Network Discovery — Phase C core.

Discovers all network topology resources across every account in an AWS
Organization using STS AssumeRole cross-account access.

Design principles:
  - Every API call is paginated via paginator or manual NextToken loop.
  - Every blocked account/region is logged with reason — never silently skipped.
  - Rate limiting uses exponential backoff with full jitter (cna.core.throttle).
  - Output is written to EngagementStore as a versioned AWSTopology checkpoint.
  - --resume flag skips accounts with an existing checkpoint.

API coverage per region per account:
  ec2: VPCs, Subnets, RouteTables, IGWs, NAT GWs, SGs, NACLs, VPC Peering,
       VPN Gateways, TGWs, TGW Attachments, TGW Route Tables
  directconnect: Connections, Virtual Interfaces
  organizations: account list (management account only, via DescribeAccounts)
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import cached_property
from http import HTTPStatus

import boto3
import botocore.exceptions
import botocore.session
from botocore.credentials import CredentialProvider, CredentialResolver, RefreshableCredentials

from cna.core.auth import (
    AWS_DISCOVERY_SESSION_NAME,
    AWS_DISCOVERY_SESSION_SECONDS,
    AwsCredentialSource,
    AwsRoleArn,
    parse_aws_role_arn,
    trust_probe_external_id,
    validate_aws_credential_source,
)
from cna.core.exceptions import CNAAuthError
from cna.core.persistence import EngagementStore
from cna.core.throttle import BOTO_THROTTLE_CODES, PaginationCursor, with_retry
from cna.core.topology_schema import (
    NACL,
    VPC,
    AttachmentType,
    AWSAccount,
    AWSNetworkCost,
    AWSNetworkFirewall,
    AWSRegionTopology,
    AWSSkippedAccount,
    AWSTopology,
    AWSWAFWebACL,
    DirectConnectConnection,
    InternetGateway,
    NACLEntry,
    NatGateway,
    PeeringState,
    RouteEntry,
    RouteTable,
    SecurityGroup,
    SecurityGroupRule,
    Subnet,
    SubnetType,
    TGWAttachment,
    TransitGateway,
    VpcPeeringConnection,
    VpnGateway,
)
from cna.modules.network.discovery.provider_errors import (
    ACCESS_DENIED,
    OPT_IN_REQUIRED,
    OTHER,
    THROTTLED,
    format_block_reason,
    log_safe,
)

logger = logging.getLogger("cna.discovery.aws")

# The error codes STS and Organizations return when a policy refuses the call.
_ACCESS_DENIED_CODES = frozenset({"AccessDenied", "AccessDeniedException"})

# Categories an assume-role failure is recorded under (audit events, API
# responses). Fixed strings, never AWS's own error text, which can carry
# account IDs, ARNs and policy fragments from the client's account.
ASSUME_ROLE_DENIED = "assume_role_denied"
OWN_ACCOUNT_REFUSED = "own_account_refused"
EXTERNAL_ID_NOT_ENFORCED = "external_id_not_enforced"
TRUST_PROBE_FAILED = "trust_probe_failed"
#: The assumed management-account role may not list the organization's accounts.
LIST_ACCOUNTS_DENIED = "list_accounts_denied"
#: The categories that mean "this role is unsafe to use", not "AWS said no".
TRUST_REFUSAL_CATEGORIES = frozenset({OWN_ACCOUNT_REFUSED, EXTERNAL_ID_NOT_ENFORCED})
#: Category for an auth failure that carries none of the above.
AUTH_ERROR_CATEGORY = "auth_error"

# `method` label botocore records on the refreshable assumed-role credentials.
_ASSUMED_ROLE_CREDENTIAL_METHOD = "cna-assume-role"


#: What the client's trust condition must be (CORE #193 review F2). The
#: probes are a heuristic: they catch a missing condition and a pattern
#: that accepts another ID shaped like this one, not every loose condition.
EXTERNAL_ID_TRUST_REMEDIATION = (
    "Use StringEquals on sts:ExternalId with exactly the one external ID shown on "
    "the credential form: no StringLike, no wildcard, no list of values. The "
    "appliance's check is a heuristic; it cannot detect every partial wildcard "
    "(such as cna-*-0*) or a multi-value list, so set the condition exactly."
)

#: Error codes that classify a failed region (CORE #312). The region's
#: ``block_reason`` records only the category and its remediation below;
#: AWS's ``Error.Message`` goes to the server-side logger alone.
_REGION_ACCESS_DENIED_CODES = frozenset(
    {"UnauthorizedOperation", "AccessDenied", "AccessDeniedException"}
)
_REGION_OPT_IN_CODES = frozenset({"OptInRequired"})
#: Same list the retry wrapper treats as throttling (``cna.core.throttle``).
_REGION_THROTTLE_CODES = BOTO_THROTTLE_CODES
#: A 429 is throttling whatever the code says, including a code not listed above.
_REGION_THROTTLE_STATUSES = frozenset({HTTPStatus.TOO_MANY_REQUESTS})
#: The code AWS returns for an invalid or expired credential: fatal, not per region.
_AUTH_FAILURE_CODE = "AuthFailure"

#: Static remediation per category, stored in ``AWSRegionTopology.block_reason``.
AWS_REGION_BLOCK_REMEDIATION: dict[str, str] = {
    ACCESS_DENIED: (
        "The discovery role may not read this region's network resources. Grant it "
        "read access to EC2, Direct Connect, Network Firewall and WAF, then re-run "
        "discovery. Otherwise an SCP or region restriction denies it; remove the region "
        "from the discovery regions if so."
    ),
    OPT_IN_REQUIRED: (
        "The region is not enabled for this account. Enable it, or remove it from the "
        "discovery regions, then re-run discovery."
    ),
    THROTTLED: "AWS throttled discovery in this region. Re-run discovery later.",
    OTHER: (
        "An unexpected AWS API error blocked this region. See the API logs for details, "
        "then re-run discovery."
    ),
}


def aws_region_error_category(code: str, status: int | None = None) -> str:
    """The fixed category for an AWS error ``code`` / HTTP ``status`` that blocked a region."""
    if code in _REGION_ACCESS_DENIED_CODES:
        return ACCESS_DENIED
    if code in _REGION_OPT_IN_CODES:
        return OPT_IN_REQUIRED
    if code in _REGION_THROTTLE_CODES or status in _REGION_THROTTLE_STATUSES:
        return THROTTLED
    return OTHER


#: Trust-checked sessions refresh only inside botocore's mandatory window
#: (see :func:`assume_role_session`); 10 minutes is botocore's own default.
_TRUST_CHECKED_REFRESH_SECONDS = 10 * 60


class AwsAssumeRoleError(CNAAuthError):
    """``sts:AssumeRole`` failed or was refused; ``category`` says which way.

    Also raised, as :data:`LIST_ACCOUNTS_DENIED`, when the assumed management
    role may not list the organization. The message names the role ARN (the
    operator's own input) and a fixed reason, never AWS's error text, so the
    API may show it and its remediation to the operator as they are.
    """

    def __init__(self, message: str, *, category: str, remediation: str = ""):
        super().__init__(message, remediation=remediation)
        self.category = category


def auth_error_category(exc: CNAAuthError) -> str:
    """The audit-safe category of ``exc``."""
    return exc.category if isinstance(exc, AwsAssumeRoleError) else AUTH_ERROR_CATEGORY


class _FixedCredentialProvider(CredentialProvider):
    """Hands botocore one pre-built (refreshable) credentials object."""

    METHOD = _ASSUMED_ROLE_CREDENTIAL_METHOD

    def __init__(self, credentials: RefreshableCredentials):
        super().__init__()
        self._credentials = credentials

    def load(self) -> RefreshableCredentials:
        return self._credentials


def caller_account_id(session: boto3.Session) -> str:
    """The account ``session``'s identity belongs to (``sts:GetCallerIdentity``)."""
    return with_retry()(session.client("sts").get_caller_identity)()["Account"]


def refuse_unsafe_appliance_trust(  # noqa: PLR0913 - each argument is one STS parameter
    assumer: boto3.Session,
    role: AwsRoleArn,
    *,
    own_account_id: str,
    external_id: str,
    session_name: str,
    duration_seconds: int,
) -> None:
    """Refuse a role the appliance identity must never assume (CORE #193 review F2, R2).

    1. A role in the appliance's own account: the task role's own account is
       not a client, and its roles may trust the task role for other reasons.
    2. A role the appliance can assume WITHOUT the ExternalId: its trust policy
       lacks the ``sts:ExternalId`` condition, so any engagement on this
       appliance — not just this one — could have it assumed (confused deputy).
    3. A role the appliance can assume with a WRONG ExternalId shaped exactly
       like ``external_id`` (same ``cna-<engagement>-`` prefix, fresh random
       suffix; :func:`~cna.core.auth.trust_probe_external_id`): the condition
       matches a pattern (``StringLike`` ``"*"``, ``"cna-c*"``, ...), not this
       credential's value, which is the same confused deputy.

    Probes 2 and 3 call ``sts:AssumeRole`` with the ``session_name`` and
    ``duration_seconds`` of the assumption they guard, varying only the
    ExternalId: a trust policy that restricts ``sts:RoleSessionName`` (and
    not the ExternalId) would otherwise deny a probe under a different name
    and pass for one that enforces the ExternalId. ``AccessDenied`` is the
    healthy answer; success refuses; any other error fails closed.

    Raises:
        AwsAssumeRoleError: category :data:`OWN_ACCOUNT_REFUSED`,
            :data:`EXTERNAL_ID_NOT_ENFORCED` or :data:`TRUST_PROBE_FAILED`.
    """
    if role.account_id == own_account_id:
        raise AwsAssumeRoleError(
            f"{role} is in this appliance's own AWS account; refusing to assume it.",
            category=OWN_ACCOUNT_REFUSED,
            remediation="Use the scanner role in the client's account. The appliance's "
            "hosting account is not assessed in appliance-identity mode; use an "
            "access-key credential for it.",
        )
    sts = assumer.client("sts")
    probes: tuple[tuple[str | None, str], ...] = (
        (None, f"{role} trusts this appliance without an sts:ExternalId condition"),
        (
            trust_probe_external_id(external_id),
            f"{role} accepts an external ID other than this credential's "
            "(a wildcard sts:ExternalId condition)",
        ),
    )
    for probe_external_id, accepted in probes:
        params: dict[str, str | int] = {
            "RoleArn": str(role),
            "RoleSessionName": session_name,
            "DurationSeconds": duration_seconds,
        }
        if probe_external_id is not None:
            params["ExternalId"] = probe_external_id
        try:
            sts.assume_role(**params)
        except botocore.exceptions.ClientError as e:
            if e.response["Error"]["Code"] in _ACCESS_DENIED_CODES:
                continue
            logger.warning("ExternalId probe for %s failed: %s", role, e.response["Error"]["Code"])
            raise AwsAssumeRoleError(
                f"Could not verify that {role} requires the external ID; refusing to use it.",
                category=TRUST_PROBE_FAILED,
                remediation="Retry; if it persists, check STS availability from the appliance.",
            ) from e
        raise AwsAssumeRoleError(
            f"{accepted}; refusing to use it.",
            category=EXTERNAL_ID_NOT_ENFORCED,
            remediation=EXTERNAL_ID_TRUST_REMEDIATION,
        )


def _expiry_text(expiration: datetime | str) -> str:
    return expiration.isoformat() if isinstance(expiration, datetime) else expiration


def assume_role_session(
    base: boto3.Session,
    role_arn: str,
    *,
    external_id: str | None,
    session_name: str = AWS_DISCOVERY_SESSION_NAME,
    duration_seconds: int = AWS_DISCOVERY_SESSION_SECONDS,
    before_assume: Callable[[], None] | None = None,
) -> boto3.Session:
    """A session for ``role_arn`` that re-assumes the role before it expires.

    STS caps a role session at an hour when chained, and discovery of a large
    organization runs longer. botocore's ``RefreshableCredentials`` calls
    ``refresh`` (here: ``sts:AssumeRole`` again from ``base``, with the same
    ExternalId) inside its refresh window, so long discovery keeps working.
    ``base`` is kept live — not frozen — so a refreshing ``base`` (the ECS task
    role) keeps refreshing too.

    ``before_assume`` (when given) runs before EVERY assumption — the first
    and each refresh — and refuses by raising. APPLIANCE_IDENTITY passes its
    trust checks here, so a trust policy loosened during a long discovery
    stops the next refresh instead of being trusted until the job ends.
    With ``before_assume`` (CORE #193 review F1):

    * a refusal is sticky: it is kept and raised again on every later
      refresh without probing again, so a loosened policy is probed once,
      not on every SDK call;
    * the session refreshes only in botocore's mandatory window. In the
      advisory window (before it) botocore logs and swallows a refresh
      error and retries on the next credential use; here a refusal must
      reach the caller and fail the job.

    Raises:
        AwsAssumeRoleError: category :data:`ASSUME_ROLE_DENIED` when STS
            refuses, or whatever ``before_assume`` raises; other client
            errors propagate unchanged.
    """
    sts = base.client("sts")
    params: dict[str, str | int] = {
        "RoleArn": role_arn,
        "RoleSessionName": session_name,
        "DurationSeconds": duration_seconds,
    }
    if external_id:
        params["ExternalId"] = external_id

    refusal: list[AwsAssumeRoleError] = []

    def fetch() -> dict[str, str]:
        if refusal:
            raise refusal[0]
        if before_assume is not None:
            try:
                before_assume()
            except AwsAssumeRoleError as e:
                refusal.append(e)
                raise
        try:
            creds = sts.assume_role(**params)["Credentials"]
        except botocore.exceptions.ClientError as e:
            code = e.response["Error"]["Code"]
            if code in _ACCESS_DENIED_CODES:
                logger.warning("AssumeRole denied for %s (%s)", role_arn, code)
                raise AwsAssumeRoleError(
                    f"AssumeRole failed for {role_arn}: access denied.",
                    category=ASSUME_ROLE_DENIED,
                    remediation="Check the role's trust policy names this identity and, "
                    "when set, the external ID.",
                ) from e
            raise
        return {
            "access_key": creds["AccessKeyId"],
            "secret_key": creds["SecretAccessKey"],
            "token": creds["SessionToken"],
            "expiry_time": _expiry_text(creds["Expiration"]),
        }

    windows: dict[str, int] = {}
    if before_assume is not None:
        windows = {
            "advisory_timeout": _TRUST_CHECKED_REFRESH_SECONDS,
            "mandatory_timeout": _TRUST_CHECKED_REFRESH_SECONDS,
        }
    credentials = RefreshableCredentials.create_from_metadata(
        metadata=fetch(),
        refresh_using=fetch,
        method=_ASSUMED_ROLE_CREDENTIAL_METHOD,
        **windows,
    )
    core = botocore.session.get_session()
    core.register_component(
        "credential_provider", CredentialResolver(providers=[_FixedCredentialProvider(credentials)])
    )
    return boto3.Session(botocore_session=core)


# Regions to skip by default (opt-in regions that require explicit enablement)
_OPT_IN_REGIONS = {
    "ap-east-1",
    "ap-southeast-3",
    "ap-southeast-4",
    "eu-south-1",
    "eu-south-2",
    "eu-central-2",
    "me-south-1",
    "me-central-1",
    "af-south-1",
    "il-central-1",
}


# AWS's wire values for TransitGatewayAttachment.ResourceType, mapped to the
# schema enum. Declared rather than derived: the previous code did
# `AttachmentType(raw.replace("-", "_"))`, which silently mislabelled two of the
# six values AWS actually returns — "direct-connect-gateway" became
# "direct_connect_gateway" and "tgw-peering" became "tgw_peering", neither of
# which is an enum member, so both fell through to VPC. A Direct Connect gateway
# attachment being recorded as a VPC attachment is wrong in the topology, in the
# diagrams, and in any rule that counts VPC attachments (TODO.md T-408).
_TGW_ATTACHMENT_TYPES: dict[str, AttachmentType] = {
    "vpc": AttachmentType.VPC,
    "vpn": AttachmentType.VPN,
    "direct-connect-gateway": AttachmentType.DIRECT_CONNECT,
    "connect": AttachmentType.CONNECT,
    "peering": AttachmentType.PEERING,
    "tgw-peering": AttachmentType.PEERING,
}


def _associated_route_table_ids(attachments: list[TGWAttachment]) -> list[str]:
    """The distinct TGW route tables the attachments are associated with.

    `TransitGateway.route_table_ids` and `TGWAttachment.association_route_table_id`
    were both declared when BUILD-01 C3 was written and neither was ever
    populated, so `_collect_surpass_depth` built an empty route-table map and
    the TGW route analysis could never run — `ec2:SearchTransitGatewayRoutes`
    was granted for a call that could not fire (CORE #235).

    Order is first-seen rather than sorted, so the list reads in attachment
    order and two runs over the same account produce the same topology.
    """
    seen: list[str] = []
    for attachment in attachments:
        rt_id = attachment.association_route_table_id
        if rt_id and rt_id not in seen:
            seen.append(rt_id)
    return seen


@dataclass
class DiscoveryOptions:
    org_role_arn: str  # arn:aws:iam::MGMT:role/CNA-ReadOnly
    # Which identity calls sts:AssumeRole — no default, so every caller (the
    # CLI, the API) states it; see cna.core.auth.
    # AMBIENT (the CLI): the operator's own chain is the management session.
    # ACCESS_KEY: the key below is the management session (an Azure-hosted
    # appliance, which has no AWS identity). APPLIANCE_IDENTITY: the
    # container's own chain (ECS task role) assumes `org_role_arn` for the
    # management session and the per-account roles directly; no key at all.
    # A key with a keyless source, or no key with ACCESS_KEY, is refused.
    credential_source: AwsCredentialSource
    external_id: str | None = None
    regions: list[str] = field(default_factory=list)  # empty = all enabled regions
    account_ids: list[str] = field(default_factory=list)  # empty = all org accounts
    skip_opt_in_regions: bool = True
    resume: bool = False  # skip accounts with existing checkpoint
    max_concurrent_regions: int = 10
    # Endpoint used only to reach EC2 for describe_regions(), which must be
    # called against some enabled region before the region list is known.
    # Declared here rather than inlined at the call site so the aws-us-gov and
    # aws-cn partitions can override it — us-east-1 does not exist in either.
    # It is a last resort: see AWSDiscovery._region_for_region_lookup().
    region_lookup_endpoint: str = "us-east-1"
    # Explicit management-account credentials, used only with ACCESS_KEY.
    access_key_id: str | None = None
    secret_access_key: str | None = None
    session_token: str | None = None
    # BUILD-01 surpass-depth collectors (CloudWatch metrics, flow-log analysis,
    # TGW route analysis) run after topology when this is True. Off by default
    # so existing discovery behaviour is unchanged until a caller opts in.
    collect_surpass_depth: bool = False
    # Optional CloudWatch metric-spec override (list[aws_metrics.MetricSpec]);
    # None uses aws_metrics.DEFAULT_METRICS. Typed as a plain list to avoid an
    # import cycle with the metrics module.
    metric_specs: list | None = None
    # BUILD-01 C4, Cost Explorer network spend. Gated separately from
    # `collect_surpass_depth` because it is the only depth collector that needs
    # an IAM action outside EC2/CloudWatch/Logs (`ce:GetCostAndUsage`), and the
    # appliances grant that action behind a switch of its own. Account-level,
    # not per region: Cost Explorer is a global, account-scoped service, so the
    # call sits in `_discover_account`, not `_discover_region`.
    collect_cost: bool = False
    # Cost Explorer lookback windows, in days. None uses
    # `aws_cost.DEFAULT_WINDOW_DAYS`; declared here rather than inlined so a
    # caller can narrow the windows without editing the collector.
    cost_window_days: tuple[int, ...] | None = None
    # The region whose Cost Explorer endpoint answers. Cost Explorer is global
    # but its endpoint is regional, and an assumed-role session carries no
    # region of its own. Declared for the same reason as
    # `region_lookup_endpoint`: us-east-1 does not exist in aws-us-gov or
    # aws-cn, so a literal at the call site would be wrong there.
    cost_explorer_endpoint_region: str = "us-east-1"


class AWSDiscovery:
    """Orchestrates cross-account, cross-region AWS network discovery."""

    def __init__(
        self,
        store: EngagementStore,
        options: DiscoveryOptions,
        progress_callback: Callable[[str], None] | None = None,
    ):
        self.store = store
        self.opts = options
        # Called with a short progress line before each account and each
        # region (mirrors AzureDiscovery). The API's job runner passes its
        # progress writer here, which is also its lease/cancel checkpoint: an
        # exception it raises propagates and stops discovery between regions.
        self._progress = progress_callback or (lambda _msg: None)
        self._mgmt_session: boto3.Session | None = None
        # The identity every per-account scanner role trusts. The management
        # session in AMBIENT / ACCESS_KEY mode; the container's own chain in
        # APPLIANCE_IDENTITY mode, where the management session is itself an
        # assumed role. Set by `run()`.
        self._assumer_session: boto3.Session | None = None
        # APPLIANCE_IDENTITY only: the task role's own account, which no
        # assumed role may belong to. Set by `run()`.
        self._appliance_account_id: str | None = None
        #: Member account id -> role ARN actually assumed there (review F4):
        #: root path or the org role's path. Built from the operator's own
        #: ARN, never from AWS text, so the API may log it.
        self.assumed_member_roles: dict[str, str] = {}

    @cached_property
    def _org_role(self) -> AwsRoleArn:
        """``opts.org_role_arn``, parsed strictly; member ARNs derive from it."""
        return parse_aws_role_arn(self.opts.org_role_arn)

    @property
    def _mgmt(self) -> boto3.Session:
        """The management-account session, established by ``run()``.

        ``_mgmt_session`` is Optional because it does not exist until ``run()``
        creates it. Every per-account helper runs after that, so a ``None`` here
        is a programming error, not a runtime condition — surface it as one
        rather than letting it become ``AttributeError: 'NoneType' object has no
        attribute 'client'`` several frames deeper (TODO.md T-410).
        """
        if self._mgmt_session is None:
            raise RuntimeError(
                "AWS management session not established — call run() before "
                "per-account discovery helpers."
            )
        return self._mgmt_session

    @property
    def _assumer(self) -> boto3.Session:
        """The session that calls ``sts:AssumeRole`` for each member account.

        Outside APPLIANCE_IDENTITY mode it is the management session itself.
        In that mode it must have been set by ``run()`` — reusing the assumed
        management session there would chain roles under an identity the
        member accounts do not trust, so a missing one is an error.
        """
        if self._assumer_session is not None:
            return self._assumer_session
        if self.opts.credential_source is AwsCredentialSource.APPLIANCE_IDENTITY:
            raise RuntimeError(
                "Appliance identity session not established — call run() before "
                "per-account discovery helpers."
            )
        return self._mgmt

    # ------------------------------------------------------------------ setup

    def _assume_role_arn(self, base: boto3.Session, role: AwsRoleArn) -> boto3.Session:
        """A refreshing session for ``role``, assumed from ``base`` with the ExternalId.

        In APPLIANCE_IDENTITY mode the role is checked by
        :func:`refuse_unsafe_appliance_trust` before every assumption of it —
        the first and each refresh — with the same session name and duration.
        """
        before_assume: Callable[[], None] | None = None
        if self.opts.credential_source is AwsCredentialSource.APPLIANCE_IDENTITY:
            own_account_id = self._appliance_account_id
            external_id = self.opts.external_id
            if own_account_id is None or external_id is None:
                raise RuntimeError(
                    "Appliance identity account not established — call run() before "
                    "per-account discovery helpers."
                )

            def before_assume() -> None:
                refuse_unsafe_appliance_trust(
                    base,
                    role,
                    own_account_id=own_account_id,
                    external_id=external_id,
                    session_name=AWS_DISCOVERY_SESSION_NAME,
                    duration_seconds=AWS_DISCOVERY_SESSION_SECONDS,
                )

        return assume_role_session(
            base,
            str(role),
            external_id=self.opts.external_id,
            session_name=AWS_DISCOVERY_SESSION_NAME,
            duration_seconds=AWS_DISCOVERY_SESSION_SECONDS,
            before_assume=before_assume,
        )

    def _assume_role(self, account_id: str) -> boto3.Session:
        """Assume the CNA read-only role in a member account.

        The member role keeps ``org_role_arn``'s partition and name. Its path:

        * APPLIANCE_IDENTITY (new in CORE #193, no legacy rows): the org
          role's path — the same role, same path, in each account.
        * ACCESS_KEY / AMBIENT: discovery assumed ``role/<name>`` (root path)
          in every member before CORE #193, whatever the org role's path, and
          existing configurations depend on that. The root path is tried
          first, exactly as before; only if it is denied and the org role has
          a path is the pathed role tried, so a pathed member role works too.
        """
        member = self._org_role.in_account(account_id)
        if (
            self.opts.credential_source is not AwsCredentialSource.APPLIANCE_IDENTITY
            and member.path != "/"
        ):
            root_path_member = replace(member, path="/")
            try:
                session = self._assume_role_arn(self._assumer, root_path_member)
            except AwsAssumeRoleError as e:
                if e.category != ASSUME_ROLE_DENIED:
                    raise
                logger.info("[%s] root-path role denied; trying the org role's path", account_id)
            else:
                self.assumed_member_roles[account_id] = str(root_path_member)
                return session
        session = self._assume_role_arn(self._assumer, member)
        self.assumed_member_roles[account_id] = str(member)
        return session

    def _establish_sessions(self) -> None:
        """Build the management and assumer sessions for the configured source.

        Validation runs first, so a mismatched source fails before any
        credential is read — there is no path from one source to another.
        """
        opts = self.opts
        validate_aws_credential_source(
            opts.credential_source,
            access_key_id=opts.access_key_id,
            secret_access_key=opts.secret_access_key,
            external_id=opts.external_id,
        )
        org_role = self._org_role  # parse before any session exists
        if opts.credential_source is AwsCredentialSource.ACCESS_KEY:
            self._mgmt_session = boto3.Session(
                aws_access_key_id=opts.access_key_id,
                aws_secret_access_key=opts.secret_access_key,
                aws_session_token=opts.session_token,
            )
            self._assumer_session = self._mgmt_session
        elif opts.credential_source is AwsCredentialSource.APPLIANCE_IDENTITY:
            # boto3's default chain; on ECS, the task role via the container
            # credentials endpoint. No static key is passed, by construction.
            self._assumer_session = boto3.Session()
            self._appliance_account_id = caller_account_id(self._assumer_session)
            self._mgmt_session = self._assume_role_arn(self._assumer_session, org_role)
        else:
            self._mgmt_session = boto3.Session()
            self._assumer_session = self._mgmt_session

    def _list_org_accounts(self) -> list[AWSAccount]:
        """List all accounts in the AWS Organization from the management account."""
        orgs = self._mgmt.client("organizations")
        accounts = []
        cursor = PaginationCursor()
        while cursor.has_more:
            kwargs = {"MaxResults": 20}
            if cursor.token:
                kwargs["NextToken"] = cursor.token
            try:
                resp = with_retry()(orgs.list_accounts)(**kwargs)
            except botocore.exceptions.ClientError as e:
                if e.response["Error"]["Code"] == "AWSOrganizationsNotInUseException":
                    logger.warning(
                        "Account is not part of an AWS Organization. "
                        "Discovering management account only."
                    )
                    break
                if (
                    self.opts.credential_source is AwsCredentialSource.APPLIANCE_IDENTITY
                    and e.response["Error"]["Code"] in _ACCESS_DENIED_CODES
                ):
                    # The assumed scanner role, not a scanner user, lists the
                    # accounts in this mode. Fail closed rather than silently
                    # narrowing the assessment to one account. Categorised so
                    # the API can show the fix instead of a generic failure.
                    raise AwsAssumeRoleError(
                        f"{self.opts.org_role_arn} may not call organizations:ListAccounts.",
                        category=LIST_ACCOUNTS_DENIED,
                        remediation="Grant organizations:ListAccounts to the scanner role "
                        "in the management account (appliance-identity mode).",
                    ) from e
                raise
            for a in resp.get("Accounts", []):
                if a["Status"] != "ACTIVE":
                    logger.info("Skipping %s account %s (%s)", a["Status"], a["Id"], a["Name"])
                    continue
                accounts.append(
                    AWSAccount(
                        account_id=a["Id"],
                        account_name=a["Name"],
                    )
                )
            cursor.advance(resp.get("NextToken"))
        return accounts

    def _region_for_region_lookup(self, session: boto3.Session) -> str:
        """Pick the region whose EC2 endpoint answers describe_regions().

        Resolution order, most specific first:
          1. the session's own configured region (AWS_REGION, profile, or
             instance metadata) — always correct for the caller's partition;
          2. the first explicitly requested region, when the caller passed any;
          3. ``opts.region_lookup_endpoint``, the declared default.

        Never a literal at the call site: a hardcoded us-east-1 is wrong in the
        aws-us-gov and aws-cn partitions, where that region does not exist.
        """
        if session.region_name:
            return session.region_name
        if self.opts.regions:
            return self.opts.regions[0]
        return self.opts.region_lookup_endpoint

    def _get_enabled_regions(self, session: boto3.Session) -> list[str]:
        """Return all enabled regions, optionally filtered."""
        ec2 = session.client("ec2", region_name=self._region_for_region_lookup(session))
        resp = with_retry()(ec2.describe_regions)(
            Filters=[{"Name": "opt-in-status", "Values": ["opt-in-not-required", "opted-in"]}],
        )
        regions = [r["RegionName"] for r in resp["Regions"]]
        if self.opts.skip_opt_in_regions:
            regions = [r for r in regions if r not in _OPT_IN_REGIONS]
        if self.opts.regions:
            regions = [r for r in regions if r in self.opts.regions]
        return sorted(regions)

    # --------------------------------------------------------------- per-region

    def _discover_region(
        self, session: boto3.Session, account_id: str, region: str
    ) -> AWSRegionTopology:
        """Run full network discovery for one account + region combination."""
        ec2 = session.client("ec2", region_name=region)
        dc = session.client("directconnect", region_name=region)
        topo = AWSRegionTopology(account_id=account_id, region=region)

        try:
            topo.vpcs = self._collect_vpcs(ec2, account_id, region)
            topo.transit_gateways = self._collect_tgws(ec2, account_id, region)
            topo.direct_connect_connections = self._collect_dx(dc, account_id, region)
            topo.vpn_gateways = self._collect_vpn_gateways(ec2, account_id, region)
            topo.aws_network_firewalls = self._collect_network_firewalls(
                session, account_id, region
            )
            topo.waf_web_acls = self._collect_waf_web_acls(session, account_id, region)
            # BUILD-01 surpass-depth collectors (metrics, flow-log analysis, TGW
            # route analysis). Each degrades to its own records/notes and never
            # fails the region. Guarded so a depth-collector fault never loses
            # the topology already collected above.
            if self.opts.collect_surpass_depth:
                self._collect_surpass_depth(session, ec2, topo, account_id, region)
        except botocore.exceptions.ClientError as e:
            error = e.response.get("Error", {})
            code = error.get("Code", "")
            # AWS's own text can carry account ids, ARNs, policy fragments and
            # request ids: server-side log only, never the stored topology or
            # the exception the job may surface (CORE #312).
            raw_message = log_safe(error.get("Message", ""))
            if code == _AUTH_FAILURE_CODE:
                logger.error(
                    "Auth failure in %s/%s: %s — %s", account_id, region, code, raw_message
                )
                raise CNAAuthError(
                    f"Auth failure in {account_id}/{region}: the credential was rejected."
                ) from e
            category = aws_region_error_category(
                code, e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            )
            logger.log(
                logging.ERROR if category == OTHER else logging.WARNING,
                "Region %s/%s blocked (%s): %s — %s",
                account_id,
                region,
                category,
                code,
                raw_message,
            )
            topo.discovery_blocked = True
            topo.block_reason = format_block_reason(
                category, AWS_REGION_BLOCK_REMEDIATION[category]
            )

        return topo

    def _collect_surpass_depth(
        self, session, ec2, topo: AWSRegionTopology, account_id: str, region: str
    ) -> None:
        """Run the BUILD-01 depth collectors and attach results to `topo`.

        Metrics (C1), flow-log analysis (C2) and TGW route analysis (C3). Each
        is wrapped so a single collector fault degrades that capability with a
        logged warning rather than losing the region. All are read-only.
        """
        from cna.modules.network.discovery.aws_metrics import AWSMetricsCollector, _Target
        from cna.modules.network.discovery.aws_network_depth import (
            FlowLogAnalyzer,
            TransitGatewayRouteAnalyzer,
        )

        # C1 — metrics for NAT gateways, TGWs and (region) load balancers.
        try:
            targets: list[_Target] = []
            for vpc in topo.vpcs:
                for nat in getattr(vpc, "nat_gateways", []) or []:
                    targets.append(_Target("nat-gateway", nat.id, nat.id))
            for tgw in topo.transit_gateways:
                targets.append(_Target("transit-gateway", tgw.id, tgw.id))
            if targets:
                cw = session.client("cloudwatch", region_name=region)
                collector = AWSMetricsCollector(
                    cw, account_id, region, metric_specs=self.opts.metric_specs
                )
                topo.network_metrics = collector.collect(targets)
        except AwsAssumeRoleError:
            raise  # a trust refusal on refresh fails the job (review F1)
        except Exception as e:  # depth collector must not lose the region
            logger.warning("[%s/%s] metrics collection degraded: %s", account_id, region, e)

        # C2 — flow-log analysis per VPC.
        try:
            vpc_ids = [v.id for v in topo.vpcs]
            if vpc_ids:
                logs = session.client("logs", region_name=region)
                topo.flow_log_summaries = FlowLogAnalyzer(ec2, logs, account_id, region).analyze(
                    vpc_ids
                )
        except AwsAssumeRoleError:
            raise
        except Exception as e:
            logger.warning("[%s/%s] flow-log analysis degraded: %s", account_id, region, e)

        # C3 — TGW route analysis (route tables discovered from the TGWs).
        try:
            rt_map: dict[str, str] = {}
            for tgw in topo.transit_gateways:
                for rt_id in getattr(tgw, "route_table_ids", []) or []:
                    rt_map[rt_id] = tgw.id
            if rt_map:
                topo.tgw_route_analyses = TransitGatewayRouteAnalyzer(
                    ec2, account_id, region
                ).analyze(rt_map)
        except AwsAssumeRoleError:
            raise
        except Exception as e:
            logger.warning("[%s/%s] TGW route analysis degraded: %s", account_id, region, e)

    def _collect_vpcs(self, ec2, account_id: str, region: str) -> list[VPC]:
        vpcs = []
        paginator = ec2.get_paginator("describe_vpcs")
        for page in paginator.paginate():
            for v in page["Vpcs"]:
                name = self._tag(v, "Name")
                vpc = VPC(
                    id=v["VpcId"],
                    name=name,
                    cidr=v["CidrBlock"],
                    secondary_cidrs=[
                        a["CidrBlock"]
                        for a in v.get("CidrBlockAssociationSet", [])
                        if a["CidrBlockState"]["State"] == "associated"
                        and a["CidrBlock"] != v["CidrBlock"]
                    ],
                    is_default=v.get("IsDefault", False),
                    flow_logs_enabled=False,  # checked separately if needed
                    tags={t["Key"]: t["Value"] for t in v.get("Tags", [])},
                )
                vpc.subnets = self._collect_subnets(ec2, v["VpcId"])
                vpc.route_tables = self._collect_route_tables(ec2, v["VpcId"])
                vpc.internet_gateways = self._collect_igws(ec2, v["VpcId"])
                vpc.nat_gateways = self._collect_nats(ec2, v["VpcId"])
                vpc.peering_connections = self._collect_peering(ec2, v["VpcId"])
                vpc.security_groups = self._collect_security_groups(ec2, v["VpcId"])
                vpc.nacls = self._collect_nacls(ec2, v["VpcId"])
                vpcs.append(vpc)
                logger.debug(
                    "Collected VPC %s (%s) in %s/%s",
                    v["VpcId"],
                    name or "unnamed",
                    account_id,
                    region,
                )
        return vpcs

    def _collect_subnets(self, ec2, vpc_id: str) -> list[Subnet]:
        subnets = []
        paginator = ec2.get_paginator("describe_subnets")
        for page in paginator.paginate(Filters=[{"Name": "vpc-id", "Values": [vpc_id]}]):
            for s in page["Subnets"]:
                subnet_type = SubnetType.UNKNOWN
                # Public: has route to IGW in its route table
                # We resolve this post-collection once route tables are built
                subnets.append(
                    Subnet(
                        id=s["SubnetId"],
                        name=self._tag(s, "Name"),
                        cidr=s["CidrBlock"],
                        az=s["AvailabilityZone"],
                        subnet_type=subnet_type,
                        nacl_id=None,  # resolved from NACL associations
                        auto_assign_public_ip=s.get("MapPublicIpOnLaunch", False),
                    )
                )
        return subnets

    def _collect_route_tables(self, ec2, vpc_id: str) -> list[RouteTable]:
        tables = []
        paginator = ec2.get_paginator("describe_route_tables")
        for page in paginator.paginate(Filters=[{"Name": "vpc-id", "Values": [vpc_id]}]):
            for rt in page["RouteTables"]:
                routes = []
                for r in rt.get("Routes", []):
                    dest = (
                        r.get("DestinationCidrBlock")
                        or r.get("DestinationIpv6CidrBlock")
                        or r.get("DestinationPrefixListId", "unknown")
                    )
                    target = (
                        r.get("GatewayId")
                        or r.get("NatGatewayId")
                        or r.get("TransitGatewayId")
                        or r.get("VpcPeeringConnectionId")
                        or r.get("NetworkInterfaceId")
                        or r.get("InstanceId")
                        or r.get("LocalGatewayId", "local")
                    )
                    target_type = self._infer_target_type(target)
                    routes.append(
                        RouteEntry(
                            destination=dest,
                            target=target,
                            target_type=target_type,
                            state=r.get("State", "active"),
                        )
                    )
                is_main = any(a.get("Main", False) for a in rt.get("Associations", []))
                assoc_subnets = [
                    a["SubnetId"] for a in rt.get("Associations", []) if "SubnetId" in a
                ]
                tables.append(
                    RouteTable(
                        id=rt["RouteTableId"],
                        name=self._tag(rt, "Name"),
                        associated_subnet_ids=assoc_subnets,
                        routes=routes,
                        is_main=is_main,
                    )
                )
        return tables

    def _collect_igws(self, ec2, vpc_id: str) -> list[InternetGateway]:
        igws = []
        resp = with_retry()(ec2.describe_internet_gateways)(
            Filters=[{"Name": "attachment.vpc-id", "Values": [vpc_id]}],
        )
        for igw in resp.get("InternetGateways", []):
            igws.append(
                InternetGateway(
                    id=igw["InternetGatewayId"],
                    name=self._tag(igw, "Name"),
                    state="attached",
                )
            )
        return igws

    def _collect_nats(self, ec2, vpc_id: str) -> list[NatGateway]:
        nats = []
        paginator = ec2.get_paginator("describe_nat_gateways")
        for page in paginator.paginate(
            Filter=[
                {"Name": "vpc-id", "Values": [vpc_id]},
                {"Name": "state", "Values": ["available", "pending"]},
            ]
        ):
            for nat in page["NatGateways"]:
                public_ip = None
                for addr in nat.get("NatGatewayAddresses", []):
                    if addr.get("PublicIp"):
                        public_ip = addr["PublicIp"]
                        break
                nats.append(
                    NatGateway(
                        id=nat["NatGatewayId"],
                        name=self._tag(nat, "Name"),
                        subnet_id=nat["SubnetId"],
                        state=nat["State"],
                        public_ip=public_ip,
                    )
                )
        return nats

    def _collect_peering(self, ec2, vpc_id: str) -> list[VpcPeeringConnection]:
        peerings = []
        for role in ["requester-vpc-info.vpc-id", "accepter-vpc-info.vpc-id"]:
            paginator = ec2.get_paginator("describe_vpc_peering_connections")
            for page in paginator.paginate(Filters=[{"Name": role, "Values": [vpc_id]}]):
                for p in page["VpcPeeringConnections"]:
                    state_code = p["Status"]["Code"]
                    try:
                        state = PeeringState(state_code)
                    except ValueError:
                        state = PeeringState.ACTIVE
                    req = p["RequesterVpcInfo"]
                    acc = p["AccepterVpcInfo"]
                    peerings.append(
                        VpcPeeringConnection(
                            id=p["VpcPeeringConnectionId"],
                            name=self._tag(p, "Name"),
                            requester_vpc_id=req["VpcId"],
                            requester_account_id=req["OwnerId"],
                            requester_region=req.get("Region", ""),
                            accepter_vpc_id=acc["VpcId"],
                            accepter_account_id=acc["OwnerId"],
                            accepter_region=acc.get("Region", ""),
                            state=state,
                        )
                    )
        return peerings

    def _collect_security_groups(self, ec2, vpc_id: str) -> list[SecurityGroup]:
        sgs = []
        paginator = ec2.get_paginator("describe_security_groups")
        for page in paginator.paginate(Filters=[{"Name": "vpc-id", "Values": [vpc_id]}]):
            for sg in page["SecurityGroups"]:
                rules = []
                for perm in sg.get("IpPermissions", []):
                    rules.extend(self._parse_sg_rules(perm, "ingress"))
                for perm in sg.get("IpPermissionsEgress", []):
                    rules.extend(self._parse_sg_rules(perm, "egress"))
                sgs.append(
                    SecurityGroup(
                        id=sg["GroupId"],
                        name=sg.get("GroupName"),
                        description=sg.get("Description"),
                        vpc_id=vpc_id,
                        rules=rules,
                        tags={t["Key"]: t["Value"] for t in sg.get("Tags", [])},
                    )
                )
        return sgs

    def _parse_sg_rules(self, perm: dict, direction: str) -> list[SecurityGroupRule]:
        rules = []
        protocol = perm.get("IpProtocol", "-1")
        from_port = perm.get("FromPort")
        to_port = perm.get("ToPort")
        cidr_ranges = [r["CidrIp"] for r in perm.get("IpRanges", [])] + [
            r["CidrIpv6"] for r in perm.get("Ipv6Ranges", [])
        ]
        for sg_ref in perm.get("UserIdGroupPairs", []):
            rules.append(
                SecurityGroupRule(
                    direction=direction,
                    protocol=protocol,
                    from_port=from_port,
                    to_port=to_port,
                    source_sg_id=sg_ref.get("GroupId"),
                )
            )
        if cidr_ranges or not perm.get("UserIdGroupPairs"):
            rules.append(
                SecurityGroupRule(
                    direction=direction,
                    protocol=protocol,
                    from_port=from_port,
                    to_port=to_port,
                    cidr_ranges=cidr_ranges,
                )
            )
        return rules

    def _collect_nacls(self, ec2, vpc_id: str) -> list[NACL]:
        nacls = []
        paginator = ec2.get_paginator("describe_network_acls")
        for page in paginator.paginate(Filters=[{"Name": "vpc-id", "Values": [vpc_id]}]):
            for nacl in page["NetworkAcls"]:
                entries = []
                for e in nacl.get("Entries", []):
                    entries.append(
                        NACLEntry(
                            rule_number=e["RuleNumber"],
                            protocol=e["Protocol"],
                            rule_action=e["RuleAction"],
                            cidr=e.get("CidrBlock", e.get("Ipv6CidrBlock", "0.0.0.0/0")),
                            from_port=e.get("PortRange", {}).get("From"),
                            to_port=e.get("PortRange", {}).get("To"),
                            egress=e.get("Egress", False),
                        )
                    )
                assoc_subnets = [a["SubnetId"] for a in nacl.get("Associations", [])]
                nacls.append(
                    NACL(
                        id=nacl["NetworkAclId"],
                        name=self._tag(nacl, "Name"),
                        vpc_id=vpc_id,
                        is_default=nacl.get("IsDefault", False),
                        entries=entries,
                        associated_subnet_ids=assoc_subnets,
                    )
                )
        return nacls

    def _collect_tgws(self, ec2, account_id: str, region: str) -> list[TransitGateway]:
        tgws = []
        paginator = ec2.get_paginator("describe_transit_gateways")
        for page in paginator.paginate(Filters=[{"Name": "owner-id", "Values": [account_id]}]):
            for t in page["TransitGateways"]:
                opts = t.get("Options", {})
                attachments = self._collect_tgw_attachments(ec2, t["TransitGatewayId"])
                tgws.append(
                    TransitGateway(
                        id=t["TransitGatewayId"],
                        name=self._tag(t, "Name"),
                        owner_account_id=t["OwnerId"],
                        amazon_side_asn=opts.get("AmazonSideAsn"),
                        attachments=attachments,
                        route_table_ids=_associated_route_table_ids(attachments),
                        dns_support=opts.get("DnsSupport") == "enable",
                        vpn_ecmp_support=opts.get("VpnEcmpSupport") == "enable",
                        default_route_table_association=opts.get("DefaultRouteTableAssociation")
                        == "enable",
                        default_route_table_propagation=opts.get("DefaultRouteTablePropagation")
                        == "enable",
                    )
                )
        return tgws

    def _collect_tgw_attachments(self, ec2, tgw_id: str) -> list[TGWAttachment]:
        attachments = []
        paginator = ec2.get_paginator("describe_transit_gateway_attachments")
        for page in paginator.paginate(
            Filters=[{"Name": "transit-gateway-id", "Values": [tgw_id]}]
        ):
            for a in page["TransitGatewayAttachments"]:
                resource_type_raw = a.get("ResourceType", "vpc")
                resource_type = _TGW_ATTACHMENT_TYPES.get(resource_type_raw)
                if resource_type is None:
                    logger.warning(
                        "Unmapped transit gateway attachment type %r on %s — recorded as %s. "
                        "Add it to _TGW_ATTACHMENT_TYPES.",
                        resource_type_raw,
                        a.get("TransitGatewayAttachmentId", "?"),
                        AttachmentType.VPC,
                    )
                    resource_type = AttachmentType.VPC
                attachments.append(
                    TGWAttachment(
                        id=a["TransitGatewayAttachmentId"],
                        resource_id=a["ResourceId"],
                        resource_type=resource_type,
                        resource_owner_account_id=a["ResourceOwnerId"],
                        state=a["State"],
                        # DescribeTransitGatewayAttachments already returns the
                        # route table each attachment is associated with. Read
                        # it here rather than calling
                        # DescribeTransitGatewayRouteTables: the route tables
                        # reached this way are exactly those in use, and the
                        # assessment role needs no extra action for them.
                        association_route_table_id=(a.get("Association") or {}).get(
                            "TransitGatewayRouteTableId"
                        ),
                    )
                )
        return attachments

    def _collect_dx(self, dc, account_id: str, region: str) -> list[DirectConnectConnection]:
        connections = []
        try:
            resp = with_retry()(dc.describe_connections)()
            for c in resp.get("connections", []):
                connections.append(
                    DirectConnectConnection(
                        id=c["connectionId"],
                        name=c.get("connectionName"),
                        location=c.get("location", ""),
                        bandwidth=c.get("bandwidth", ""),
                        state=c.get("connectionState", ""),
                        owner_account_id=c.get("ownerAccount", account_id),
                    )
                )
        except botocore.exceptions.ClientError as e:
            logger.warning(
                "DirectConnect describe_connections failed in %s: %s",
                region,
                e.response["Error"]["Message"],
            )
        return connections

    def _collect_vpn_gateways(self, ec2, account_id: str, region: str) -> list[VpnGateway]:
        vgws = []
        try:
            resp = with_retry()(ec2.describe_vpn_gateways)()
            for v in resp.get("VpnGateways", []):
                attachments = v.get("VpcAttachments", [])
                vpc_id = attachments[0]["VpcId"] if attachments else None
                vgws.append(
                    VpnGateway(
                        id=v["VpnGatewayId"],
                        name=self._tag(v, "Name"),
                        state=v.get("State", ""),
                        type=v.get("Type", "ipsec.1"),
                        amazon_side_asn=v.get("AmazonSideAsn"),
                        vpc_id=vpc_id,
                    )
                )
        except botocore.exceptions.ClientError as e:
            logger.warning(
                "describe_vpn_gateways failed in %s: %s", region, e.response["Error"]["Message"]
            )
        return vgws

    def _collect_network_firewalls(
        self, session: boto3.Session, account_id: str, region: str
    ) -> list[AWSNetworkFirewall]:
        """Collect AWS Network Firewall resources in the region."""
        firewalls = []
        try:
            client = session.client("network-firewall", region_name=region)
            paginator = client.get_paginator("list_firewalls")
            for page in paginator.paginate():
                for fw_ref in page.get("Firewalls", []):
                    try:
                        detail = client.describe_firewall(FirewallArn=fw_ref["FirewallArn"])
                        fw = detail.get("Firewall", {})
                        status = detail.get("FirewallStatus", {})
                        log_s3 = False
                        log_cw = False
                        log_kinesis = False
                        try:
                            log_resp = client.describe_logging_configuration(
                                FirewallArn=fw_ref["FirewallArn"]
                            )
                            for lc in log_resp.get("LoggingConfiguration", {}).get(
                                "LogDestinationConfigs", []
                            ):
                                dest = lc.get("LogDestinationType", "")
                                if dest == "S3":
                                    log_s3 = True
                                elif dest == "CloudWatchLogs":
                                    log_cw = True
                                elif dest == "KinesisDataFirehose":
                                    log_kinesis = True
                        except AwsAssumeRoleError:
                            raise
                        except Exception as _e:
                            logger.debug(
                                "[%s/%s] Firewall logging config unavailable: %s",
                                account_id,
                                region,
                                _e,
                            )
                        firewalls.append(
                            AWSNetworkFirewall(
                                firewall_arn=fw.get("FirewallArn", ""),
                                firewall_name=fw.get("FirewallName", ""),
                                vpc_id=fw.get("VpcId", ""),
                                firewall_policy_arn=fw.get("FirewallPolicyArn"),
                                subnet_mappings=[
                                    s.get("SubnetId", "") for s in fw.get("SubnetMappings", [])
                                ],
                                delete_protection=fw.get("DeleteProtection", False),
                                subnet_change_protection=fw.get("SubnetChangeProtection", False),
                                firewall_policy_change_protection=fw.get(
                                    "FirewallPolicyChangeProtection", False
                                ),
                                firewall_status=status.get("Status", "READY"),
                                logging_s3_enabled=log_s3,
                                logging_cloudwatch_enabled=log_cw,
                                logging_kinesis_enabled=log_kinesis,
                                tags={t["Key"]: t["Value"] for t in fw.get("Tags", [])},
                            )
                        )
                    except AwsAssumeRoleError:
                        raise
                    except Exception as e:
                        logger.debug("[%s/%s] NFW detail failed: %s", account_id, region, e)
        except AwsAssumeRoleError:
            raise
        except Exception as e:
            logger.debug("[%s/%s] Network Firewall list failed: %s", account_id, region, e)
        return firewalls

    def _collect_waf_web_acls(
        self, session: boto3.Session, account_id: str, region: str
    ) -> list[AWSWAFWebACL]:
        """Collect AWS WAF v2 Web ACLs (REGIONAL scope only per region)."""
        web_acls = []
        try:
            client = session.client("wafv2", region_name=region)
            paginator = client.get_paginator("list_web_acls")
            for page in paginator.paginate(Scope="REGIONAL"):
                for acl_summary in page.get("WebACLs", []):
                    try:
                        detail = client.get_web_acl(
                            Name=acl_summary["Name"],
                            Scope="REGIONAL",
                            Id=acl_summary["Id"],
                        )
                        acl = detail.get("WebACL", {})
                        default_action = (
                            "Allow" if "Allow" in acl.get("DefaultAction", {}) else "Block"
                        )
                        rules = acl.get("Rules", [])
                        managed_count = sum(
                            1
                            for r in rules
                            if "ManagedRuleGroupStatement" in r.get("Statement", {})
                        )
                        custom_count = len(rules) - managed_count
                        assoc_resp = client.list_resources_for_web_acl(
                            WebACLArn=acl.get("ARN", ""), ResourceType="APPLICATION_LOAD_BALANCER"
                        )
                        associated = assoc_resp.get("ResourceArns", [])
                        vis = acl.get("VisibilityConfig", {})
                        web_acls.append(
                            AWSWAFWebACL(
                                web_acl_id=acl.get("Id", ""),
                                web_acl_arn=acl.get("ARN", ""),
                                name=acl.get("Name", ""),
                                scope="REGIONAL",
                                default_action=default_action,
                                managed_rule_groups_count=managed_count,
                                custom_rules_count=custom_count,
                                associated_resource_arns=associated,
                                sampled_requests_enabled=vis.get("SampledRequestsEnabled", False),
                                cloudwatch_metrics_enabled=vis.get(
                                    "CloudWatchMetricsEnabled", False
                                ),
                            )
                        )
                    except AwsAssumeRoleError:
                        raise
                    except Exception as e:
                        logger.debug("[%s/%s] WAF ACL detail failed: %s", account_id, region, e)
        except AwsAssumeRoleError:
            raise
        except Exception as e:
            logger.debug("[%s/%s] WAF v2 list failed: %s", account_id, region, e)
        return web_acls

    # ----------------------------------------------------------------- helpers

    @staticmethod
    def _tag(resource: dict, key: str) -> str | None:
        for t in resource.get("Tags", []):
            if t["Key"] == key:
                return t["Value"]
        return None

    @staticmethod
    def _infer_target_type(target: str) -> str:
        if not target:
            return "unknown"
        prefixes = [
            ("igw-", "igw"),
            ("nat-", "nat"),
            ("tgw-", "tgw"),
            ("pcx-", "pcx"),
            ("vgw-", "vpgw"),
            ("eni-", "eni"),
            ("lgw-", "lgw"),
            ("i-", "instance"),
        ]
        for prefix, typ in prefixes:
            if target.startswith(prefix):
                return typ
        if target == "local":
            return "local"
        return "unknown"

    # ----------------------------------------------------------------- run

    def _collect_account_cost(self, session, account_id: str) -> list[AWSNetworkCost]:
        """BUILD-01 C4 — network-attributable Cost Explorer spend for one account.

        Account-level, not per region: Cost Explorer is a global, account-scoped
        service, so this runs once per account from `_discover_account` rather
        than from `_discover_region`. Like the other depth collectors it
        degrades with a warning instead of losing the account.
        """
        from cna.modules.network.discovery.aws_cost import AWSCostCollector

        try:
            ce = session.client("ce", region_name=self.opts.cost_explorer_endpoint_region)
            return AWSCostCollector(
                ce, account_id, window_days=self.opts.cost_window_days
            ).collect()
        except AwsAssumeRoleError:
            raise  # a trust refusal on refresh fails the job (review F1)
        except Exception as e:  # a cost fault must not lose the account
            logger.warning("[%s] cost collection degraded: %s", account_id, e)
            return []

    def _discover_account(
        self,
        account,
        topology: AWSTopology,
        engagement_id: str,
    ) -> None:
        """Discover all regions in a single account and append to topology."""
        account_id = account.account_id
        logger.info(
            "[%s] Discovering account %s (%s)",
            engagement_id,
            account_id,
            account.account_name or "",
        )

        if self.opts.resume:
            checkpoints = self.store.list_completed_checkpoints(engagement_id, "aws")
            if any(account_id in c for c in checkpoints):
                logger.info(
                    "[%s] Skipping %s — checkpoint exists (--resume)", engagement_id, account_id
                )
                return

        try:
            if account.is_management_account:
                acct_session = self._mgmt
            else:
                acct_session = self._assume_role(account_id)
        except CNAAuthError as e:
            category = auth_error_category(e)
            logger.error("Cannot access account %s: %s", account_id, category)
            # Reported on the result, not just logged (review R1): a refused
            # or denied account must never vanish from the job's outcome.
            topology.skipped_accounts.append(
                AWSSkippedAccount(account_id=account_id, reason=category)
            )
            # Save the observed skip before auditing or advancing to another
            # account, so an interrupted run retains its latest evidence.
            self.store.write_aws_skipped_accounts(engagement_id, topology.skipped_accounts)
            # `cloud` travels inside the event dict: write_audit_event takes
            # (engagement_id, event) only, and passing "aws" positionally bound
            # it to `event`, so the following keyword raised TypeError — in the
            # one path that handles an inaccessible account (TODO.md T-402).
            self.store.write_audit_event(
                engagement_id,
                {
                    "type": "access_denied",
                    "cloud": "aws",
                    "account": account_id,
                    # A fixed category, never AWS's message (review F8).
                    "error_code": category,
                },
            )
            return

        if self.opts.collect_cost:
            topology.network_costs.extend(self._collect_account_cost(acct_session, account_id))

        regions = self._get_enabled_regions(acct_session)
        logger.info("[%s] Account %s: %d regions", engagement_id, account_id, len(regions))

        for region in regions:
            logger.info("[%s] %s / %s", engagement_id, account_id, region)
            self._progress(f"Account {account_id}: region {region}")
            region_topo = self._discover_region(acct_session, account_id, region)
            topology.regions.append(region_topo)

            # Positional, matching the signature
            # (engagement_id, platform, account_or_sub_id, data). Passing this
            # as `account_id=` raised TypeError on the first region of the first
            # account, so no AWS checkpoint was ever written (TODO.md T-410).
            checkpoint_key = f"aws_{account_id}_{region}"
            self.store.write_discovery_checkpoint(
                engagement_id,
                "aws",
                checkpoint_key,
                json.loads(region_topo.model_dump_json()),
            )

            vpc_count = len(region_topo.vpcs)
            blocked = " [BLOCKED]" if region_topo.discovery_blocked else ""
            logger.info(
                "[%s] %s/%s: %d VPCs%s", engagement_id, account_id, region, vpc_count, blocked
            )

    def run(self) -> AWSTopology:
        """Execute full discovery. Returns completed AWSTopology.

        Raises:
            CNAAuthError: If management account credentials fail.
        """
        engagement_id = self.store.engagement_id
        if engagement_id is None:
            raise ValueError(
                "EngagementStore is not bound to an engagement_id; "
                "construct it with EngagementStore(engagement_id=...) before discovery."
            )
        logger.info("[%s] AWS discovery starting", engagement_id)

        # 1. Establish the management (and assumer) session for the
        # configured credential source — see cna.core.auth.
        self._establish_sessions()
        identity = with_retry()(self._mgmt.client("sts").get_caller_identity)()
        mgmt_account_id = identity["Account"]
        logger.info("Management account: %s", mgmt_account_id)

        # 2. List org accounts
        accounts = self._list_org_accounts()
        if self.opts.account_ids:
            accounts = [a for a in accounts if a.account_id in self.opts.account_ids]
        if not accounts:
            accounts = [
                AWSAccount(
                    account_id=mgmt_account_id,
                    account_name="management",
                    is_management_account=True,
                )
            ]

        for a in accounts:
            if a.account_id == mgmt_account_id:
                a.is_management_account = True

        topology = AWSTopology(
            engagement_id=engagement_id,
            accounts=accounts,
            management_account_id=mgmt_account_id,
        )

        # 3. Start the account scan with an empty skipped-accounts file (CORE #311).
        # Startup auth and account enumeration have succeeded; only a new skip
        # rewrites the sidecar from here.
        self.store.write_aws_skipped_accounts(engagement_id, topology.skipped_accounts)
        for account in accounts:
            self._progress(
                f"Discovering account {account.account_id}"
                + (f" ({account.account_name})" if account.account_name else "")
            )
            self._discover_account(account, topology, engagement_id)

        logger.info(
            "[%s] AWS discovery complete. %d regions collected.",
            engagement_id,
            len(topology.regions),
        )
        return topology
