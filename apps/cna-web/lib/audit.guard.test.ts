import { readFileSync, readdirSync } from "node:fs";
import { join, relative, sep } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it, vi } from "vitest";

vi.mock("@/lib/prisma", () => ({ prisma: {} }));

/**
 * DATA-009 / CORE T-708, the half that makes the defect unreintroducible.
 *
 * `audit.test.ts` proves `lib/audit.ts` holds its contract. This file proves
 * nothing goes around it:
 *
 *   1. Only the web audit module and the transactional break-glass migrator
 *      may access the audit event model. The trail is append-only by
 *      convention, and a stray `deleteMany` or
 *      `update` elsewhere is exactly how that convention would quietly end.
 *   2. No `recordAuditEvent(` call may mention an identifier that holds a
 *      plaintext secret in this codebase. A secret value cannot reach the
 *      table through a string literal — `detect-secrets` gates those in CI —
 *      so literals are stripped before matching and the remaining source text
 *      is where a leak could actually come from.
 *   3. Every action in `AUDIT_ACTIONS` is used somewhere, and every action
 *      named at a call site is in `AUDIT_ACTIONS`. An action id nobody writes
 *      is a trail somebody believes exists and does not.
 *
 * Deliberately blunt, for the same reason `log-redaction.guard.test.ts` is:
 * a blunt rule fires on shapes nobody has thought of yet.
 */

const WEB_ROOT = fileURLToPath(new URL("..", import.meta.url));

/** Directories that are not shipped first-party source. */
const SKIPPED_DIRECTORIES = new Set([
  ".next",
  ".turbo",
  "node_modules",
  "coverage",
  // CLAUDE.md: vendored agent configuration is not project source.
  ".agents",
  ".claude",
  ".codex",
  ".kiro",
]);

const SOURCE_SUFFIXES = [".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"];
const TEST_FILE = /\.(test|spec)\.[tj]sx?$/;

const AUDIT_MODULE = join("lib", "audit.ts");
const MIGRATOR_AUDIT_MODULE = join("prisma", "seed-local-admin.js");

/**
 * Every call form that puts a row in the table.
 *
 * Board CORE #261 added two: `recordRefusedAttempt`, for an attempt the
 * authorization check turned down, and `recordRefusedGate`, the engagement-gate
 * wrapper around it. Both are scanned exactly as `recordAuditEvent` is — a
 * refusal row is written on behalf of a caller who just failed the check, so it
 * is the LAST call form that should be exempt from the secret scan.
 */
const AUDIT_CALLS = ["recordAuditEvent(", "recordRefusedAttempt(", "recordRefusedGate("] as const;

/**
 * Identifiers that hold a plaintext secret somewhere in `apps/cna-web`. If one
 * of these appears in the argument text of a `recordAuditEvent(` call, the
 * call is copying a secret into a database row.
 *
 * `spSecretEnc` / `awsSecretEnc` are listed although they are ciphertext: the
 * audit trail records that a credential changed, never its value in any form.
 */
const SECRET_IDENTIFIERS = [
  "spClientSecret",
  "spSecretEnc",
  "awsSecretAccessKey",
  "awsSecretEnc",
  "awsAccessKeyId",
  "apiKey",
  "passwordHash",
  "sessionToken",
  "access_token",
  "refresh_token",
  "id_token",
  "clientSecret",
  "plaintext",
];

function sourceFiles(dir: string): string[] {
  const out: string[] = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    if (entry.isDirectory()) {
      if (SKIPPED_DIRECTORIES.has(entry.name)) continue;
      out.push(...sourceFiles(join(dir, entry.name)));
    } else if (SOURCE_SUFFIXES.some((s) => entry.name.endsWith(s)) && !TEST_FILE.test(entry.name)) {
      out.push(join(dir, entry.name));
    }
  }
  return out;
}

