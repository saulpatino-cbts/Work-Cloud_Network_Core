// Condense raw cloud SDK/backend error text into one readable sentence for the UI.
// The full raw text remains in the database record / server logs; this helper is
// the single web-side boundary that guarantees client surfaces never render an
// unbounded, multi-line raw exception dump (Requirement 2.3, app-typescript area).
import { AZURE_DISCOVERY_REQUIRED_ROLE } from "./azure-discovery-permissions";
import type { ApplianceCloud } from "./ai-engine-rules";

// Free text (legacy reasons, backend detail) is cut to one short line.
export const MAX_LEN = 220;
// A categorised reason is shown only when it is exactly the backend's own fixed
// text (isCanonicalBlockReason); this bound fits the longest the backend writes
// (Azure auth_failed with every Phase 1 collector listed is 803 characters; see
// tests/fixtures/discovery_block_reasons.json).
export const CATEGORIZED_REASON_MAX_LEN = 1000;
// cna/api_errors.py deliberately omits the SDK cause from this message.
export const AWS_SANITIZED_DOWNSTREAM_ERROR = "A downstream AWS service request failed. See the API logs for details.";
const AWS_AUTHORIZATION_ERROR = /\b(?:AccessDenied(?:Exception)?|UnauthorizedOperation)\b|not authorized to perform|access denied/i;
export const AZURE_ACCESS_DENIED_ADVICE = `Access denied by Azure — grant the service principal ${AZURE_DISCOVERY_REQUIRED_ROLE} on this subscription, then re-run discovery.`;
export const AWS_ACCESS_DENIED_ADVICE =
  "Access denied by AWS — check the discovery role’s trust policy and the caller’s permission to assume it. If role assumption succeeds, check the role’s read permissions for the denied operation.";
// Legacy free-text Azure reasons only (stored before CORE #312). A categorised
// reason is classified by its leading category alone, never by a substring.
const AZURE_AUTHORIZATION_ERROR = /AuthorizationFailed|does not have authorization/i;
// A discovery block_reason in the "<category>: <static remediation>" form
// (cna/modules/network/discovery/provider_errors.py, CORE #312). Reasons stored
// by earlier runs are free provider text and do not match.
export const DISCOVERY_REASON_CATEGORIES = [
  "auth_failed",
  "access_denied",
  "opt_in_required",
  "throttled",
  "other",
] as const;
export type DiscoveryReasonCategory = (typeof DISCOVERY_REASON_CATEGORIES)[number];
export const DISCOVERY_REASON_CATEGORY = new RegExp(`^(${DISCOVERY_REASON_CATEGORIES.join("|")}): `);

export function isCategorizedBlockReason(reason: string): boolean {
  return DISCOVERY_REASON_CATEGORY.test(reason);
}

// The leading category of a stored reason, or null for free (legacy) text.
export function blockReasonCategory(reason: unknown): DiscoveryReasonCategory | null {
  if (typeof reason !== "string") return null;
  const match = DISCOVERY_REASON_CATEGORY.exec(reason);
  return match ? (match[1] as DiscoveryReasonCategory) : null;
}

// AZURE_BLOCK_REMEDIATION in cna/modules/network/discovery/azure_discovery.py:
// the fixed remediation an Azure block_reason and the progress log carry after
// the category (pinned by tests/fixtures/discovery_block_reasons.json).
export const AZURE_BLOCK_REMEDIATION: Readonly<Record<string, string>> = {
  auth_failed:
    "Azure rejected the discovery credential. For a service principal, check its client secret or certificate is current and belongs to this tenant. For DefaultAzureCredential (managed identity, workload identity or environment credentials), check the identity is enabled for this appliance and can sign in to this tenant. Then re-run discovery.",
  access_denied: "Grant the service principal the Reader role on this subscription, then re-run discovery.",
  throttled: "Azure Resource Manager throttled discovery. Re-run discovery later.",
  other: "An unexpected Azure API error occurred. See the API logs for details, then re-run discovery.",
};
// AWS_REGION_BLOCK_REMEDIATION in cna/modules/network/discovery/aws_discovery.py
// (pinned by the same fixture).
export const AWS_BLOCK_REMEDIATION: Readonly<Record<string, string>> = {
  access_denied:
    "The discovery role may not read this region's network resources. Grant it read access to EC2, Direct Connect, Network Firewall and WAF, then re-run discovery. Otherwise an SCP or region restriction denies it; remove the region from the discovery regions if so.",
  opt_in_required:
    "The region is not enabled for this account. Enable it, or remove it from the discovery regions, then re-run discovery.",
  throttled: "AWS throttled discovery in this region. Re-run discovery later.",
  other: "An unexpected AWS API error blocked this region. See the API logs for details, then re-run discovery.",
};
// The Phase 1 collectors an Azure block_reason may list after "Affected
// collectors:" (the _run(...) calls in azure_discovery.py; pinned by
// azure_all_collectors_failed in the fixture).
export const AZURE_PHASE1_COLLECTORS = [
  "public_ips",
  "nsgs",
  "route_tables",
  "nat_gateways",
  "vnets",
  "virtual_wans",
  "route_servers",
  "firewalls",
  "application_gateways",
  "load_balancers",
  "virtual_network_gateways",
  "private_endpoints",
  "bastion_hosts",
  "private_dns_zones",
  "express_route_circuits",
] as const;

function escapeForRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function canonicalReasons(remediation: Readonly<Record<string, string>>): string {
  return Object.entries(remediation)
    .map(([category, text]) => escapeForRegExp(`${category}: ${text}`))
    .join("|");
}

