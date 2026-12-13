import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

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