/**
 * Blanks the literal text of every string and template literal, keeping only
 * the `${...}` substitutions of a template — those are identifiers, and an
 * identifier is the only way a runtime secret could reach the call. Literal
 * text cannot: a hard-coded secret is `detect-secrets`' job, gated in CI by
 * `300-test-codebase`, and a setting NAME such as `"ai.byo.openai.apiKey"`
 * must not be mistaken here for the key's value.
 */
function stripLiterals(source: string): string {
  return source
    .replace(/`(?:\\.|\$\{[^}]*\}|[^`\\])*`/g, (literal) =>
      [...literal.matchAll(/\$\{([^}]*)\}/g)].map((m) => ` ${m[1]} `).join(""),
    )
    .replace(/"(?:\\.|[^"\\])*"/g, '""')
    .replace(/'(?:\\.|[^'\\])*'/g, "''");
}

/** The argument text of each `call(` in `source`, brace-matched. */
function argumentsOf(source: string, call: string): string[] {
  const out: string[] = [];
  let from = 0;
  for (;;) {
    const at = source.indexOf(call, from);
    if (at === -1) return out;
    let depth = 0;
    let i = at + call.length - 1;
    for (; i < source.length; i += 1) {
      if (source[i] === "(") depth += 1;
      else if (source[i] === ")") {
        depth -= 1;
        if (depth === 0) break;
      }
    }
    out.push(source.slice(at + call.length, i));
    from = i === source.length ? at + call.length : i;
  }
}

const FILES = sourceFiles(WEB_ROOT).map((path) => ({
  relative: relative(WEB_ROOT, path).split(sep).join("/"),
  key: relative(WEB_ROOT, path),
  source: readFileSync(path, "utf8"),
}));

describe("audit trail guard", () => {
  it("finds the files it is supposed to scan", () => {
    expect(FILES.length).toBeGreaterThan(50);
    expect(FILES.some((f) => f.key === AUDIT_MODULE)).toBe(true);
  });

  it("restricts audit event model access to the web audit module and migrator", () => {
    const offenders = FILES.filter(
      (f) => f.key !== AUDIT_MODULE && f.key !== MIGRATOR_AUDIT_MODULE &&
        /\.\s*auditEvent\b/.test(stripLiterals(f.source)),
    ).map((f) => f.relative);
    expect(offenders).toEqual([]);
  });

  it("allows only append access in the break-glass migrator", () => {
    const migrator = FILES.find((f) => f.key === MIGRATOR_AUDIT_MODULE);
    expect(migrator).toBeDefined();
    const accesses = [...stripLiterals(migrator!.source).matchAll(/\.\s*auditEvent\b(?:\s*\.\s*(\w+))?/g)];
    expect(accesses.map((match) => match[1])).toEqual(["create"]);
  });

  it("passes no secret-bearing identifier into any audit call", () => {
    const offenders: string[] = [];
    for (const file of FILES) {
      for (const call of [...AUDIT_CALLS, "recordLocalAdminAudit("]) {
        for (const args of argumentsOf(stripLiterals(file.source), call)) {
          for (const identifier of SECRET_IDENTIFIERS) {
            if (new RegExp(`\\b${identifier}\\b`).test(args)) {
              offenders.push(`${file.relative}: ${call}${identifier}`);
            }
          }
        }
      }
    }
    expect(offenders).toEqual([]);
  });

  it("writes every declared action, and declares every written action", async () => {
    const { AUDIT_ACTIONS } = await import("./audit");
    const used = new Set<string>();
    for (const file of FILES) {
      if (file.key === AUDIT_MODULE) continue;
      for (const call of AUDIT_CALLS) {
        for (const args of argumentsOf(file.source, call)) {
          const match = /action:\s*"([^"]+)"/.exec(args);
          if (match) used.add(match[1]);
        }
      }
    }
    expect([...used].sort()).toEqual([...AUDIT_ACTIONS].sort());
  });
});
