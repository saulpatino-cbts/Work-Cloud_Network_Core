import type { UserRole } from "@prisma/client";
import { notFound } from "next/navigation";

import { auth } from "@/lib/auth";
import { prisma } from "@/lib/prisma";
import { type Capability, effectiveEngagementRole, roleCan, rolesWith } from "@/lib/authz";

// CORE ARCH-04: the one place an engagement-scoped authorization decision is
// made. Server actions and route handlers call `authorizeEngagement` with the
// capability they need instead of re-implementing a membership lookup, so a new
// action cannot accidentally ship with a weaker check than its neighbours.

export type EngagementAuthz =
  // DATA-009: `email` rides along so an action can name the actor in the audit
  // trail without a second session lookup. It is captured into the row at
  // write time because the `User` row may later be gone.
  | { ok: true; userId: string; email: string | null; role: UserRole }
  | { ok: false; reason: "unauthenticated" | "forbidden" };

/** The signed-in user, or null. The platform role, not an engagement role. */
export type SessionUser = { id: string; email: string | null; platformRole: UserRole | null };

/**
 * Resolve the signed-in user once.
 *
 * Route handlers that must look a row up before they know which engagement to
 * authorize against call this first, so an anonymous request is refused before
 * it reaches the database, then pass the result into `authorizeEngagement` to
 * avoid a second session lookup.
 */
export async function requireSession(): Promise<SessionUser | null> {
  const session = await auth();
  if (!session?.user?.id) return null;
  return {
    id: session.user.id,
    email: session.user.email ?? null,
    platformRole: session.user.role ?? null,
  };
}

/**
 * Resolve whether the signed-in user may exercise `capability` on `engagementId`.
 *
 * Membership is still required exactly as before — a platform ADMIN who is not a
 * member of the engagement is refused here, which is the behaviour every
 * engagement page and action already had. The platform role only elevates the
 * role an existing member acts with.
 *
 * The result is a discriminated union, so `userId` and `role` are unreachable
 * until the caller has narrowed on `ok`.
 */
export async function authorizeEngagement(
  engagementId: string,
  capability: Capability,
  user?: SessionUser,
): Promise<EngagementAuthz> {
  const caller = user ?? (await requireSession());
  if (!caller) return { ok: false, reason: "unauthenticated" };

  const member = await prisma.engagementMember.findUnique({
    where: { engagementId_userId: { engagementId, userId: caller.id } },
  });
  if (!member) return { ok: false, reason: "forbidden" };

  const role = effectiveEngagementRole(caller.platformRole, member.role);
  if (!roleCan(role, capability)) return { ok: false, reason: "forbidden" };

  // `roleCan` already refused a null role, so this narrowing is total.
  return { ok: true, userId: caller.id, email: caller.email, role: role as UserRole };
}

/**
 * Does the caller hold `capability` on *any* engagement?
 *
 * For the few actions that take no engagement id — the credential test probes,
 * which are handed raw credentials and touch no engagement row. Without this
 * any signed-in user, including a read-only CLIENT and a brand-new account with
 * no membership at all, could use the appliance as an unmetered oracle for
 * validating stolen Azure or AWS credentials under the appliance's own egress
 * identity. Prefer `authorizeEngagement` wherever an engagement id exists.
 */
export async function authorizeAnyEngagement(capability: Capability): Promise<EngagementAuthz> {
  const caller = await requireSession();
  if (!caller) return { ok: false, reason: "unauthenticated" };

  if (caller.platformRole === "ADMIN") {
    return { ok: true, userId: caller.id, email: caller.email, role: "ADMIN" };
  }

  const member = await prisma.engagementMember.findFirst({
    where: { userId: caller.id, role: { in: [...rolesWith(capability)] } },
    select: { role: true },
  });
  if (!member) return { ok: false, reason: "forbidden" };

  return { ok: true, userId: caller.id, email: caller.email, role: member.role };
}

/**
 * Page-level gate for a server component.
 *
 * Renders the 404 page when the caller may not see the engagement at all and
 * when they may see it but lack `capability`, so a page a role cannot use is
 * indistinguishable from one that does not exist. The engagement pages have
 * always answered `notFound()` for a non-member; this keeps that behaviour and
 * adds the role to it.
 *
 * Returns the caller's effective role so a page can tailor what it renders.
 */
export async function requireEngagement(
  engagementId: string,
  capability: Capability,
): Promise<UserRole> {
  const gate = await authorizeEngagement(engagementId, capability);
  if (!gate.ok) notFound();
  return gate.role;
}

/**
 * The message an action returns for a refusal, matching the strings these
 * actions have always used so the UI copy does not change.
 */
export function denialMessage(result: { reason: "unauthenticated" | "forbidden" }): string {
  return result.reason === "unauthenticated" ? "Not authenticated." : "Access denied.";
}
