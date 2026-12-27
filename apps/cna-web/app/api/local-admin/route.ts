import { NextRequest, NextResponse } from "next/server";
import { randomBytes } from "crypto";
import { prisma } from "@/lib/prisma";
import { verifyLocalAdminPassword } from "@/lib/local-admin";
import {
  LOCAL_ADMIN_DISABLED_KEY,
  LOCAL_ADMIN_EMAIL,
  lockLocalAdminLifecycle,
} from "@/prisma/local-admin-lifecycle";
import { checkRateLimit, consumeRateLimitNotice, resetRateLimit } from "@/lib/rate-limit";
import {
  LOCAL_ADMIN_RATE_LIMIT_ACTION,
  parseTrustedEdgeCloud,
  rateLimitPlanFor,
  resolveTrustedClientIp,
} from "@/lib/trusted-client-ip";

// Break-glass local admin sign-in. Isolated from NextAuth entirely — creates
// a Session row and sets the same cookie Auth.js already reads, so auth()
// and every existing role check work unchanged. Deliberately NOT a NextAuth
// Credentials provider: combining Credentials with the PrismaAdapter forces
// the whole app onto JWT sessions, which would change session/revocation
// behavior for every Entra ID user too. This keeps blast radius to zero.
const SESSION_COOKIE_NAME =
  process.env.NODE_ENV === "production" ? "__Secure-authjs.session-token" : "authjs.session-token";
const SESSION_DURATION_MS = 4 * 60 * 60 * 1000; // 4h — shorter-lived than a normal SSO session

function createLocalAdminSession(password: string, sessionToken: string, expires: Date) {
  // Use the migrator's lock so a login either commits before revocation
  // (and is deleted by it) or sees the revoked state and creates no session.
  return prisma.$transaction(async (tx) => {
    await lockLocalAdminLifecycle(tx);
    const disabled = await tx.appSetting.findUnique({
      where: { key: LOCAL_ADMIN_DISABLED_KEY },
      select: { key: true },
    });
    if (disabled) return null;
    const user = await tx.user.findFirst({
      where: { email: LOCAL_ADMIN_EMAIL, isLocalAdmin: true, role: "ADMIN", accounts: { none: {} } },
      select: { id: true, passwordHash: true },
    });
    if (!user?.passwordHash || !verifyLocalAdminPassword(password, user.passwordHash)) return null;

    await tx.session.create({ data: { sessionToken, userId: user.id, expires } });
    return user.id;
  }, { isolationLevel: "ReadCommitted" });
}

export async function POST(req: NextRequest) {
  // Key the limiter on the address this appliance's own edge derived from the
  // TCP connection, chosen per CNA_APPLIANCE_CLOUD — Front Door's
  // X-Azure-SocketIP on Azure, the CloudFront-appended element of
  // X-Forwarded-For on AWS. A caller the edge did not vouch for falls into one
  // deliberately tight shared bucket rather than getting a per-request free
  // pass. The header table, both budgets, and why an edge-set header can be
  // trusted at all (and why X-Azure-ClientIP cannot) live in
  // lib/trusted-client-ip.ts.
  const cloud = parseTrustedEdgeCloud(process.env.CNA_APPLIANCE_CLOUD);
  const plan = rateLimitPlanFor(resolveTrustedClientIp(req.headers, cloud));
  // `client` is the caller's address (IPv6 reduced to its /64) only when the
  // edge vouched for it; otherwise it is the shared constant. Logged at warn
  // on the two security paths below because a break-glass login must be
  // attributable in an incident. Both are bounded by the limiter — at most
  // `plan.policy.attempts` lines per key per window — and go to the container
  // log the appliance already collects, so no new store is created.
  const client = plan.key;

  const allowed = await checkRateLimit(
    plan.key,
    LOCAL_ADMIN_RATE_LIMIT_ACTION,
    plan.policy.attempts,
    plan.policy.windowMs,
    { reserved: plan.reserved }
  );
  if (!allowed) {
    // Logged once per key per window, on the transition into the limited
    // state. One line per *blocked request* would be unbounded log volume an
    // attacker controls at no cost (and ingestion is billed per GB), but
    // logging nothing would make the attack silent from the moment it starts
    // working, since the failed-login lines below stop once the key is
    // limited.
    if (
      await consumeRateLimitNotice(
        plan.key,
        LOCAL_ADMIN_RATE_LIMIT_ACTION,
        plan.policy.windowMs
      )
    ) {
      console.warn("[local-admin] rate limit reached", {
        client,
        trustedEdge: plan.trusted,
        timestamp: new Date().toISOString(),
      });
    }
    return NextResponse.json({ error: "Too many attempts" }, { status: 429 });
  }

  if (cloud === null) {
    // Not a request problem: the appliance is misconfigured and every caller
    // now shares the emergency budget. Logged after the limiter so the volume
    // is bounded, but loudly, so it is not first discovered as a mysterious
    // 429 during an incident.
    console.error("[local-admin] CNA_APPLIANCE_CLOUD does not name a known cloud", {
      timestamp: new Date().toISOString(),
    });
  }

  const body = await req.json().catch(() => null);
  const password = typeof body?.password === "string" ? body.password : "";

  const sessionToken = randomBytes(32).toString("hex");
  const expires = new Date(Date.now() + SESSION_DURATION_MS);
  const userId = password ? await createLocalAdminSession(password, sessionToken, expires) : null;
  // Generic failure for both "no local admin configured" and "wrong password" —
  // never reveal which one, to avoid leaking whether the feature is even enabled.
  if (!userId) {
    console.warn("[local-admin] failed login attempt", {
      client,
      trustedEdge: plan.trusted,
      timestamp: new Date().toISOString(),
    });
    return NextResponse.json({ error: "Invalid password" }, { status: 401 });
  }

  // Authentication succeeded: give the budget back, so the attempts a real
  // operator spent getting here — including a typo — do not keep eating the
  // emergency allowance. This runs only after the password was verified.
  await resetRateLimit(plan.key, LOCAL_ADMIN_RATE_LIMIT_ACTION);

  console.warn("[local-admin] successful login — break-glass account in use", {
    client,
    trustedEdge: plan.trusted,
    userId,
    timestamp: new Date().toISOString(),
  });

  const response = NextResponse.json({ ok: true });
  response.cookies.set(SESSION_COOKIE_NAME, sessionToken, {
    httpOnly: true,
    sameSite: "lax",
    secure: process.env.NODE_ENV === "production",
    path: "/",
    expires,
  });

  return response;
}
