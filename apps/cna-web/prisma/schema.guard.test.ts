import { readFileSync, readdirSync } from "node:fs";
import { randomBytes } from "node:crypto";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  accountCreate: vi.fn(),
  accountFindUnique: vi.fn(),
  userFindUnique: vi.fn(),
  sessionCreate: vi.fn(),
  sessionFindUnique: vi.fn(),
  transaction: vi.fn(),
}));
vi.mock("@/lib/prisma", () => ({
  prisma: {
    account: { create: mocks.accountCreate, findUnique: mocks.accountFindUnique },
    user: { findUnique: mocks.userFindUnique },
    session: { create: mocks.sessionCreate, findUnique: mocks.sessionFindUnique },
    $transaction: mocks.transaction,
  },
}));
// `@auth/prisma-adapter` stays REAL — it is the thing under test, and the
// point is what the wrapper hands the adapter's own `prisma.account.create`.
// Only Auth.js's framework entry points are faked, because importing them
// pulls in Next.js's server runtime, which does not resolve under vitest.
vi.mock("next-auth", () => ({ default: () => ({ handlers: {}, auth: vi.fn(), signIn: vi.fn(), signOut: vi.fn() }) }));
vi.mock("next-auth/providers/microsoft-entra-id", () => ({ default: () => ({ id: "microsoft-entra-id" }) }));

/**
 * DATA-009 / CORE T-708: the NextAuth `Account` row must never hold an OAuth
 * bearer token again.
 *
 * The columns were dropped because nothing in this application calls Entra ID
 * on a user's behalf — the provider establishes identity and nothing else —
 * so `refresh_token`, `access_token` and `id_token` were written in plaintext
 * at every sign-in and never read.
 *
 * Reintroducing them is a one-line edit that nothing else would notice, and
 * `@auth/prisma-adapter` hands Prisma whatever the provider returned, so the
 * columns would silently refill the moment they exist. This file is what
 * notices. It reads the schema and the migration as text rather than through
 * a client, so it holds whether or not a database is reachable.
 */

const PRISMA_DIR = fileURLToPath(new URL(".", import.meta.url));
const SCHEMA = readFileSync(join(PRISMA_DIR, "schema.prisma"), "utf8");

/** The field names that must not exist on `Account`. */
const FORBIDDEN_ACCOUNT_FIELDS = ["refresh_token", "access_token", "id_token"];

/** The body of `model <name> { … }` in the schema. */
function modelBody(name: string): string {
  const match = new RegExp(`^model ${name} \\{$([\\s\\S]*?)^\\}$`, "m").exec(SCHEMA);
  if (!match) throw new Error(`model ${name} not found in schema.prisma`);
  return match[1];
}

