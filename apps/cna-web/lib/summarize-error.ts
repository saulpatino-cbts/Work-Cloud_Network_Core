// Condense raw cloud SDK/backend error text into one readable sentence for the UI.
// The full raw text remains in the database record / server logs; this helper is
// the single web-side boundary that guarantees client surfaces never render an
// unbounded, multi-line raw exception dump (Requirement 2.3, app-typescript area).
import { AZURE_DISCOVERY_REQUIRED_ROLE } from "./azure-discovery-permissions";
import type { ApplianceCloud } from "./ai-engine-rules";

const MAX_LEN = 220;
// cna/api_errors.py deliberately omits the SDK cause from this message.
const AWS_SANITIZED_DOWNSTREAM_ERROR = "A downstream AWS service request failed. See the API logs for details.";
// `access[ _]denied` also matches the fixed `access_denied` category discovery
// now stores in block_reason instead of provider text (CORE #312).
const AWS_AUTHORIZATION_ERROR = /\b(?:AccessDenied(?:Exception)?|UnauthorizedOperation)\b|not authorized to perform|access[ _]denied/i;
// Legacy free-text Azure reasons, and the `access_denied` category (CORE #312).
const AZURE_AUTHORIZATION_ERROR = /AuthorizationFailed|does not have authorization|\baccess_denied\b/i;

export function summarizeErrorText(reason: string, cloud: ApplianceCloud = "azure"): string {
  let text = reason;
  try {
    const parsed = JSON.parse(reason) as { error?: { message?: string }; message?: string; detail?: string };
    const m = parsed?.error?.message ?? parsed?.message ?? parsed?.detail;
    if (typeof m === "string" && m.trim()) text = m;
  } catch {
    /* not JSON — use as-is */
  }
  const firstLine = text.split("\n")[0].trim();
  if (firstLine === AWS_SANITIZED_DOWNSTREAM_ERROR) {
    return `${AWS_SANITIZED_DOWNSTREAM_ERROR} Check AWS service health and region settings before retrying.`;
  }
  if (cloud === "aws" && AWS_AUTHORIZATION_ERROR.test(text)) {
    return "Access denied by AWS — check the discovery role’s trust policy and the caller’s permission to assume it. If role assumption succeeds, check the role’s read permissions for the denied operation.";
  }
  if (cloud === "azure" && AZURE_AUTHORIZATION_ERROR.test(text)) {
    return `Access denied by Azure — grant the service principal ${AZURE_DISCOVERY_REQUIRED_ROLE} on this subscription, then re-run discovery.`;
  }
  return firstLine.length > MAX_LEN ? `${firstLine.slice(0, MAX_LEN)}…` : firstLine;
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
