import type { ApplianceCloud } from "./ai-engine-rules";
import {
  BLOCKED_FINDING_CAUSES,
  BLOCKED_FINDING_DESCRIPTION,
  BLOCKED_FINDING_LEGACY_DESCRIPTION,
  BLOCKED_FINDING_UNKNOWN_REASON,
  DISCOVERY_BLOCKED_TITLE_PREFIX,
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
  BLOCK_REASON_SEE_LOGS,
  blockReasonCategory,
  isCanonicalBlockReason,
  rebuiltBlockReason,
  summarizeBlockReason,
} from "./summarize-error";

/**
 * The stored-value rewrites of the legacy provider text scrub (CORE #324 item
 * 3; the database pass is lib/legacy-provider-text-scrub.ts). None of them
 * copies stored free text:
 *   - errorMessage and progressLog become what the display layer shows today
 *     (displaySafeJobError / displaySafeProgressLog), required to be shown
 *     unchanged in turn;
 *   - a block_reason becomes a fixed value with the same category (or none)
 *     that summarizeBlockReason renders as the same advice, checked before it
 *     is returned;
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
 * Stored instead of an uncategorised legacy block_reason whose display is the
 * AWS / Azure access-denied advice. Each still renders as that advice (the
 * "AccessDenied" / "AuthorizationFailed" token) and, like the legacy value,
 * carries no category, so the inventory banner's precedence across
 * subscriptions is unchanged.
 */
export const LEGACY_AWS_ACCESS_DENIED_BLOCK_REASON =
  "AccessDenied (provider text removed by the CORE #324 scrub; see the discovery logs).";
export const LEGACY_AZURE_ACCESS_DENIED_BLOCK_REASON =
  "AuthorizationFailed (provider text removed by the CORE #324 scrub; see the discovery logs).";

/** Fixed block_reason values the scrub writes, other than canonical reasons. */
const FIXED_STORED_BLOCK_REASONS: ReadonlySet<string> = new Set([
  BLOCK_REASON_SEE_LOGS,
  LEGACY_AWS_ACCESS_DENIED_BLOCK_REASON,
  LEGACY_AZURE_ACCESS_DENIED_BLOCK_REASON,
  AWS_SANITIZED_DOWNSTREAM_ERROR,
]);

/** Displayed advice for an uncategorised reason → the uncategorised fixed value stored for it. */
const UNCATEGORISED_FOR_ADVICE: ReadonlyMap<string, string> = new Map([
  [BLOCK_REASON_SEE_LOGS, BLOCK_REASON_SEE_LOGS],
  [AZURE_ACCESS_DENIED_ADVICE, LEGACY_AZURE_ACCESS_DENIED_BLOCK_REASON],
  [AWS_ACCESS_DENIED_ADVICE, LEGACY_AWS_ACCESS_DENIED_BLOCK_REASON],
]);

/** The topology lists whose entries carry a block_reason. */
const BLOCK_REASON_LISTS = ["subscriptions", "regions"] as const;

function isStoredFixed(reason: string): boolean {
  return FIXED_STORED_BLOCK_REASONS.has(reason) || isCanonicalBlockReason(reason);
}

/** The fixed value proposed for `reason`: same category (or none), same advice. */
function candidateBlockReason(reason: string, cloud: ApplianceCloud): string | undefined {
  const category = blockReasonCategory(reason);
  if (category) {
    const firstLine = reason.split("\n")[0].trim();
    return isCanonicalBlockReason(firstLine) ? firstLine : rebuiltBlockReason(category, cloud);
  }
  const shown = summarizeBlockReason(reason, cloud);
  if (shown.startsWith(`${AWS_SANITIZED_DOWNSTREAM_ERROR} `)) return AWS_SANITIZED_DOWNSTREAM_ERROR;
  return UNCATEGORISED_FOR_ADVICE.get(shown);
}

/**
 * A topology block_reason with no provider text. It keeps the legacy value's
 * category (or lack of one), which is all the inventory banner and the API's
 * blocked findings read, and renders as the same advice; checked before it is
 * returned. Returns `reason` itself when it is already fixed text.
 */
export function scrubbedBlockReason(reason: unknown, cloud: ApplianceCloud): unknown {
  if (typeof reason !== "string" || !reason.trim() || isStoredFixed(reason)) return reason;
  const next = candidateBlockReason(reason, cloud);
  const preserved =
    next !== undefined &&
    isStoredFixed(next) &&
    blockReasonCategory(next) === blockReasonCategory(reason) &&
    summarizeBlockReason(next, cloud) === summarizeBlockReason(reason, cloud);
  if (!preserved) throw new ScrubRefusal("block_reason has no display-preserving fixed form");
  return next;
}

// A number JSON.parse cannot keep exact (an integer beyond 2^53 in any source
// form, or one that overflows to Infinity) would be rewritten changed, so such
// a topology is refused instead.
function refuseInexactNumbers(_key: string, value: unknown): unknown {
  const inexact =
    typeof value === "number" && (!Number.isFinite(value) || (Number.isInteger(value) && !Number.isSafeInteger(value)));
  if (inexact) throw new ScrubRefusal("topologyJson holds a number JSON.parse cannot keep exact");
  return value;
}

function parseTopology(text: string): unknown {
  try {
    return JSON.parse(text, refuseInexactNumbers);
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

type DisplayedColumn = Exclude<JobColumn, "topologyJson">;

const DISPLAY: Record<DisplayedColumn, (value: string, cloud: ApplianceCloud) => string> = {
  errorMessage: (value, cloud) => displaySafeJobError(value, cloud) ?? value,
  progressLog: (value) => displaySafeProgressLog(value) ?? value,
};

/**
 * What the page shows for `value`, provided the page shows that unchanged in
 * turn (so the scrub is idempotent and the stored value is final). The one
 * exception: displaySafeJobError expands the sanitized AWS downstream message
 * with advice that is not itself an allowed message, so the message today's
 * API writes is stored instead; the page then shows it without the advice.
 */
function displayFixedPoint(column: DisplayedColumn, value: string, cloud: ApplianceCloud): string {
  const show = DISPLAY[column];
  const shown = show(value, cloud);
  if (show(shown, cloud) === shown) return shown;
  if (column === "errorMessage" && shown.startsWith(`${AWS_SANITIZED_DOWNSTREAM_ERROR} `)) {
    return AWS_SANITIZED_DOWNSTREAM_ERROR;
  }
  throw new ScrubRefusal(`${column} has no display-stable fixed form`);
}

/** A DiscoveryJob column's stored value, scrubbed. */
export function scrubbedJobColumn(column: JobColumn, value: string, cloud: ApplianceCloud): string {
  return column === "topologyJson" ? scrubbedTopologyJson(value, cloud) : displayFixedPoint(column, value, cloud);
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
