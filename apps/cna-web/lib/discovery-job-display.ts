// Discovery job rows for display (CORE #319). Before CORE #312 the API wrote raw
// provider exception text into DiscoveryJob.progressLog ("[sub] BGP data
// skipped: <error>", "WARNING — vnets: HTTP 403 — <error>", "BLOCKED — <raw
// block_reason>", "NOT accessible — <error>", "Metrics: <error>") and, before
// PY-011, into errorMessage (str(exc)). Job rows are never rewritten, so the
// connections page props and GET /api/discovery-jobs/[jobId] pass every job
// through displaySafeDiscoveryJob: a line keeps its tail only when the tail is
// one of the fixed categories or remediations the backend writes now.
import { AZURE_BLOCK_REMEDIATION, escapeRegExp } from "./discovery-block";
import type { ApplianceCloud } from "./ai-engine-rules";
import { DISCOVERY_REASON_CATEGORIES, fixedErrorSummary } from "./summarize-error";

// What replaces a redacted progress-line tail.
export const PROGRESS_SEE_LOGS = "see the discovery logs";
// What replaces an errorMessage that is raw provider text with no fixed advice.
export const JOB_ERROR_SEE_LOGS = "Discovery failed; see the discovery logs.";
// The Azure BLOCKED line's fallback when a subscription has no block_reason.
export const UNKNOWN_BLOCK_REASON = "unknown error";
// network_metrics.collection_error when the monitor SDK is absent
// (_collect_network_metrics in azure_discovery.py); every other value is a category.
export const METRICS_SDK_MISSING = "azure-mgmt-monitor not installed";
// An AWS refusal (_aws_refusal_message in apps/cna-api/main.py): a fixed
// category, message and remediation since CORE #193, never AWS's error text.
const AWS_REFUSAL_PREFIX = /^AWS discovery refused \(/;

const CATEGORY = DISCOVERY_REASON_CATEGORIES.join("|");
const CATEGORY_ONLY = new RegExp(`^(?:${CATEGORY})$`);
// "<collector>: <category>" (an Azure collector failure since CORE #312).
const COLLECTOR_CATEGORY = new RegExp(`^[a-z_]+: (?:${CATEGORY})$`);
const COLLECTOR_NAME = /^([a-z_]+): /;
// A stored Azure block_reason: "<category>: <remediation>", optionally followed
// by the collectors that failed, each with its category.
const AZURE_BLOCK_REASON = new RegExp(
  `^(?:${Object.entries(AZURE_BLOCK_REMEDIATION)
    .map(([category, remediation]) => escapeRegExp(`${category}: ${remediation}`))
    .join("|")})(?: Affected collectors: [a-z_]+: (?:${CATEGORY})(?:; [a-z_]+: (?:${CATEGORY}))*\\.)?$`,
);

interface ProgressRule {
  // Where the line's free tail starts; the first rule to match earliest wins.
  marker: RegExp;
  // True when the tail is fixed backend text and may be shown.
  isFixed: (tail: string, match: RegExpExecArray) => boolean;
  // The tail shown instead of free text.
  redacted: (tail: string) => string;
}

const PROGRESS_RULES: readonly ProgressRule[] = [
  // "[sub] NVA scan skipped: <e>", BGP, Observability, Metrics, Front Door WAF,
  // Defender for Cloud, and "FinOps/BC-DR analysis skipped: <e>". Current
  // discovery writes "skipped (<category>)", which has no marker.
  { marker: /\bskipped: /, isFixed: (tail) => CATEGORY_ONLY.test(tail), redacted: () => PROGRESS_SEE_LOGS },
  // "[sub] WARNING — <collector>: HTTP <status> — <e>"; now "<collector>: <category>".
  {
    marker: / WARNING — /,
    isFixed: (tail) => COLLECTOR_CATEGORY.test(tail),
    redacted: (tail) => {
      const collector = COLLECTOR_NAME.exec(tail);
      return collector ? `${collector[1]}: ${PROGRESS_SEE_LOGS}` : PROGRESS_SEE_LOGS;
    },
  },
  // "  <sub>: BLOCKED — <block_reason>".
  {
    marker: /: BLOCKED — /,
    isFixed: (tail) => tail === UNKNOWN_BLOCK_REASON || AZURE_BLOCK_REASON.test(tail),
    redacted: () => PROGRESS_SEE_LOGS,
  },
  // "Pre-check: subscription <id> NOT accessible — <e>. Verify SP has …" (before CORE #312).
  { marker: / NOT accessible — /, isFixed: () => false, redacted: () => `${PROGRESS_SEE_LOGS}.` },
  // "Pre-check: subscription <id> NOT accessible (<category>). <remediation>".
  {
    marker: new RegExp(` NOT accessible \\((${CATEGORY})\\)\\. `),
    isFixed: (tail, match) => tail === AZURE_BLOCK_REMEDIATION[match[1]],
    redacted: () => PROGRESS_SEE_LOGS,
  },
  // "[sub] Metrics: <collection_error>".
  {
    marker: /\] Metrics: /,
    isFixed: (tail) => CATEGORY_ONLY.test(tail) || tail === METRICS_SDK_MISSING,
    redacted: () => PROGRESS_SEE_LOGS,
  },
];

