import NextAuth from "next-auth";
import type { Adapter, AdapterAccount } from "next-auth/adapters";
import MicrosoftEntraID from "next-auth/providers/microsoft-entra-id";
import { PrismaAdapter } from "@auth/prisma-adapter";
import { prisma } from "@/lib/prisma";
import { UserRole } from "@prisma/client";
import type { User } from "@prisma/client";
import {
  LOCAL_ADMIN_DISABLED_KEY,
  LOCAL_ADMIN_EMAIL,
  lockLocalAdminLifecycle,
} from "@/prisma/local-admin-lifecycle";

/**
 * The OAuth token fields this application refuses to store (DATA-009 /
 * CORE T-708). Declared once, consumed by {@link tokenlessPrismaAdapter} and
 * asserted against the Prisma schema by `prisma/schema.guard.test.ts`.
 */
export const UNSTORED_ACCOUNT_TOKEN_FIELDS = [
  "refresh_token",
  "access_token",
  "id_token",
] as const;

async function getSessionAndUser(sessionToken: string) {
  const where = { sessionToken };
  const include = { user: true } as const;
  const row = await prisma.session.findUnique({ where, include });
  if (!row) return null;
  if (!row.user.isLocalAdmin) {
    const { user, ...session } = row;
    return { user, session };
  }

  // Re-read the local session under the same lock as revoke/re-enable;
  // never accept a stale read taken before deletion, even after re-enable.
  return prisma.$transaction(async (tx) => {
    await lockLocalAdminLifecycle(tx);
    const disabled = await tx.appSetting.findUnique({
      where: { key: LOCAL_ADMIN_DISABLED_KEY },
      select: { key: true },
    });
    if (disabled) return null;
    const active = await tx.session.findUnique({
      where: {
        ...where,
        user: {
          email: LOCAL_ADMIN_EMAIL,
          isLocalAdmin: true,
          role: "ADMIN",
          passwordHash: { not: null },
          accounts: { none: {} },
        },
      },
      include,
    });
    if (!active) return null;
    const { user, ...session } = active;
    const { passwordHash, ...identity } = user;
    return passwordHash ? { user: identity, session } : null;
  }, { isolationLevel: "ReadCommitted" });
}

/**
 * `PrismaAdapter`, with the OAuth bearer tokens stripped before they are
 * written.
 *
 * Auth.js calls `linkAccount({ ...account, userId })` with everything the
 * provider's token endpoint returned, and `@auth/prisma-adapter` 2.11 passes
 * that object straight to `prisma.account.create({ data })`. The `Account`
 * model no longer has `refresh_token`, `access_token` or `id_token` columns —
 * this application never calls Entra ID on the user's behalf, so those
 * credentials sat at rest in plaintext and were never read — and Prisma
 * rejects an unknown argument rather than ignoring it. Without this wrapper
 * the first sign-in after the migration fails with
 * `Unknown argument 'refresh_token'`.
 *
 * Stripping here rather than in the schema keeps the control in one readable
 * place: the fields are named once, above, and the guard test asserts both
 * that they are absent from the schema and that this wrapper is in use.
 *
 * Exported so `prisma/schema.guard.test.ts` can exercise `linkAccount` with a
 * provider's full token set and assert on what actually reaches Prisma — a
 * behavioural check, where asserting the field names appear in this file is
 * only a text match.
 */
export function tokenlessPrismaAdapter(): Adapter {
  const adapter = PrismaAdapter(prisma);
  // Throw rather than return null for a local identity: OAuth must stop, not
  // fall back to another account lookup or attempt automatic provisioning.
  function onlyOAuthUser(user: User | null) {
    if (user?.isLocalAdmin) throw new Error("Local admin cannot use OAuth.");
    return user;
  }
  async function requireOAuthUser(id: string) {
    const user = await prisma.user.findUnique({ where: { id }, select: { isLocalAdmin: true } });
    if (!user || user.isLocalAdmin) throw new Error("Invalid OAuth account owner.");
  }

  return {
    ...adapter,
    async getUserByAccount(provider_providerAccountId) {
      const account = await prisma.account.findUnique({
        where: { provider_providerAccountId },
        include: { user: true },
      });
      return onlyOAuthUser(account?.user ?? null);
    },
    async getUserByEmail(email) {
      return onlyOAuthUser(await prisma.user.findUnique({ where: { email } }));
    },
    async linkAccount(account) {
      await requireOAuthUser(account.userId);
      const stripped: Record<string, unknown> = { ...account };
      for (const field of UNSTORED_ACCOUNT_TOKEN_FIELDS) delete stripped[field];

      return (await adapter.linkAccount!(stripped as AdapterAccount)) ?? null;
    },
    async createSession(data) {
      // Auth.js mints OAuth sessions here; the local password route writes
      // its own session after checking the credential under the lifecycle lock.
      await requireOAuthUser(data.userId);
      return adapter.createSession!(data);
    },
    getSessionAndUser,
  };
}

export const { handlers, auth, signIn, signOut } = NextAuth({
  // Required when running behind a reverse proxy (Azure Front Door / Container Apps).
  // Auth.js v5 rejects requests from untrusted hosts without this.
  trustHost: true,
  useSecureCookies: process.env.NEXTAUTH_URL?.startsWith("https://") ?? false,
  logger: {
    error(error) {
      // Auth.js error subclasses carry a `type` discriminant that isn't on the
      // base Error type; read it through an unknown-narrowed accessor rather
      // than an `any` cast to keep this type-safe.
      const type = (error as { type?: unknown }).type;
      console.error("[auth][error]", error.name, error.message, JSON.stringify({ cause: error.cause, type }))
    },
    warn(code) {
      console.warn("[auth][warn]", code)
    },
  },
  adapter: tokenlessPrismaAdapter(),
  providers: [
    MicrosoftEntraID({
      clientId: process.env.AZURE_AD_CLIENT_ID!,
      clientSecret: process.env.AZURE_AD_CLIENT_SECRET!,
      // next-auth v5 beta dropped tenantId as a standalone prop.
      // Pass the OIDC issuer URL directly; the provider appends
      // /.well-known/openid-configuration for discovery.
      issuer: `https://login.microsoftonline.com/${process.env.AZURE_AD_TENANT_ID}/v2.0`,
      // Entra ID does not always populate the `email` claim — admin and
      // service accounts often only have `preferred_username` (the UPN).
      // PrismaAdapter requires a non-null email to create the User row, so
      // we fall back to preferred_username (always non-null for org accounts).
      profile(profile) {
        return {
          id: profile.sub,
          name: profile.name ?? profile.preferred_username,
          email: profile.email ?? profile.preferred_username,
          image: null,
          // Default role for new users. Existing users retain their DB role.
          role: UserRole.ANALYST,
        };
      },
    }),
  ],
  callbacks: {
    // Attach user role to the session token so UI can make auth decisions.
    async session({ session, user }) {
      if (session.user && user) {
        session.user.id = user.id;
        session.user.role = user.role;
      }
      return session;
    },
  },
  pages: {
    signIn: "/auth/signin",
    error: "/auth/error",
  },
});