describe("Account has no OAuth token columns", () => {
  it.each(FORBIDDEN_ACCOUNT_FIELDS)("does not declare %s", (field) => {
    expect(new RegExp(`^\\s*${field}\\b`, "m").test(modelBody("Account"))).toBe(false);
  });

  // A field named `refreshToken` with `@map("refresh_token")` is the same
  // column under another name, and the check above would not see it.
  it.each(FORBIDDEN_ACCOUNT_FIELDS)("does not reach %s through @map", (field) => {
    expect(modelBody("Account")).not.toContain(`@map("${field}")`);
  });

  it("keeps the non-credential grant metadata the adapter still writes", () => {
    const body = modelBody("Account");
    for (const field of ["expires_at", "token_type", "scope", "session_state"]) {
      expect(new RegExp(`^\\s*${field}\\b`, "m").test(body)).toBe(true);
    }
  });

  it("has a migration that drops each column", () => {
    const migrations = readdirSync(join(PRISMA_DIR, "migrations"), { withFileTypes: true })
      .filter((e) => e.isDirectory())
      .map((e) => readFileSync(join(PRISMA_DIR, "migrations", e.name, "migration.sql"), "utf8"))
      .join("\n");
    for (const field of FORBIDDEN_ACCOUNT_FIELDS) {
      expect(migrations).toContain(`ALTER TABLE "Account" DROP COLUMN "${field}"`);
    }
  });

  // The behavioural half: what actually reaches Prisma. Auth.js calls
  // `linkAccount({ ...account, userId })` with everything the provider's token
  // endpoint returned, so this feeds the wrapper exactly that shape.
  it("strips the tokens out of what linkAccount hands Prisma", async () => {
    const { tokenlessPrismaAdapter } = await import("../lib/auth");
    mocks.accountCreate.mockReset().mockResolvedValue({});
    mocks.userFindUnique.mockResolvedValue({ isLocalAdmin: false });

    await tokenlessPrismaAdapter().linkAccount!({
      userId: "user-a",
      type: "oidc",
      provider: "microsoft-entra-id",
      providerAccountId: "subject-a",
      access_token: "at-value-must-not-be-stored",
      refresh_token: "rt-value-must-not-be-stored",
      id_token: "it-value-must-not-be-stored",
      expires_at: 1_800_000_000,
      token_type: "bearer",
      scope: "openid profile email",
      session_state: "opaque",
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
    } as any);

    const written = mocks.accountCreate.mock.calls[0][0].data as Record<string, unknown>;
    for (const field of FORBIDDEN_ACCOUNT_FIELDS) expect(written).not.toHaveProperty(field);
    expect(JSON.stringify(written)).not.toContain("must-not-be-stored");
    // The grant metadata the schema still keeps must survive the strip.
    expect(written).toMatchObject({
      userId: "user-a",
      providerAccountId: "subject-a",
      expires_at: 1_800_000_000,
      token_type: "bearer",
      scope: "openid profile email",
      session_state: "opaque",
    });
  });

  // The migration's deploy-ordering note rests on `getUserByAccount` using
  // `include`, which selects every Account scalar and so breaks EVERY sign-in
  // under a rolled-back image — not just new account links. If a future
  // adapter version narrows that to a `select`, the note is too pessimistic
  // and should be revisited; this pins the fact the note is written against.
  it("still reads Account with include, which is why a rollback breaks sign-in", () => {
    const adapter = readFileSync(
      join(PRISMA_DIR, "..", "node_modules", "@auth", "prisma-adapter", "index.js"),
      "utf8",
    );
    const getUserByAccount = /getUserByAccount\(provider_providerAccountId\) \{([\s\S]*?)\n        \},/.exec(
      adapter,
    );
    expect(getUserByAccount).not.toBeNull();
    expect(getUserByAccount![1]).toContain("include: { user: true }");
    // And the session path must NOT touch Account, or a rollback would also
    // sign existing users out.
    const getSessionAndUser = /getSessionAndUser\(sessionToken\) \{([\s\S]*?)\n        \},/.exec(
      adapter,
    );
    expect(getSessionAndUser).not.toBeNull();
    expect(getSessionAndUser![1]).not.toContain("account");
  });

  // Dropping the columns without this wrapper breaks sign-in: Prisma rejects
  // an unknown argument, and Auth.js passes the provider's whole token set.
  it("keeps lib/auth.ts stripping the fields before the adapter writes", () => {
    const auth = readFileSync(join(PRISMA_DIR, "..", "lib", "auth.ts"), "utf8");
    expect(auth).toContain("adapter: tokenlessPrismaAdapter(),");
    expect(auth).not.toContain("adapter: PrismaAdapter(prisma),");
    for (const field of FORBIDDEN_ACCOUNT_FIELDS) {
      expect(auth).toContain(`"${field}"`);
    }
  });
});

