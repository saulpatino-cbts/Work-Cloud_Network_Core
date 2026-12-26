import type { ApplianceCloud } from "./ai-engine-rules";
import {
  BLOCKED_FINDING_CAUSES,
  BLOCKED_FINDING_DESCRIPTION,
  BLOCKED_FINDING_LEGACY_DESCRIPTION,
  BLOCKED_FINDING_UNKNOWN_REASON,
  DISCOVERY_BLOCKED_TITLE_PREFIX,
  blockedBannerAdvice,
  blockedFindingCategory,
  displaySafeFindingDescription,
  escapeRegExp,
  isCurrentBlockedFindingDescription,
} from "./discovery-block";
import { displaySafeJobError, displaySafeProgressLog } from "./discovery-job-display";
import {
  AWS_ACCESS_DENIED_ADVICE,
  AWS_SANITIZED_DOWNSTREAM_ERROR,
  AZURE_ACCESS_DENIED_ADVICE,
  AZURE_BLOCK_REMEDIATION,
  BLOCK_REASON_SEE_LOGS,
  isCanonicalBlockReason,
  summarizeBlockReason,
} from "./summarize-error";

/**
 * The stored-value rewrites of the legacy provider text scrub (CORE #324 item
 * 3; the database pass is lib/legacy-provider-text-scrub.ts). None of them
 * copies stored free text:
 *   - errorMessage and progressLog become exactly what the display layer shows
 *     today (displaySafeJobError / displaySafeProgressLog);
 *   - a block_reason becomes a fixed value that summarizeBlockReason and the
 *     inventory banner render exactly as they render the legacy value, checked
 *     before it is returned;
 *   - a blocked-subscription description becomes what apps/cna-api writes today
 *     (BLOCKED_FINDING_* in provider_errors.py), keeping only the subscription
 *     id and the reason category.
 * Each is idempotent. A value with no safe rewrite throws ScrubRefusal, whose
 * message is fixed text.
 *
 * Runs under Node's type stripping as well as under tsc/vitest: erasable
 * syntax only and relative imports.
 */

/** A value the scrub cannot rewrite safely. Its message is fixed text. */
export class ScrubRefusal extends Error {}

/**
 * Stored instead of a legacy AWS block_reason whose display is the AWS
 * access-denied advice: it still renders as that advice (the "AccessDenied"
 * token), with no provider text.
 */
export const LEGACY_AWS_ACCESS_DENIED_BLOCK_REASON =
  "AccessDenied (provider text removed by the CORE #324 scrub; see the discovery logs).";

const AZURE_CANONICAL_ACCESS_DENIED = `access_denied: ${AZURE_BLOCK_REMEDIATION.access_denied}`;

/** Fixed block_reason values the scrub writes, other than canonical reasons. */
const FIXED_STORED_BLOCK_REASONS: ReadonlySet<string> = new Set([
  BLOCK_REASON_SEE_LOGS,
  LEGACY_AWS_ACCESS_DENIED_BLOCK_REASON,
  AWS_SANITIZED_DOWNSTREAM_ERROR,
]);

/** Displayed advice → the fixed value stored for it. */
const STORED_FOR_ADVICE: ReadonlyMap<string, string> = new Map([
  [BLOCK_REASON_SEE_LOGS, BLOCK_REASON_SEE_LOGS],
  [AZURE_ACCESS_DENIED_ADVICE, AZURE_CANONICAL_ACCESS_DENIED],
  [AWS_ACCESS_DENIED_ADVICE, LEGACY_AWS_ACCESS_DENIED_BLOCK_REASON],
]);

/** The topology lists whose entries carry a block_reason. */
const BLOCK_REASON_LISTS = ["subscriptions", "regions"] as const;

/** The fixed value that renders as `shown`, or undefined if none does. */
function storedBlockReasonFor(shown: string): string | undefined {
  const fixed = STORED_FOR_ADVICE.get(shown);
  if (fixed !== undefined) return fixed;
  if (shown.startsWith(`${AWS_SANITIZED_DOWNSTREAM_ERROR} `)) return AWS_SANITIZED_DOWNSTREAM_ERROR;
  return isCanonicalBlockReason(shown) ? shown : undefined;
}

function rendersAlike(a: string, b: string, cloud: ApplianceCloud): boolean {
  return summarizeBlockReason(a, cloud) === summarizeBlockReason(b, cloud) && blockedBannerAdvice([a]) === blockedBannerAdvice([b]);
}

/**
 * A topology block_reason with no provider text, rendered exactly as `reason`
 * is today. Returns `reason` itself when it is already fixed text.
 */
