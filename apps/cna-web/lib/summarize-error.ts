// Condense raw cloud SDK/backend error text into one readable sentence for the UI.
// The full raw text remains in the database record / server logs; this helper is
// the single web-side boundary that guarantees client surfaces never render an
// unbounded, multi-line raw exception dump (Requirement 2.3, app-typescript area).
import { AZURE_DISCOVERY_REQUIRED_ROLE } from "./azure-discovery-permissions";
import type { ApplianceCloud } from "./ai-engine-rules";

// Free text (legacy reasons, backend detail) is cut to one short line.
export const MAX_LEN = 220;
// A categorised reason is the backend's own fixed remediation, not provider
// text, so it gets a bound that fits the longest the backend writes (Azure
// auth_failed with every Phase 1 collector listed is 803 characters; see
// tests/fixtures/discovery_block_reasons.json) and still caps a tampered or
// corrupted stored value.
export const CATEGORIZED_REASON_MAX_LEN = 1000;
// cna/api_errors.py deliberately omits the SDK cause from this message.
const AWS_SANITIZED_DOWNSTREAM_ERROR = "A downstream AWS service request failed. See the API logs for details.";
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
  // access_denied gets the canonical Reader advice; every other category (and
  // every AWS one — the role was already assumed) shows its stored remediation.
  const category = blockReasonCategory(firstLine);
  if (category) {
    if (cloud === "azure" && category === "access_denied") return AZURE_ACCESS_DENIED_ADVICE;
    return boundedFirstLine(firstLine, CATEGORIZED_REASON_MAX_LEN);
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