// One progress line for display: a free-text tail after a known marker becomes
// PROGRESS_SEE_LOGS; current lines, which carry fixed text only, are unchanged.
export function displaySafeProgressLine(line: string): string {
  let best: { rule: ProgressRule; match: RegExpExecArray } | null = null;
  for (const rule of PROGRESS_RULES) {
    const match = rule.marker.exec(line);
    if (match && (!best || match.index < best.match.index)) best = { rule, match };
  }
  if (!best) return line;
  const cut = best.match.index + best.match[0].length;
  const tail = line.slice(cut);
  return best.rule.isFixed(tail, best.match) ? line : line.slice(0, cut) + best.rule.redacted(tail);
}

function redactLines(text: string): string {
  return text.split("\n").map(displaySafeProgressLine).join("\n");
}

// A stored progressLog (a JSON array of lines, or legacy plain text) for display.
// Returned byte-for-byte when no line changes.
export function displaySafeProgressLog(progressLog: string | null): string | null {
  // Not stored (or not selected): nothing to redact.
  if (typeof progressLog !== "string") return progressLog;
  let parsed: unknown;
  try {
    parsed = JSON.parse(progressLog);
  } catch {
    return redactLines(progressLog);
  }
  if (!Array.isArray(parsed)) return redactLines(progressLog);
  const lines = parsed.map((entry) => (typeof entry === "string" ? entry : String(entry)));
  const shown = lines.map(displaySafeProgressLine);
  const unchanged = parsed.every((entry, i) => typeof entry === "string" && shown[i] === entry);
  return unchanged ? progressLog : JSON.stringify(shown);
}

// Shapes of raw AWS / Azure SDK error text (str(exc) before PY-011). None of the
// messages written today contain them: the sanitized downstream errors, the
// stale / restart / cancel messages and the web dispatch failures.
const PROVIDER_TEXT_SHAPES: readonly RegExp[] = [
  /\barn:aws[\w-]*:/i,
  /\/subscriptions\/[^\s/]+/i,
  /\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b/i,
  /\b\d{12}\b/,
  /\bAADSTS\d+/,
  /\b(?:request|correlation|trace)[ _-]?id\b/i,
  /An error occurred \(\w+\)/,
  /^\s*\(\w+\)/m,
  /^(?:Code|Message|Target|Inner ?error):/im,
  /\b(?:AuthorizationFailed|AccessDenied\w*|UnauthorizedOperation|AuthFailure|InvalidClientTokenId)\b/,
  /\b(?:ClientAuthenticationError|HttpResponseError|ClientError|botocore|azure\.core|get_token)\b/,
];

// A stored errorMessage for display. Raw provider text from a run before PY-011
// becomes its fixed advice (legacy authorization errors) or JOB_ERROR_SEE_LOGS;
// every message written today is returned unchanged.
export function displaySafeJobError(errorMessage: string | null, cloud: ApplianceCloud): string | null {
  if (typeof errorMessage !== "string" || AWS_REFUSAL_PREFIX.test(errorMessage)) return errorMessage;
  if (!PROVIDER_TEXT_SHAPES.some((shape) => shape.test(errorMessage))) return errorMessage;
  // Only fixed advice is kept; a categorised first line that still carries
  // provider-shaped text is not trusted either.
  const fixed = fixedErrorSummary(errorMessage, cloud);
  return fixed === null || PROVIDER_TEXT_SHAPES.some((shape) => shape.test(fixed)) ? JOB_ERROR_SEE_LOGS : fixed;
}

// A discovery job row for a page prop or API response (CORE #319).
export function displaySafeDiscoveryJob<T extends { errorMessage: string | null; progressLog: string | null }>(
  job: T,
  cloud: ApplianceCloud,
): T {
  return {
    ...job,
    errorMessage: displaySafeJobError(job.errorMessage, cloud),
    progressLog: displaySafeProgressLog(job.progressLog),
  };
}
