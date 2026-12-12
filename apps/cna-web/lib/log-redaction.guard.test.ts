import { readFileSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

/**
 * CORE #219, the half that makes the defect unreintroducible.
 *
 * `log-redaction.test.ts` proves the redaction works. This file proves that
 * nothing bypasses it: no shipped file under `apps/cna-web` may hand request
 * headers to `console.*` or `JSON.stringify` except through
 * `safeRequestHeaders`.
 *
 * It matters because the exposure is one keystroke away rather than
 * hypothetical. Next.js types `onRequestError`'s second parameter as
 * `{ path: string; method: string; headers: { [key: string]: string | string[] } }`
 * (https://nextjs.org/docs/app/api-reference/file-conventions/instrumentation,
 * read 2026-12-12), so `apps/cna-web/instrumentation.ts` — which already logs
 * `path`, `method` and `route` as one JSON line — is a single added property
 * away from writing a live CloudFront origin-verify secret into CloudWatch.
 *
 * The scanner is deliberately blunt: it looks at the *argument text* of every
 * `console.<method>(...)` and `JSON.stringify(...)` call and rejects any that
 * mentions headers without naming `safeRequestHeaders(`. A blunt rule is the
 * point — it fires on shapes nobody has thought of, which is exactly the
 * class of change that would reintroduce this.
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

/**
 * The only file allowed to handle raw header values: the redaction boundary
 * itself. Listed by relative path so adding a second exemption is a visible
 * edit to this constant rather than a quiet one.
 */
const REDACTION_MODULE = "lib/log-redaction.ts";

/** The call whose presence makes a header mention acceptable. */
const SAFE_CALL = "safeRequestHeaders(";

/** Call heads whose arguments are treated as "this reaches a log". */
const LOGGING_CALL_RE = /\b(?:console\.(?:log|info|warn|error|debug|trace|dir|table)|JSON\.stringify)\s*\(/g;

/**
 * A mention of request headers. Matches `headers`, `rawHeaders`,
 * `requestHeaders`, `req.headers`, `request.headers` and `.headers` —
 * case-insensitively, because `Headers` and `HEADERS` read the same to a log.
 */
const HEADER_MENTION_RE = /\bheaders\b|\.headers\b/i;

function listSourceFiles(dir: string, acc: string[] = []): string[] {
  for (const entry of readdirSync(dir)) {
    if (SKIPPED_DIRECTORIES.has(entry)) continue;
    const full = join(dir, entry);
    if (statSync(full).isDirectory()) {
      listSourceFiles(full, acc);
      continue;
    }
    if (SOURCE_SUFFIXES.some((suffix) => entry.endsWith(suffix)) && !TEST_FILE.test(entry)) {
      acc.push(full);
    }
  }
  return acc;
}

function relative(path: string): string {
  return path.slice(WEB_ROOT.length).replace(/\\/g, "/");
}

/**
 * Returns the argument text of each logging call in `source`, by matching
 * parentheses from the call head. Quotes and template literals are tracked so
 * a `")"` inside a string does not close the call early; a comment is not
 * tracked, because a comment inside a call's arguments cannot change what the
 * call logs and a false positive there is harmless.
 */
export function loggingCallArguments(source: string): { call: string; args: string }[] {
  const found: { call: string; args: string }[] = [];
  LOGGING_CALL_RE.lastIndex = 0;
  let match: RegExpExecArray | null;
  while ((match = LOGGING_CALL_RE.exec(source)) !== null) {
    const open = match.index + match[0].length;
    let depth = 1;
    let quote: string | null = null;
    let i = open;
    for (; i < source.length && depth > 0; i++) {
      const ch = source[i];
      if (quote !== null) {
        if (ch === "\\") i += 1;
        else if (ch === quote) quote = null;
        continue;
      }
      if (ch === '"' || ch === "'" || ch === "`") quote = ch;
      else if (ch === "(") depth += 1;
      else if (ch === ")") depth -= 1;
    }
    found.push({ call: match[0], args: source.slice(open, depth === 0 ? i - 1 : source.length) });
  }
  return found;
}

/**
 * Blanks the contents of plain `'…'` and `"…"` literals, so prose such as
 * `console.log("no headers here")` is not mistaken for logging headers.
 * Template literals are deliberately NOT blanked: a `${…}` substitution is
 * code, and `` console.log(`${JSON.stringify(req.headers)}`) `` must fail.
 * The cost is that the word "headers" inside a backtick string trips the
 * guard; write it in a quoted string, or route the value through
 * `safeRequestHeaders`.
 */
export function stripPlainStrings(args: string): string {
  return args.replace(/'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"/g, '""');
}

/**
 * An initialiser that binds the raw header collection itself, rather than
 * something computed from it. `req.headers`, `headers`, `request.headers as X`,
 * `{ ...req.headers }` and `Object.fromEntries(req.headers)` all qualify;
 * `rateLimitPlanFor(resolveTrustedClientIp(req.headers, cloud))` does not,
 * because what it binds is a bucket key, not a header value.
 */
const DIRECT_HEADER_BINDING_RE =
  /^(?:(?:[A-Za-z_$][\w$]*\s*\??\.\s*)*headers\b(?:\s+as\s+[\w<>[\]|&\s.]+)?|\{\s*\.\.\.[^}]*\bheaders\b[^}]*\}|Object\.fromEntries\([^)]*\bheaders\b[^)]*\))$/i;

