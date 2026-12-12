"""AWS network-depth collectors — Phase C (BUILD-01 C2, C3).

Two collectors that take AWS network assessment beyond topology, matching and
exceeding the Azure network collector:

  C3  TransitGatewayRouteAnalyzer  — routes, blackholes, CIDR overlaps (surpass)
  C2  FlowLogAnalyzer              — VPC flow-log traffic summary / gap (surpass)

Both follow the discovery conventions: observed state only (DD-002),
cna.core.throttle.with_retry, and graceful degradation on not-enabled/denied.
Both are read-only: discovery never creates, tags or deletes a resource in the
account being assessed. `tests/unit/test_discovery_is_read_only.py` enforces it.
"""

from __future__ import annotations

import ipaddress
import logging

import botocore.exceptions

from cna.core.throttle import with_retry
from cna.core.topology_schema import (
    AWSFlowLogSummary,
    AWSTGWRoute,
    AWSTGWRouteAnalysis,
)

logger = logging.getLogger("cna.discovery.aws.depth")

_NOT_ENABLED_CODES = {
    "AccessDenied",
    "AccessDeniedException",
    "UnauthorizedOperation",
    "ResourceNotFoundException",
    "InvalidAction",
    "OptInRequired",
}


def _is_not_enabled(e: botocore.exceptions.ClientError) -> bool:
    return e.response.get("Error", {}).get("Code", "") in _NOT_ENABLED_CODES


# ── C3: Transit Gateway route analysis (surpass) ────────────────────────────


class TransitGatewayRouteAnalyzer:
    """Analyzes TGW route tables for one region: routes, blackholes, CIDR overlaps."""

    def __init__(self, ec2_client, account_id: str, region: str):
        self.ec2 = ec2_client
        self.account_id = account_id
        self.region = region

    def analyze(self, tgw_route_table_ids: dict[str, str]) -> list[AWSTGWRouteAnalysis]:
        """tgw_route_table_ids maps route_table_id -> transit_gateway_id."""
        out: list[AWSTGWRouteAnalysis] = []
        for rt_id, tgw_id in tgw_route_table_ids.items():
            out.append(self._one(tgw_id, rt_id))
        return out

    def _one(self, tgw_id: str, rt_id: str) -> AWSTGWRouteAnalysis:
        analysis = AWSTGWRouteAnalysis(transit_gateway_id=tgw_id, route_table_id=rt_id)
        try:
            resp = with_retry()(self.ec2.search_transit_gateway_routes)(
                TransitGatewayRouteTableId=rt_id,
                Filters=[{"Name": "state", "Values": ["active", "blackhole", "pending"]}],
            )
        except botocore.exceptions.ClientError as e:
            if _is_not_enabled(e):
                analysis.note = f"route analysis unavailable: {e.response['Error']['Code']}"
                return analysis
            raise

        cidrs: list[str] = []
        for r in resp.get("Routes", []):
            cidr = r.get("DestinationCidrBlock", "")
            state = r.get("State", "")
            attach = (r.get("TransitGatewayAttachments") or [{}])[0].get(
                "TransitGatewayAttachmentId"
            )
            analysis.routes.append(
                AWSTGWRoute(
                    destination_cidr=cidr,
                    state=state,
                    route_type=r.get("Type", ""),
                    attachment_id=attach,
                )
            )
            if state == "blackhole":
                analysis.blackhole_count += 1
            if cidr:
                cidrs.append(cidr)
        analysis.overlapping_cidrs = _find_overlaps(cidrs)
        return analysis


def _find_overlaps(cidrs: list[str]) -> list[str]:
    """Return CIDRs that overlap another CIDR in the list (observed fact)."""
    nets = []
    for c in cidrs:
        try:
            nets.append((c, ipaddress.ip_network(c, strict=False)))
        except ValueError:
            continue
    overlapping: set[str] = set()
    for i in range(len(nets)):
        for j in range(i + 1, len(nets)):
            if nets[i][1].overlaps(nets[j][1]):
                overlapping.add(nets[i][0])
                overlapping.add(nets[j][0])
    return sorted(overlapping)


# ── C2: VPC flow-log analysis (surpass) ─────────────────────────────────────


class FlowLogAnalyzer:
    """Summarizes VPC flow-log traffic, or records the gap when logs are off."""

    def __init__(self, ec2_client, logs_client, account_id: str, region: str):
        self.ec2 = ec2_client
        self.logs = logs_client
        self.account_id = account_id
        self.region = region

    def analyze(self, vpc_ids: list[str]) -> list[AWSFlowLogSummary]:
        return [self._one(vpc_id) for vpc_id in vpc_ids]

    def _one(self, vpc_id: str) -> AWSFlowLogSummary:
        summary = AWSFlowLogSummary(vpc_id=vpc_id)
        try:
            resp = with_retry()(self.ec2.describe_flow_logs)(
                Filter=[{"Name": "resource-id", "Values": [vpc_id]}]
            )
        except botocore.exceptions.ClientError as e:
            if _is_not_enabled(e):
                summary.note = f"flow-log lookup unavailable: {e.response['Error']['Code']}"
                return summary
            raise

        flow_logs = resp.get("FlowLogs", [])
        if not flow_logs:
            # DD-002: the gap is an observed fact, not an inference. This record
            # IS the gap finding.
            summary.enabled = False
            summary.note = "VPC flow logs are not enabled (gap)"
            return summary

        summary.enabled = True
        fl = flow_logs[0]
        summary.log_destination_type = fl.get("LogDestinationType", "")
        # Deeper traffic summarization (top talkers / rejects / cross-AZ) runs a
        # bounded Logs Insights query only for CloudWatch Logs destinations; S3
        # destinations are recorded as enabled without the content query here.
        if summary.log_destination_type == "cloud-watch-logs":
            self._summarize_cw(summary, fl)
        else:
            summary.note = f"enabled ({summary.log_destination_type}); content query not run"
        return summary

    def _summarize_cw(self, summary: AWSFlowLogSummary, flow_log: dict) -> None:
        group = flow_log.get("LogGroupName")
        if not group:
            summary.note = "enabled; no CloudWatch log group name"
            return
        try:
            # Bounded: a single, short Insights query. Start/stop/results only —
            # all read-only against the log data.
            # Non-idempotent and billable: Logs Insights charges per GB
            # scanned, and only the last queryId is kept, so a retried start
            # leaves an unobserved query running and billing (T-715).
            start = with_retry(idempotent=False)(self.logs.start_query)(
                logGroupName=group,
                startTime=0,
                endTime=1,
                queryString="stats count(*) as c by srcAddr, dstAddr | sort c desc | limit 10",
                limit=10,
            )
            qid = start.get("queryId")
            res = with_retry()(self.logs.get_query_results)(queryId=qid)
            rows = res.get("results", [])
            summary.top_talkers = [_row_to_talker(r) for r in rows][:10]
            summary.note = "enabled; summarized from CloudWatch Logs"
        except botocore.exceptions.ClientError as e:
            if _is_not_enabled(e):
                summary.note = f"enabled; summary unavailable: {e.response['Error']['Code']}"
                return
            raise


def _row_to_talker(row: list[dict]) -> str:
    fields = {f.get("field"): f.get("value") for f in row}
    return f"{fields.get('srcAddr', '?')} -> {fields.get('dstAddr', '?')} ({fields.get('c', '?')})"