// "<collector>: <category>" for a known Phase 1 collector and category.
const COLLECTOR_CATEGORY_PAIR = `(?:${AZURE_PHASE1_COLLECTORS.join("|")}): (?:${DISCOVERY_REASON_CATEGORIES.join("|")})`;
// Exactly the block_reason values the backend writes (format_block_reason with
// the remediation maps above; Azure optionally lists the failed collectors).
// Nothing else — in particular no "<category>: <provider text>" — matches.
const CANONICAL_BLOCK_REASON = new RegExp(
  `^(?:(?:${canonicalReasons(AWS_BLOCK_REMEDIATION)})|(?:${canonicalReasons(AZURE_BLOCK_REMEDIATION)})` +
    `(?: Affected collectors: ${COLLECTOR_CATEGORY_PAIR}(?:; ${COLLECTOR_CATEGORY_PAIR})*\\.)?)$`,
);

// True for a block_reason exactly as today's backend writes it (CORE #319).
export function isCanonicalBlockReason(reason: string): boolean {
  return reason.length <= CATEGORIZED_REASON_MAX_LEN && CANONICAL_BLOCK_REASON.test(reason);
}

// The fixed "<category>: <remediation>" for `category`, rebuilt from the
// constants alone: the cloud's own remediation, else the other cloud's (every
// category has one in at least one map). Nothing is copied from stored text.
export function rebuiltBlockReason(category: DiscoveryReasonCategory, cloud: ApplianceCloud): string {
  const [own, other] = cloud === "aws" ? [AWS_BLOCK_REMEDIATION, AZURE_BLOCK_REMEDIATION] : [AZURE_BLOCK_REMEDIATION, AWS_BLOCK_REMEDIATION];
  return `${category}: ${own[category] ?? other[category]}`;
}

function boundedFirstLine(text: string, maxLen: number = MAX_LEN): string {
  const firstLine = text.split("\n")[0].trim();
  return firstLine.length > maxLen ? `${firstLine.slice(0, maxLen)}…` : firstLine;
}

export function summarizeErrorText(reason: string, cloud: ApplianceCloud = "azure"): string {
  return fixedErrorSummary(reason, cloud) ?? boundedFirstLine(firstLineOf(reason));
}

// Shown for a blocked subscription's stored reason that is free provider text
// (stored by a run before CORE #312) and maps to no fixed advice (CORE #319).
export const BLOCK_REASON_SEE_LOGS = "Discovery was blocked; see the discovery logs.";

// A topology block_reason for display. Unlike summarizeErrorText (backend error
// details, whose first line is meant to be read), a free-text reason is never
// echoed: it is raw provider text that can carry account ids, ARNs, request ids
// and resource paths. It becomes fixed advice where one applies, else
// BLOCK_REASON_SEE_LOGS. A categorised reason shows its fixed remediation.
export function summarizeBlockReason(reason: string | null | undefined, cloud: ApplianceCloud = "azure"): string {
  if (typeof reason !== "string" || !reason.trim()) return BLOCK_REASON_SEE_LOGS;
  return fixedErrorSummary(reason, cloud) ?? BLOCK_REASON_SEE_LOGS;
}

function firstLineOf(reason: string): string {
  return messageText(reason).split("\n")[0].trim();
}

// A JSON error body's message, else the text as-is.
function messageText(reason: string): string {
  try {
    const parsed = JSON.parse(reason) as { error?: { message?: string }; message?: string; detail?: string };
    const m = parsed?.error?.message ?? parsed?.message ?? parsed?.detail;
    if (typeof m === "string" && m.trim()) return m;
  } catch {
    /* not JSON — use as-is */
  }
  return reason;
}

// The fixed text for a reason that maps to one (a categorised reason, the
// sanitized AWS downstream error, or legacy authorization text), else null.
export function fixedErrorSummary(reason: string, cloud: ApplianceCloud): string | null {
  const text = messageText(reason);
  const firstLine = firstLineOf(reason);
  if (firstLine === AWS_SANITIZED_DOWNSTREAM_ERROR) {
    return `${AWS_SANITIZED_DOWNSTREAM_ERROR} Check AWS service health and region settings before retrying.`;
  }
  // A categorised reason: only its leading category decides the advice. Azure
  // access_denied gets the canonical Reader advice. Any other reason is shown
  // only when it is exactly what the backend writes (the AWS role was already
  // assumed, so its access_denied keeps the region remediation); anything else
  // after the category — provider text in a tampered or legacy row — is never
  // echoed: the fixed reason is rebuilt from the category (CORE #319).
  const category = blockReasonCategory(firstLine);
  if (category) {
    if (cloud === "azure" && category === "access_denied") return AZURE_ACCESS_DENIED_ADVICE;
    return isCanonicalBlockReason(firstLine) ? firstLine : rebuiltBlockReason(category, cloud);
  }
  if (cloud === "aws" && AWS_AUTHORIZATION_ERROR.test(text)) {
    return AWS_ACCESS_DENIED_ADVICE;
  }
  if (cloud === "azure" && AZURE_AUTHORIZATION_ERROR.test(text)) {
    return AZURE_ACCESS_DENIED_ADVICE;
  }
  return null;
}

// Sanitize a backend-supplied `detail` string before it reaches a client surface.
// The internal API sanitizes its own error paths, but the web layer must not
// trust that unconditionally: any raw multi-line SDK text or over-long detail is
// collapsed to a single bounded line, and empty/whitespace detail falls back to
// the caller's generic message. Full detail stays in the server logs upstream.
export function sanitizeBackendDetail(
  detail: string | null | undefined,
  fallback: string,
  cloud?: ApplianceCloud,
): string {
  if (typeof detail !== "string" || !detail.trim()) return fallback;
  return summarizeErrorText(detail, cloud);
}