describe("local admin adapter isolation", () => {
  const entra = { id: "entra-a", email: "entra@example.test", isLocalAdmin: false };
  const local = { id: "local-a", email: "local-admin@cna.local", isLocalAdmin: true, role: "ADMIN" };
  const account = { provider: "microsoft-entra-id", providerAccountId: "fixture" };

  it("refuses local OAuth resolution, linking, and session creation without writes", async () => {
    const { tokenlessPrismaAdapter } = await import("../lib/auth");
    const adapter = tokenlessPrismaAdapter();
    mocks.accountCreate.mockClear();
    mocks.sessionCreate.mockClear();
    mocks.accountFindUnique.mockResolvedValue({ user: local });
    mocks.userFindUnique.mockResolvedValue(local);
    await expect(adapter.getUserByAccount!(account)).rejects.toThrow("cannot use OAuth");
    await expect(adapter.getUserByEmail!(local.email)).rejects.toThrow("cannot use OAuth");
    await expect(adapter.linkAccount!({ ...account, type: "oidc", userId: local.id })).rejects.toThrow("Invalid OAuth account owner");
    await expect(adapter.createSession!({
      userId: local.id, sessionToken: "fixture-session", expires: new Date(),
    })).rejects.toThrow("Invalid OAuth account owner");
    expect(mocks.accountCreate).not.toHaveBeenCalled();
    expect(mocks.sessionCreate).not.toHaveBeenCalled();
  });

  it("preserves Entra lookup, session issuance, and session resolution", async () => {
    const { tokenlessPrismaAdapter } = await import("../lib/auth");
    const adapter = tokenlessPrismaAdapter();
    const session = { userId: entra.id, sessionToken: "fixture-sso-session", expires: new Date() };
    mocks.accountFindUnique.mockResolvedValue({ user: entra });
    mocks.userFindUnique.mockResolvedValue(entra);
    mocks.sessionCreate.mockResolvedValue(session);
    mocks.sessionFindUnique.mockResolvedValue({ ...session, user: entra });
    mocks.transaction.mockClear();
    await expect(adapter.getUserByAccount!(account)).resolves.toEqual(entra);
    await expect(adapter.getUserByEmail!(entra.email)).resolves.toEqual(entra);
    await expect(adapter.createSession!(session)).resolves.toEqual(session);
    await expect(adapter.getSessionAndUser!(session.sessionToken)).resolves.toEqual({ session, user: entra });
    expect(mocks.transaction).not.toHaveBeenCalled();
  });

  it.each(["marker", "null-hash", "deleted", "linked", "enabled"] as const)(
    "rechecks local sessions under the lifecycle lock (%s)",
    async (state) => {
      const { tokenlessPrismaAdapter } = await import("../lib/auth");
      const adapter = tokenlessPrismaAdapter();
      const session = { userId: local.id, sessionToken: "fixture-local-session", expires: new Date() };
      const user = { ...local, passwordHash: randomBytes(32).toString("hex") };
      const lock = vi.fn();
      const marker = vi.fn().mockResolvedValue(state === "marker" ? { key: "auth.local-admin.disabled" } : null);
      const read = vi.fn().mockImplementation(({ where }) => {
        expect(where).toMatchObject({
          sessionToken: session.sessionToken,
          user: { isLocalAdmin: true, passwordHash: { not: null }, accounts: { none: {} } },
        });
        if (state === "deleted" || state === "linked") return null;
        return { ...session, user: state === "null-hash" ? { ...user, passwordHash: null } : user };
      });
      mocks.sessionFindUnique.mockResolvedValue({ ...session, user });
      mocks.transaction.mockImplementation((callback) => callback({
        $executeRaw: lock,
        appSetting: { findUnique: marker },
        session: { findUnique: read },
      }));
      await expect(adapter.getSessionAndUser!(session.sessionToken))
        .resolves.toEqual(state === "enabled" ? { session, user: local } : null);
      expect(lock).toHaveBeenCalledBefore(marker);
      if (state === "marker") expect(read).not.toHaveBeenCalled();
      else expect(marker).toHaveBeenCalledBefore(read);
    },
  );
});

describe("AuditEvent", () => {
  const body = modelBody("AuditEvent");

  it("records who, what, and to which row", () => {
    for (const field of [
      "actorId",
      "actorEmail",
      "actorRole",
      "action",
      "outcome",
      "engagementId",
      "targetType",
      "targetId",
      "targetLabel",
      "metadata",
      "createdAt",
    ]) {
      expect(new RegExp(`^\\s*${field}\\b`, "m").test(body)).toBe(true);
    }
  });

  // Not a style point. An `onDelete: Cascade` relation on `engagementId` would
  // delete the record of an engagement teardown along with the engagement, and
  // a relation on `actorId` would do the same when a user is removed — erasing
  // exactly the two events the table exists to keep.
  it("holds no relation that could cascade the evidence away", () => {
    expect(body).not.toContain("@relation");
  });

  // No `updatedAt`: the table is append-only by convention and the schema
  // should not suggest otherwise.
  it("is append-only in shape", () => {
    expect(body).not.toContain("updatedAt");
  });

  it("indexes the ways the trail is read", () => {
    for (const index of [
      "@@index([createdAt])",
      "@@index([engagementId, createdAt])",
      "@@index([actorId, createdAt])",
      "@@index([action, createdAt])",
    ]) {
      expect(body).toContain(index);
    }
  });

  it("is not referenced as a relation from any other model", () => {
    expect(/\bAuditEvent(\[\])?\s+@relation/.test(SCHEMA)).toBe(false);
  });
});
