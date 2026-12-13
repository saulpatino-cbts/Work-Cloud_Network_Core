/**
 * The audit trail (DATA-009 / CORE T-708).
 *
 * WHY THIS MODULE EXISTS
 * ----------------------
 * Until now the appliance kept no record of who performed an administrative or
 * destructive action. Deleting an engagement removes the engagement row and,
 * by cascade, every credential, finding, document and deliverable under it;
 * the only trace was a `console.error` line emitted when a blob delete
 * happened to fail. Changing a cloud credential or saving a BYO AI provider
 * key left nothing at all. An operator asking "who did this, and when" after
 * an incident had no answer, and a customer asking the same question had no
 * answer either.
 *
 * `recordAuditEvent` is the one way a row reaches the `AuditEvent` table.
 *
 * WHAT IT NEVER RECORDS
 * ---------------------
 * No secret value, ever. Not a service-principal secret, not an AWS secret
 * access key, not an Anthropic or OpenAI API key, not a token, not a password
 * hash. The trail records that a credential *changed* and which credential it
 * was, never any part of its value — not a prefix, not a length, not a hash.
 *
 * Two layers enforce that, and the static one is the control:
 *
 *   1. `lib/audit.guard.test.ts` scans the argument text of every
 *      `recordAuditEvent(` call in the shipped tree and fails the build if it
 *      mentions a secret-bearing identifier. Unlike the header allow-list in
 *      `lib/log-redaction.ts`, a static scan is *complete* here: metadata keys
 *      are authored in this repository, never supplied by a caller at runtime,
 *      so every possible key is visible to the scanner.
 *   2. {@link SECRET_KEY_PATTERN} drops any metadata key whose name looks like
 *      a secret at write time, and {@link MAX_METADATA_VALUE_LENGTH} bounds
 *      every value. This is a backstop for a key the scanner's vocabulary does
 *      not yet know, not the control.
 *
 * WHY IT NEVER THROWS
 * -------------------
 * An audit write must not be able to turn a working delete into a 500, and an
 * audit write that fails must not leave the caller believing a row was
 * recorded. `recordAuditEvent` therefore resolves to `true` when the row was
 * written and `false` when it was not, logs the failure, and never rejects.
 * Callers do not await a decision from it — the action's own outcome is what
 * the user sees.
 *
 * That is a deliberate trade: this is a best-effort trail, not a transactional
 * ledger. It is written outside the action's transaction, so a crash between
 * the mutation and the audit write loses the row. Making it transactional
 * would mean an audit-table outage blocking engagement deletion, which is the
 * worse failure for an appliance an operator cannot reach. A follow-on may
 * revisit this if the trail ever needs to be evidential.
 */

import { prisma } from "@/lib/prisma";

/**
 * Every action the trail knows how to record.
 *
 * Closed on purpose: a string union, not a free `string`. A new auditable
 * action is a visible edit here, which is where the question "should this one
 * be audited?" gets asked. The ids are stable machine identifiers stored in
 * the `action` column — renaming one breaks queries over historical rows, so
 * add rather than rename.
 */
export const AUDIT_ACTIONS = [
  /** An engagement and everything cascading from it was torn down. */
  "engagement.delete",
  /** A cloud credential row was created or overwritten (upsert). */
  "credential.save",
  /** A cloud credential row, and the findings tied to it, were removed. */
  "credential.delete",
  /** The platform-wide active AI engine was switched. */
  "ai.engine.change",
  /** A BYO AI provider API key was saved or replaced. */
  "ai.byo-key.save",
  /** A BYO AI provider API key was removed. */
  "ai.byo-key.clear",
] as const;

export type AuditAction = (typeof AUDIT_ACTIONS)[number];

/** Whether the audited attempt did what it set out to do. */
export type AuditOutcome = "success" | "failure";

/** What `metadata` may hold: scalars only, so nothing nests out of sight. */
export type AuditMetadataValue = string | number | boolean | null;

/**
 * Longest metadata value written. Bounds table growth without changing which
 * keys are recorded. Declared here, never inlined at a call site.
 */
export const MAX_METADATA_VALUE_LENGTH = 512;