export function scrubbedBlockReason(reason: unknown, cloud: ApplianceCloud): unknown {
  if (typeof reason !== "string" || !reason.trim()) return reason;
  if (FIXED_STORED_BLOCK_REASONS.has(reason) || isCanonicalBlockReason(reason)) return reason;
  const next = storedBlockReasonFor(summarizeBlockReason(reason, cloud));
  if (next === undefined || !rendersAlike(next, reason, cloud)) {
    throw new ScrubRefusal("block_reason has no display-preserving fixed form");
  }
  return next;
}

// JSON.parse cannot carry an integer beyond 2^53 exactly; such a topology is
// refused rather than rewritten with a changed number.
function refuseInexactIntegers(_key: string, value: unknown, ...rest: unknown[]): unknown {
  const source = (rest[0] as { source?: unknown } | undefined)?.source;
  const inexact = typeof value === "number" && !Number.isSafeInteger(value) && /^-?\d+$/.test(String(source));
  if (inexact) throw new ScrubRefusal("topologyJson holds an integer JSON.parse cannot keep exact");
  return value;
}

function parseTopology(text: string): unknown {
  try {
    return JSON.parse(text, refuseInexactIntegers);
  } catch (error) {
    // V8's own message quotes the text it failed on; it is never reported.
    if (error instanceof ScrubRefusal) throw error;
    throw new ScrubRefusal("topologyJson is not valid JSON");
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

/** Scrubs each entry's block_reason in place; true if any changed. */
function scrubBlockReasons(list: unknown, cloud: ApplianceCloud): boolean {
  if (!Array.isArray(list)) return false;
  let changed = false;
  for (const entry of list.filter((item) => isRecord(item) && "block_reason" in item) as Record<string, unknown>[]) {
    const next = scrubbedBlockReason(entry.block_reason, cloud);
    changed = changed || next !== entry.block_reason;
    entry.block_reason = next;
  }
  return changed;
}

/** A stored topologyJson with every block_reason scrubbed; `text` itself when none changes. */
export function scrubbedTopologyJson(text: string, cloud: ApplianceCloud): string {
  const parsed = parseTopology(text);
  if (!isRecord(parsed)) return text;
  const changed = BLOCK_REASON_LISTS.map((name) => scrubBlockReasons(parsed[name], cloud));
  return changed.includes(true) ? JSON.stringify(parsed) : text;
}

export type JobColumn = "errorMessage" | "progressLog" | "topologyJson";

/** A DiscoveryJob column's stored value, scrubbed. */
export function scrubbedJobColumn(column: JobColumn, value: string, cloud: ApplianceCloud): string {
  if (column === "errorMessage") return displaySafeJobError(value, cloud) ?? value;
  if (column === "progressLog") return displaySafeProgressLog(value) ?? value;
  return scrubbedTopologyJson(value, cloud);
}

const SUB_ID_IN_DESCRIPTION = new RegExp(
  `^(?:${[BLOCKED_FINDING_DESCRIPTION, BLOCKED_FINDING_LEGACY_DESCRIPTION]
    .map((template) => escapeRegExp(template.split("{sub_id}")[0]))
    .join("|")})([\\w.-]+)\\. Reason`,
);

function fill(template: string, fields: Record<string, string>): string {
  return Object.entries(fields).reduce((text, [name, value]) => text.split(`{${name}}`).join(value), template);
}

/** What apps/cna-api writes for `subId` and the stored description's category. */
function currentBlockedDescription(subId: string, description: string): string {
  const category = blockedFindingCategory(description);
  const cause = category && Object.hasOwn(BLOCKED_FINDING_CAUSES, category) ? BLOCKED_FINDING_CAUSES[category] : undefined;
  if (category && cause) return fill(BLOCKED_FINDING_DESCRIPTION, { sub_id: subId, category, cause });
  return fill(BLOCKED_FINDING_LEGACY_DESCRIPTION, { sub_id: subId, reason: BLOCKED_FINDING_UNKNOWN_REASON });
}

/**
 * A blocked-subscription finding description as apps/cna-api writes it today,
 * keeping only the subscription id ("unknown" when it cannot be read, as the
 * writer does) and the reason category. Others are returned unchanged.
 */
export function scrubbedFindingDescription(title: string, description: string): string {
  if (!title.startsWith(DISCOVERY_BLOCKED_TITLE_PREFIX) || isCurrentBlockedFindingDescription(description)) {
    return description;
  }
  const subId = SUB_ID_IN_DESCRIPTION.exec(description)?.[1] ?? "unknown";
  const next = currentBlockedDescription(subId, description);
  if (!isCurrentBlockedFindingDescription(next) || displaySafeFindingDescription(title, next) !== next) {
    throw new ScrubRefusal("finding description has no current fixed form");
  }
  return next;
}
