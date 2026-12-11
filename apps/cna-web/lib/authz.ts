import type { UserRole } from "@prisma/client";

// CORE ARCH-04: the single declaration of what each role may do.
//
// Before this module the four roles in `UserRole` were decorative outside the
// three hand-written platform-ADMIN checks (admin AI engine, admin updates,
// engagement teardown): every other server action and route handler authorised
// on "a membership row exists", so a read-only CLIENT who was a member of an
// engagement could add cloud credentials, start discovery, generate and publish
// deliverables and read unpublished work.
//
// Rules this file exists to keep:
//   * No call site hardcodes a role literal. Call sites name a *capability*;
//     this table is the only place roles appear.
//   * Default deny. `POLICY` is typed `Record<Capability, …>`, so adding a
//     capability without granting it to anyone is a type error, and an
//     unrecognised role matches no grant and is refused.
//
// Roles are held per engagement (`EngagementMember.role`); `User.role` is the
// platform role and only ever elevates (see `effectiveEngagementRole`).

export const CAPABILITIES = [
  /** View the engagement and its published deliverables. Every member holds this. */
  "engagement:read",
  /** Read work in progress: unpublished deliverables, discovery job status, raw CSV exports, the AI copilot. */
  "engagement:readInternal",
  /** Add, update or delete cloud credentials. */
  "credential:manage",
  /** Start discovery jobs. */
  "discovery:run",
  /** Run AI analysis and compliance checks. */
  "analysis:run",
  /** Upload or delete engagement documents. */
  "document:manage",
  /** Edit, upload or generate topology diagrams. */
  "diagram:edit",
  /** Generate or delete deliverables. */
  "deliverable:generate",
  /** Publish a deliverable or a client portal, or remove a published one. */
  "deliverable:publish",
  /** Tear down an entire engagement and its storage. */
  "engagement:delete",
  /**
   * Start a new engagement. Unlike the others this is a *platform* capability:
   * there is no engagement to be a member of yet, so it is resolved against
   * `User.role` alone. Without it a read-only CLIENT could create an engagement,
   * take the ADMIN membership `createEngagement` grants its creator, and so hold
   * every capability inside it.
   */
  "engagement:create",
] as const;

export type Capability = (typeof CAPABILITIES)[number];

// The authorization model. Read down a column to see what a role may do.
//
// CLIENT   — read-only, limited to the engagement and its *published* deliverables.
// ANALYST  — the authoring role: credentials, discovery, analysis, documents,
//            diagrams and deliverable generation.
// REVIEWER — everything ANALYST may do, plus publishing. See the note below.
// ADMIN    — everything, including destructive teardown.
//
// REVIEWER is a superset of ANALYST rather than a publish-only role. The schema
// comments describe the two as separate duties ("run discovery / run analysis"
// against "approve findings and publish deliverables"), but `EngagementStatus`
// runs DRAFT → DISCOVERY → ANALYSIS → REVIEW → DELIVERED, so a REVIEWER acts at
// the *end* of that pipeline: rejecting a deliverable and asking for it to be
// regenerated is the normal outcome of a review, and a reviewer who cannot
// regenerate or re-run analysis cannot act on their own findings. Granting
// REVIEWER strictly fewer authoring rights than ANALYST would make the REVIEW
// stage unworkable, so REVIEWER extends ANALYST instead of replacing it.
const POLICY: Record<Capability, readonly UserRole[]> = {
  "engagement:read": ["CLIENT", "ANALYST", "REVIEWER", "ADMIN"],
  "engagement:readInternal": ["ANALYST", "REVIEWER", "ADMIN"],
  "credential:manage": ["ANALYST", "REVIEWER", "ADMIN"],
  "discovery:run": ["ANALYST", "REVIEWER", "ADMIN"],
  "analysis:run": ["ANALYST", "REVIEWER", "ADMIN"],
  "document:manage": ["ANALYST", "REVIEWER", "ADMIN"],
  "diagram:edit": ["ANALYST", "REVIEWER", "ADMIN"],
  "deliverable:generate": ["ANALYST", "REVIEWER", "ADMIN"],
  "deliverable:publish": ["REVIEWER", "ADMIN"],
  "engagement:delete": ["ADMIN"],
  "engagement:create": ["ANALYST", "REVIEWER", "ADMIN"],
};

/**
 * Does `role` hold `capability`?
 *
 * Fails closed: a role this build does not know about (stale session, hand-edited
 * database row, a value added to the enum without a policy decision) matches no
 * grant and is refused.
 */
export function roleCan(role: UserRole | null | undefined, capability: Capability): boolean {
  if (!role) return false;
  return POLICY[capability].includes(role);
}

/**
 * The role a user acts with inside one engagement.
 *
 * The engagement membership role decides, except that a platform ADMIN acts as
 * ADMIN everywhere — the same elevation `deleteEngagement` has always applied.
 * A platform role of anything else never widens or narrows the membership role.
 */
export function effectiveEngagementRole(
  platformRole: UserRole | null | undefined,
  membershipRole: UserRole | null | undefined,
): UserRole | null {
  if (platformRole === "ADMIN") return "ADMIN";
  return membershipRole ?? null;
}

/** Every role holding `capability`. Exported so tests can assert the table directly. */
export function rolesWith(capability: Capability): readonly UserRole[] {
  return POLICY[capability];
}