/** Appended to a value this module shortened, so a truncation is visible. */
export const TRUNCATION_MARKER = "…[truncated]";

/**
 * Metadata keys that are dropped whatever the caller passes, matched
 * case-insensitively against the key name. The backstop described in the
 * module header — the call-site scanner is the control.
 *
 * Matching is by NAME and never by value: a value-shaped heuristic would both
 * miss a short secret and mangle a legitimate identifier such as a role ARN.
 */
export const SECRET_KEY_PATTERN =
  /secret|password|passwd|token|apikey|api_key|credential|privatekey|private_key|passphrase|signature|sessionkey|session_key|clientsecret|accesskey|access_key/i;

/** What a dropped key is replaced by, so the omission is visible in the row. */
export const DROPPED_PLACEHOLDER = "[dropped: secret-named key]";

/** One auditable thing that happened. */
export interface AuditEventInput {
  /** What happened. */
  readonly action: AuditAction;
  /** Whether it succeeded. Defaults to `"success"`. */
  readonly outcome?: AuditOutcome;
  /** The acting `User.id`, when a session established one. */
  readonly actorId?: string | null;
  /** The acting user's email, captured now so the row survives the user row. */
  readonly actorEmail?: string | null;
  /** The role the action was taken with, platform or engagement. */
  readonly actorRole?: string | null;
  /** The engagement the action touched, when it was scoped to one. */
  readonly engagementId?: string | null;
  /** A coarse kind, e.g. `"Engagement"`, `"CloudCredential"`, `"AppSetting"`. */
  readonly targetType?: string | null;
  /** The target row's id. */
  readonly targetId?: string | null;
  /** A human label for the target, captured now because the row may go away. */
  readonly targetLabel?: string | null;
  /** Non-secret detail. See the module header. */
  readonly metadata?: Readonly<Record<string, AuditMetadataValue>>;
}

function boundValue(value: AuditMetadataValue): AuditMetadataValue {
  if (typeof value !== "string") return value;
  // Strip control characters for the same reason `lib/log-redaction.ts` does:
  // a value can reach an operator's terminal through `prisma studio` or a
  // JSON dump, and a newline there forges a line.
  const safe = value.replace(/[\u0000-\u001f\u007f]/g, " ");
  return safe.length <= MAX_METADATA_VALUE_LENGTH
    ? safe
    : safe.slice(0, MAX_METADATA_VALUE_LENGTH) + TRUNCATION_MARKER;
}

/**
 * Applies the metadata contract: secret-named keys out, values bounded.
 *
 * Exported for its own test. Callers use {@link recordAuditEvent}.
 */
export function sanitizeAuditMetadata(
  metadata: Readonly<Record<string, AuditMetadataValue>> | undefined,
): Record<string, AuditMetadataValue> | undefined {
  if (!metadata) return undefined;
  const out: Record<string, AuditMetadataValue> = {};
  for (const [key, value] of Object.entries(metadata)) {
    out[key] = SECRET_KEY_PATTERN.test(key) ? DROPPED_PLACEHOLDER : boundValue(value);
  }
  return out;
}

/**
 * Append one row to the audit trail.
 *
 * Resolves `true` when the row was written and `false` when it was not. Never
 * rejects — see the module header for why an audit failure must not become the
 * caller's failure.
 */
export async function recordAuditEvent(event: AuditEventInput): Promise<boolean> {
  try {
    await prisma.auditEvent.create({
      data: {
        action: event.action,
        outcome: event.outcome ?? "success",
        actorId: event.actorId ?? null,
        actorEmail: event.actorEmail ?? null,
        actorRole: event.actorRole ?? null,
        engagementId: event.engagementId ?? null,
        targetType: event.targetType ?? null,
        targetId: event.targetId ?? null,
        targetLabel: event.targetLabel ?? null,
        metadata: sanitizeAuditMetadata(event.metadata),
      },
    });
    return true;
  } catch (error) {
    // The action itself already succeeded or failed on its own terms; losing
    // the trail row must not change that. Log the action id only — `event`
    // could in principle carry caller-authored metadata.
    console.error(`[audit] failed to record "${event.action}":`, error);
    return false;
  }
}