/**
 * Names bound to raw headers, so `const h = req.headers; console.log(h)`
 * cannot launder them past the mention test. A binding whose initialiser
 * already goes through {@link SAFE_CALL} is not tainted.
 *
 * Known limit, recorded rather than papered over: taint does not propagate
 * through an arbitrary call (`const h = clone(req.headers)`), because
 * treating every call that mentions headers as tainted produced false
 * positives on real code that reduces headers to a rate-limit bucket key.
 * The direct-mention rule above remains the primary control.
 */
export function headerAliases(source: string): string[] {
  const names: string[] = [];
  const binding = /\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*([^;\n]+)/g;
  let match: RegExpExecArray | null;
  while ((match = binding.exec(source)) !== null) {
    const [, name, initialiser] = match;
    if (initialiser.includes(SAFE_CALL)) continue;
    if (DIRECT_HEADER_BINDING_RE.test(initialiser.trim())) names.push(name);
  }
  return names;
}

/** Every offending call in one file, as human-readable locations. */
export function offendingCalls(source: string): string[] {
  const aliases = headerAliases(source);
  const mentionsHeaders = (args: string): boolean => {
    const text = stripPlainStrings(args);
    if (HEADER_MENTION_RE.test(text)) return true;
    return aliases.some((name) => new RegExp(`\\b${name}\\b`).test(text));
  };
  return loggingCallArguments(source)
    .filter(({ args }) => mentionsHeaders(args) && !args.includes(SAFE_CALL))
    .map(({ call, args }) => `${call.trim()}${args.replace(/\s+/g, " ").trim().slice(0, 160)})`);
}

describe("no shipped cna-web file logs request headers without redacting them", () => {
  const files = listSourceFiles(WEB_ROOT).filter((f) => relative(f) !== REDACTION_MODULE);

  it("finds source files to scan — a scanner that scans nothing passes vacuously", () => {
    expect(files.length).toBeGreaterThan(20);
    // The file the exposure would most plausibly land in must be in scope.
    expect(files.map(relative)).toContain("instrumentation.ts");
  });

  it.each(files.map((f) => [relative(f), f]))("%s", (_name, path) => {
    const offences = offendingCalls(readFileSync(path, "utf8"));
    expect(
      offences,
      `This file passes request headers into a log without ${SAFE_CALL}…). ` +
        `Route them through safeRequestHeaders() in lib/log-redaction.ts — see CORE #219.`
    ).toEqual([]);
  });
});

describe("the scanner itself", () => {
  // A guard that cannot fail is not a guard. These fixtures pin that it does.
  it.each([
    ['console.log(req.headers);', "a bare console.log of headers"],
    ['console.error("boom", { headers: request.headers });', "headers nested in an object"],
    ["console.warn(JSON.stringify(request.headers));", "stringified headers"],
    ['console.info(`got ${JSON.stringify(h.headers)}`);', "headers inside a template literal"],
    ["console.debug({ ...req.headers });", "spread headers"],
    ['console.error(JSON.stringify({ a: ")", headers: rawHeaders }));', "a paren inside a string"],
    ["console.log(Object.fromEntries(req.headers));", "Object.fromEntries over headers"],
    ["console.log(REQUEST.HEADERS);", "shouting"],
  ])("rejects %s (%s)", (snippet) => {
    expect(offendingCalls(snippet)).not.toEqual([]);
  });

  it.each([
    ["console.log(safeRequestHeaders(request.headers));", "the redacted form"],
    ["console.error(JSON.stringify({ h: safeRequestHeaders(req.headers) }));", "redacted and nested"],
    ['console.log("no headers here");', "the word in a string but no call on headers"],
    ["const headers = new Headers(); fetch(url, { headers });", "headers never logged"],
    ["console.error('[local-admin] failed login attempt', { client });", "an unrelated log line"],
  ])("accepts %s (%s)", (snippet) => {
    expect(offendingCalls(snippet)).toEqual([]);
  });

  it.each([
    "const h = request.headers;\nconsole.log(h);",
    "const h = req.headers;\nconsole.error('boom', h);",
    "const h = { ...request.headers };\nconsole.warn(h);",
    "const h = Object.fromEntries(req.headers);\nconsole.log(JSON.stringify(h));",
  ])("rejects an aliased launder of the raw headers", (snippet) => {
    expect(offendingCalls(snippet)).not.toEqual([]);
  });

  it("does not taint a value merely computed from headers", () => {
    // The real shape in app/api/local-admin/route.ts: a rate-limit plan, not
    // a header value. Tainting it would have made the guard unusable.
    const snippet =
      "const plan = rateLimitPlanFor(resolveTrustedClientIp(req.headers, cloud));\n" +
      "console.warn('[local-admin] failed login attempt', { trustedEdge: plan.trusted });";
    expect(headerAliases(snippet)).toEqual([]);
    expect(offendingCalls(snippet)).toEqual([]);
  });

  it("does not treat an already-redacted binding as tainted", () => {
    const snippet = "const h = safeRequestHeaders(request.headers);\nconsole.log(h);";
    expect(headerAliases(snippet)).toEqual([]);
    expect(offendingCalls(snippet)).toEqual([]);
  });

  it("does not stop at a closing paren inside a string literal", () => {
    const args = loggingCallArguments('console.log("a)b", second);');
    expect(args).toHaveLength(1);
    expect(args[0].args).toBe('"a)b", second');
  });
});
