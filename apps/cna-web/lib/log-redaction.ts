/**
 * The logging boundary for inbound request headers (CORE #219).
 *
 * WHY THIS MODULE EXISTS
 * ----------------------
 * The AWS appliance's CloudFront distribution stamps a generated secret onto
 * every origin request as a custom header (`x-cna-origin-verify` by default,
 * but the name is an operator-settable Terraform variable), and the ALB
 * returns a fixed 403 to anything that does not carry it. An ALB cannot strip
 * a request header, so the secret arrives at this container on EVERY request
 * — and from there at anything that writes request headers to a log. A line
 * of request-header logging would copy a live origin-verify secret into
 * CloudWatch, where a far larger set of principals can read it than can call
 * `elasticloadbalancing:DescribeRules`.
 *
 * WHY AN ALLOW-LIST AND NOT A DENY-LIST
 * -------------------------------------
 * A deny-list has to know the header's name. That name is operator-settable
 * on the AWS side, Azure has not yet decided whether it needs an equivalent
 * control at all (Azure appliance #83 — Front Door Private Link may already
 * close it there), and any future edge header would arrive undeclared. A
 * deny-list is therefore wrong by construction: it fails open for exactly the
 * cases nobody anticipated.
 *
 * So the control here is DEFAULT-DENY. `safeRequestHeaders` emits only the
 * headers named in {@link LOGGABLE_REQUEST_HEADERS}; every other header —
 * known, unknown, renamed or invented tomorrow — is dropped and counted.
 * Redaction is by NAME, never by matching a value, so it keeps working across
 * a secret rotation.
 *
 * {@link NEVER_LOGGED_REQUEST_HEADERS} is a second layer, not the control: it
 * names the headers we know carry credentials, including the origin-verify
 * default, so that a future widening of the allow-list cannot re-expose one.
 * It is consulted first, and a test asserts the two sets are disjoint.
 *
 * Header names are compared lower-cased, because HTTP header names are
 * case-insensitive (RFC 9110 §5.1) and `onRequestError` hands Next.js's own
 * plain object through, not a `Headers` instance that would normalise them.
 *
 * WHAT GUARDS THIS
 * ----------------
 * `log-redaction.test.ts` proves the redaction itself, including that an
 * operator-renamed origin-verify header is dropped by the default-deny rule.
 * `log-redaction.guard.test.ts` scans every shipped file under `apps/cna-web`
 * and fails the build if anything passes request headers into `console.*` or
 * `JSON.stringify` without going through `safeRequestHeaders` — that is the
 * half that makes reintroduction impossible rather than merely absent today.
 */

/** What a redacted or omitted value reads as. Never a truncated secret. */
export const REDACTION_PLACEHOLDER = "[redacted]";

/**
 * A delivery-portal URL path's TOKEN SEGMENT (`/api/portal/<token>`), matched
 * anywhere in a string, case-insensitively, with `/`, `\`, URL-encoded
 * (`%2F` / `%5C`), double-encoded (`%252F` / `%255C`) or JSON-escaped
 * (`\u002F` / `\u005C`) separators (CORE #320). Group 1 is the prefix, kept;
 * the segment after it — up to the next separator or escape, whitespace,
 * quote, `?`, `#` or `)` — is the token, and only it is replaced, so a stack
 * frame such as `…/api/portal/[token]/route.js:1:2` keeps its file and line.
 *
 * The prefix starts at ONE separator rather than a run of them, and the run
 * before `portal` is bounded: a leading `\/+` backtracks quadratically on a
 * long run of slashes, and this runs on caller-influenced error text.
 */
const SEPARATOR = String.raw`(?:\/|\\(?!u)|%2f|%5c|%252f|%255c|\\u002f|\\u005c)`;
const PORTAL_PATH_TOKEN = new RegExp(
  String.raw`(${SEPARATOR}api${SEPARATOR}{1,8}portal${SEPARATOR})(?:(?!%2f|%5c|%3f|%23|%25|\\u00)[^/\\\s"'<>` +
    "`" +
    String.raw`?#)])+`,
  "gi",
);

/**
 * A bare `v1.<payload>.<signature>` portal token (`lib/portal-token.ts`),
 * which an error message could carry without its path, or URL-encoded after
 * a `%XX` escape. Not preceded by a base64url character (so it is a whole
 * token), unless that character ends a `%XX`, double-encoded `%25XX` or
 * JSON `\u00XX` escape. Both parts are base64url; the lower bounds keep
 * ordinary dotted text like `v1.2.3` intact.
 */
const BARE_PORTAL_TOKEN =
  /(?:(?<![A-Za-z0-9_-])|(?<=%[0-9A-Fa-f]{2}|%25[0-9A-Fa-f]{2}|\\u00[0-9A-Fa-f]{2}))v1\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}/g;

/** What a portal path reads as once its token has been removed. */
export const REDACTED_PORTAL_PATH = `/api/portal/${REDACTION_PLACEHOLDER}`;

/**
 * Removes delivery-portal tokens from text bound for a log (CORE #320).
 *
 * A portal link is a 30-day bearer credential carried in the URL path, so any
 * log line that records a request path, or an error message or stack that
 * quotes one, would copy the credential into CloudWatch / Log Analytics. Used
 * on every field `onRequestError` writes that can contain a path.
 */
export function redactPortalTokens(text: string): string;
export function redactPortalTokens(text: string | undefined): string | undefined;
export function redactPortalTokens(text: string | undefined): string | undefined {
  if (typeof text !== "string") return text;
  return text
    .replace(PORTAL_PATH_TOKEN, `$1${REDACTION_PLACEHOLDER}`)
    .replace(BARE_PORTAL_TOKEN, REDACTION_PLACEHOLDER);
}

