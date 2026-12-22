// Discovery job rows for display (CORE #319). Before CORE #312 the API wrote raw
// provider exception text into DiscoveryJob.progressLog ("[sub] BGP data
// skipped: <error>", "WARNING — vnets: HTTP 403 — <error>", "BLOCKED — <raw
// block_reason>", "NOT accessible — <error>", "Metrics: <error>") and, before
// PY-011, into errorMessage (str(exc)). Job rows are never rewritten, so the
// connections page props and GET /api/discovery-jobs/[jobId] pass every job
// through displaySafeDiscoveryJob: a line keeps its tail only when the tail is
// one of the fixed categories or remediations the backend writes now.
import type { ApplianceCloud } from "./ai-engine-rules";
import { isAwsCredentialRefusedMessage, isAwsRefusalMessage } from "./aws-refusal-messages";
import {
  AWS_ACCESS_DENIED_ADVICE,
  AZURE_ACCESS_DENIED_ADVICE,
  AZURE_BLOCK_REMEDIATION,
  DISCOVERY_REASON_CATEGORIES,
  fixedErrorSummary,
  isCanonicalBlockReason,
} from "./summarize-error";

// What replaces a redacted progress-line tail.
export const PROGRESS_SEE_LOGS = "see the discovery logs";
// What replaces an errorMessage that is raw provider text with no fixed advice.
export const JOB_ERROR_SEE_LOGS = "Discovery failed; see the discovery logs.";
// The Azure BLOCKED line's fallback when a subscription has no block_reason.
export const UNKNOWN_BLOCK_REASON = "unknown error";
// network_metrics.collection_error when the monitor SDK is absent
// (_collect_network_metrics in azure_discovery.py); every other value is a category.
export const METRICS_SDK_MISSING = "azure-mgmt-monitor not installed";
const CATEGORY = DISCOVERY_REASON_CATEGORIES.join("|");
const CATEGORY_ONLY = new RegExp(`^(?:${CATEGORY})$`);
// "<collector>: <category>" (an Azure collector failure since CORE #312).
const COLLECTOR_CATEGORY = new RegExp(`^[a-z_]+: (?:${CATEGORY})$`);
const COLLECTOR_NAME = /^([a-z_]+): /;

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
    isFixed: (tail) => tail === UNKNOWN_BLOCK_REASON || isCanonicalBlockReason(tail),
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

// Where a plain-text log entry starts: the "[hh:mm:ss UTC] " timestamp the
// writer (apps/cna-api/main.py) puts on every entry. Any other line, even one
// starting with "[", is a continuation of the entry before it.
const ENTRY_START = /^\[\d{2}:\d{2}:\d{2} UTC\] /;

// One progress entry, which may span lines (a multi-line exception message).
// Its first line goes through displaySafeProgressLine. Its continuation lines
// are part of the message's tail, so they are never shown: dropped when the
// first line was redacted, else replaced by a single PROGRESS_SEE_LOGS line.
export function displaySafeProgressEntry(entry: string): string {
  const [head, ...continuation] = entry.split("\n");
  const shown = displaySafeProgressLine(head);
  if (continuation.length === 0 || shown !== head) return shown;
  return `${shown}\n${PROGRESS_SEE_LOGS}`;
}

// A plain-text log: each entry grouped with its continuation lines (lines that
// do not start a new entry) before it is redacted as a whole.
function redactPlainText(text: string): string {
  const entries: string[][] = [];
  for (const line of text.split("\n")) {
    if (entries.length === 0 || ENTRY_START.test(line)) entries.push([line]);
    else entries[entries.length - 1].push(line);
  }
  return entries.map((lines) => displaySafeProgressEntry(lines.join("\n"))).join("\n");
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
    return redactPlainText(progressLog);
  }
  if (!Array.isArray(parsed)) return redactPlainText(progressLog);
  // No writer stores a non-string entry; its contents are not shown.
  const lines = parsed.map((entry) => (typeof entry === "string" ? entry : PROGRESS_SEE_LOGS));
  const shown = lines.map(displaySafeProgressEntry);
  const unchanged = parsed.every((entry, i) => typeof entry === "string" && shown[i] === entry);
  return unchanged ? progressLog : JSON.stringify(shown);
}

