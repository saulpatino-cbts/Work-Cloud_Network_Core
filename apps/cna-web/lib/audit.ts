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
 * Two CO-EQUAL layers enforce that. Neither is sufficient alone, and this is
 * stated carefully because an earlier draft of this comment overclaimed:
 *
 *   1. `lib/audit.guard.test.ts` blanks string and template literals, then
 *      fails the build if the argument text of a direct `recordAuditEvent(`
 *      call names an identifier that holds a plaintext secret. It is a BLUNT
 *      LEXICAL SCAN OVER DIRECT CALL SITES, not a complete analysis: a
 *      metadata object built on a previous line and passed by name, an aliased
 *      import, or a helper that forwards an `AuditEventInput` all pass it
 *      unseen. It catches the shape a careless edit actually takes.
 *   2. {@link SECRET_KEY_PATTERN} drops any metadata key whose name looks like
 *      a secret at write time; anything that is not a scalar is dropped whole
 *      rather than serialised, because a nested object can hide a secret under
 *      an innocent key and TypeScript's `AuditMetadataValue` is a compile-time
 *      constraint only. This is what holds when layer 1 cannot see the value.
 *
 * Every field, not only metadata, is length-bounded and control-stripped —
 * `targetLabel` carries a user-chosen credential label and `engagementId`
 * comes straight off a form, so an unbounded write would let any signed-in
 * caller grow this table without limit.
 *
 * WHY IT NEVER THROWS
 * -------------------
 * An audit write must not be able to turn a working delete into a 500, and an
 * audit write that fails must not leave the caller believing a row was
 * recorded. `recordAuditEvent` therefore resolves to `true` when the row was
 * written and `false` when it was not, logs the failure, and never rejects.
 * Callers await it — an unawaited promise is only as durable as the container
 * happens to be — but none branches on the result: the action's own outcome is
 * what the user sees.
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
  /**
   * A client delivery portal link was issued (board CORE #260). The link is a
   * bearer credential that may live 30 days, so who created it and when is
   * part of the trail.
   */
  "portal.access.issue",
  /** A client delivery portal link was withdrawn before its expiry. */
  "portal.access.revoke",
  /**
   * A portal link was presented at the appliance — the access record for an
   * external, unauthenticated caller. `outcome` is `failure` when the link was
   * refused, and `metadata.reason` says why. There is no actor: whoever holds
   * the link is the actor, and the appliance knows nothing else about them.
   */
  "portal.access.use",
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

/**
 * Longest value written to a named column (`actorEmail`, `targetLabel`,
 * `engagementId`, …). Shorter than the metadata bound because every one of
 * these is an identifier, an address or a label, and several arrive straight
 * from a form field under the caller's control.
 */
export const MAX_FIELD_VALUE_LENGTH = 256;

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

/** What a value of an unexpected runtime type is replaced by. */
export const NON_SCALAR_PLACEHOLDER = "[dropped: non-scalar value]";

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

/**
 * Strips control characters and bounds a string to `limit` CODE POINTS.
 *
 * Control characters go for the same reason `lib/log-redaction.ts` strips
 * them: a value reaches an operator through `prisma studio` or a JSON dump,
 * and a newline there forges a line.
 *
 * The bound counts code points, not UTF-16 units, deliberately. Slicing by
 * unit can split a surrogate pair, and Postgres rejects an unpaired surrogate
 * in `jsonb` — the row would be refused, `recordAuditEvent` would swallow the
 * error, and the trail would lose an event for no reason but an emoji landing
 * on the boundary.
 */
function boundString(value: string, limit: number): string {
  const safe = value.replace(/[\u0000-\u001f\u007f]/g, " ");
  const points = Array.from(safe);
  return points.length <= limit ? safe : points.slice(0, limit).join("") + TRUNCATION_MARKER;
}

/** Bounds one named column's value. `null` and `undefined` pass through. */
function boundField(value: string | null | undefined): string | null {
  return typeof value === "string" ? boundString(value, MAX_FIELD_VALUE_LENGTH) : null;
}

function boundValue(value: AuditMetadataValue): AuditMetadataValue {
  if (typeof value === "string") return boundString(value, MAX_METADATA_VALUE_LENGTH);
  // `AuditMetadataValue` is erased at runtime, so an `unknown` flowing in from
  // a parsed response could be an object whose nested keys this module never
  // tests. Drop it whole rather than store a structure nobody vetted.
  if (typeof value === "number" || typeof value === "boolean" || value === null) return value;
  return NON_SCALAR_PLACEHOLDER;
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
        actorId: boundField(event.actorId),
        actorEmail: boundField(event.actorEmail),
        actorRole: boundField(event.actorRole),
        engagementId: boundField(event.engagementId),
        targetType: boundField(event.targetType),
        targetId: boundField(event.targetId),
        targetLabel: boundField(event.targetLabel),
        metadata: sanitizeAuditMetadata(event.metadata),
      },
    });
    return true;
  } catch (error) {
    // The action itself already succeeded or failed on its own terms; losing
    // the trail row must not change that.
    //
    // Log the action id and a bounded error NAME, never the error object: a
    // Prisma validation error renders the offending `data` into its message,
    // which would put `actorEmail` and every metadata value on stdout — the
    // opposite of what this module is for.
    const name = error instanceof Error ? error.name : "unknown error";
    console.error(`[audit] failed to record "${event.action}": ${name}`);
    return false;
  }
}