/**
 * Longest header value written to a log. Bounds log volume (ingestion is
 * billed per GB and a caller controls these lengths) without changing which
 * headers are logged. Declared here, never inlined at a call site.
 */
export const MAX_LOGGED_HEADER_VALUE_LENGTH = 256;

/** Appended to a value this module shortened, so a truncation is visible. */
export const TRUNCATION_MARKER = "…[truncated]";

/**
 * Headers that may be written to a log, lower-case. Default-deny: anything
 * absent from this set is dropped, which is what covers an operator-renamed
 * or not-yet-invented edge secret header.
 *
 * Several entries are viewer-supplied free text (`user-agent`, `accept*`);
 * that is accepted because each already appears in the edge's own access log
 * and none can carry a credential. Adding an entry is a security decision: it
 * must not be able to carry a credential, and it must not be settable by a
 * viewer to something this application reads back as trustworthy — no entry
 * here is in `TRUSTED_EDGE_BY_CLOUD`, and none may ever be.
 *
 * `user-agent` and `accept-language` together are fingerprinting-grade and
 * mildly personal; they are logged only on an error path, bounded in length.
 *
 * OPERATOR CONSTRAINT, because default-deny cannot cover this one case: the
 * AWS appliance's origin-verify header name is settable, and naming it after
 * an entry on THIS list would get the secret logged in full. The appliance's
 * variable description must say so; nothing in the core can detect it.
 */
export const LOGGABLE_REQUEST_HEADERS: ReadonlySet<string> = new Set([
  "accept",
  "accept-encoding",
  "accept-language",
  "content-length",
  "content-type",
  "host",
  "user-agent",
  // Correlation ids. Values are opaque and viewer-supplied, which is fine:
  // nothing in this application treats them as evidence of anything.
  "x-request-id",
  "x-amzn-trace-id",
  "x-azure-ref",
]);

/**
 * Headers that must never be logged whatever the allow-list says, lower-case.
 * A backstop, not the control — see the module comment.
 *
 * `x-cna-origin-verify` is the AWS appliance's CloudFront→ALB origin-verify
 * secret (AWS appliance #82, PR #124); the name is operator-settable there,
 * which is precisely why the default-deny allow-list above, and not this
 * list, is what actually closes CORE #219. It is named here so that the
 * obligation is legible and so a later widening of the allow-list cannot
 * silently re-expose it.
 *
 * No Azure equivalent exists yet: Azure appliance #83 is still deciding
 * whether Front Door Private Link already closes the same gap there. When it
 * lands, add its header name here as well — and note that it will already be
 * dropped by default before anyone does.
 */
export const NEVER_LOGGED_REQUEST_HEADERS: ReadonlySet<string> = new Set([
  "x-cna-origin-verify",
  "authorization",
  "proxy-authorization",
  "cookie",
  "set-cookie",
  "x-api-key",
  "x-cna-api-token",
]);

/**
 * The shapes this module accepts. `Headers` (a `NextRequest`'s headers) and
 * the plain object Next.js's `onRequestError` hands over
 * (`{ [key: string]: string | string[] }`, per
 * https://nextjs.org/docs/app/api-reference/file-conventions/instrumentation,
 * read 2026-12-12) both satisfy it.
 */
export type RequestHeaderSource =
  | Headers
  | Readonly<Record<string, string | string[] | undefined>>;

/** What may safely be written to a log, plus how much was withheld. */
export interface SafeHeaderSummary {
  /** Allow-listed headers only, lower-cased, values length-bounded. */
  readonly logged: Record<string, string>;
  /** How many headers were dropped. A count, never a name and never a value. */
  readonly redacted: number;
}

function entriesOf(source: RequestHeaderSource): [string, string][] {
  if (typeof (source as Headers).forEach === "function" && typeof (source as Headers).get === "function") {
    const out: [string, string][] = [];
    (source as Headers).forEach((value, name) => out.push([name, value]));
    return out;
  }
  return Object.entries(source as Record<string, string | string[] | undefined>)
    .filter(([, value]) => value !== undefined)
    .map(([name, value]) => [name, Array.isArray(value) ? value.join(", ") : (value as string)]);
}

/**
 * Length-bounds a value and strips control characters. The stripping matters
 * independently of the caller: today the one caller wraps the result in
 * `JSON.stringify`, which escapes newlines, but a second caller passing
 * `summary.logged` straight to `console.error` would otherwise let a viewer
 * forge log lines with a `\n` in a `user-agent`.
 */
function bound(value: string): string {
  const safe = value.replace(/[\u0000-\u001f\u007f]/g, " ");
  return safe.length <= MAX_LOGGED_HEADER_VALUE_LENGTH
    ? safe
    : safe.slice(0, MAX_LOGGED_HEADER_VALUE_LENGTH) + TRUNCATION_MARKER;
}

/**
 * Reduces inbound request headers to the subset that may be logged.
 *
 * Default-deny: a header is emitted only if its lower-cased name is in
 * {@link LOGGABLE_REQUEST_HEADERS} and not in
 * {@link NEVER_LOGGED_REQUEST_HEADERS}. Everything else contributes to
 * `redacted` and nothing else — no name, no prefix, no length, no hash, so
 * nothing about a secret's value survives into the log.
 */
export function safeRequestHeaders(source: RequestHeaderSource): SafeHeaderSummary {
  const logged: Record<string, string> = {};
  let redacted = 0;
  for (const [rawName, rawValue] of entriesOf(source)) {
    const name = rawName.trim().toLowerCase();
    if (NEVER_LOGGED_REQUEST_HEADERS.has(name) || !LOGGABLE_REQUEST_HEADERS.has(name)) {
      redacted += 1;
      continue;
    }
    logged[name] = bound(rawValue);
  }
  return { logged, redacted };
}