// Every errorMessage today's code writes verbatim (pinned in
// tests/fixtures/discovery_job_error_messages.json): the API's stale, restart,
// shutdown, cancel and never-started messages, the sanitize_downstream_error
// client messages, the /discovery/start details the web dispatch stores, and
// the web's own reaper and dispatch messages.
export const FIXED_JOB_ERRORS: ReadonlySet<string> = new Set([
  "Discovery stopped reporting progress (the API restarted or the job was interrupted). Start discovery again.",
  "Discovery was interrupted by an API restart — start discovery again.",
  "The API is restarting — start discovery again.",
  "Discovery was cancelled at the operator's request.",
  "Discovery never started — start it again.",
  "A downstream Azure service request failed. See the API logs for details.",
  "A downstream AWS service request failed. See the API logs for details.",
  "A downstream database request failed. See the API logs for details.",
  "A downstream service request failed. See the API logs for details.",
  "This API is already running or queueing its maximum number of discovery jobs — retry shortly.",
  "aws_role_arn is required for AWS discovery",
  "tenant_id is required",
  "job not found",
  // BearerTokenMiddleware (apps/cna-api/auth.py) when the web's CNA_API_TOKEN
  // is not the API's: discovery never started.
  "unauthorized",
  "Discovery was interrupted — start it again.",
  "The discovery service is busy — try again shortly.",
  "CNA_API_INTERNAL_URL is not configured.",
  // DISCOVERY_UNREACHABLE_MESSAGE (lib/discovery-jobs.ts): /discovery/start threw.
  "The discovery service could not be reached — start discovery again.",
  // DISCOVERY_CREDENTIAL_UNREADABLE_MESSAGE: the start payload could not be built.
  "The saved credential could not be read — ask an administrator to check the credential encryption key, then re-save it on Cloud Credentials.",
  // The fixed advice displaySafeJobError itself shows for legacy authorization text.
  AZURE_ACCESS_DENIED_ADVICE,
  AWS_ACCESS_DENIED_ADVICE,
]);

// The DiscoveryJobStatus enum in prisma/schema.prisma (pinned by
// discovery-job-display.test.ts and tests/unit/test_discovery_job_error_messages.py).
// Spelled out here so this module stays free of a runtime @prisma/client import.
export const DISCOVERY_JOB_STATUSES = ["QUEUED", "RUNNING", "COMPLETED", "FAILED", "CANCELLED"] as const;

// Messages built from fixed parts with a number or status name filled in. The
// AWS refusals (a role ARN or mode name in fixed text) are matched as whole
// templates by aws-refusal-messages.ts.
export const FIXED_JOB_ERROR_PATTERNS: readonly RegExp[] = [
  /^Discovery failed to start \(API error \d{3}\)\.$/,
  // start_discovery's 409 detail; the slot is the row's own status (CORE #324).
  new RegExp(`^job is (?:${DISCOVERY_JOB_STATUSES.join("|")}), not QUEUED — it cannot be started again$`),
];

// A categorised first line: a block_reason, which no errorMessage writer stores.
const ECHOED_CATEGORY = new RegExp(`^(?:${CATEGORY}): `);

// A stored errorMessage for display (CORE #319), by allow-list: a message
// today's code writes is shown unchanged. Anything else — raw provider text
// from a run before PY-011, or any value not known to be fixed — becomes its
// fixed advice (legacy authorization errors) or JOB_ERROR_SEE_LOGS.
export function displaySafeJobError(errorMessage: string | null, cloud: ApplianceCloud): string | null {
  if (typeof errorMessage !== "string") return errorMessage;
  if (
    FIXED_JOB_ERRORS.has(errorMessage) ||
    FIXED_JOB_ERROR_PATTERNS.some((p) => p.test(errorMessage)) ||
    isAwsRefusalMessage(errorMessage) ||
    isAwsCredentialRefusedMessage(errorMessage)
  ) {
    return errorMessage;
  }
  // Only replacement advice is kept. No writer stores a categorised
  // errorMessage, so one (even rebuilt by fixedErrorSummary) is not shown.
  const fixed = fixedErrorSummary(errorMessage, cloud);
  return fixed === null || ECHOED_CATEGORY.test(fixed) ? JOB_ERROR_SEE_LOGS : fixed;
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
