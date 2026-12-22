/**
 * CORE #319 — discovery job rows written before CORE #312 can hold raw provider
 * error text in progressLog and errorMessage. The connections page props and
 * GET /api/discovery-jobs/[jobId] show them only through discovery-job-display.
 */
import { existsSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import type { ReactElement, ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  requireSession: vi.fn(),
  authorize: vi.fn(),
  requireEngagement: vi.fn(),
  engagementFindUnique: vi.fn(),
  credentialFindMany: vi.fn(),
  jobFindUnique: vi.fn(),
  jobFindMany: vi.fn(),
  jobUpdateMany: vi.fn(),
  groupBy: vi.fn(),
}));

vi.mock("@/lib/engagement-authz", () => ({
  requireSession: mocks.requireSession,
  authorizeEngagement: mocks.authorize,
  requireEngagement: mocks.requireEngagement,
}));
vi.mock("@/lib/prisma", () => ({
  prisma: {
    engagement: { findUnique: mocks.engagementFindUnique },
    cloudCredential: { findMany: mocks.credentialFindMany },
    discoveryJob: { findUnique: mocks.jobFindUnique, findMany: mocks.jobFindMany, updateMany: mocks.jobUpdateMany },
    finding: { groupBy: mocks.groupBy },
  },
}));
vi.mock("next/navigation", () => ({ notFound: () => { throw new Error("not found"); } }));
vi.mock("../app/(dashboard)/engagements/[id]/cloud-credentials/credential-form", () => ({ CredentialForm: () => null }));
vi.mock("../app/(dashboard)/engagements/[id]/connections/connections-panel", () => ({ ConnectionsPanel: () => null }));

import ConnectionsPage from "../app/(dashboard)/engagements/[id]/connections/page";
import { ConnectionsPanel } from "../app/(dashboard)/engagements/[id]/connections/connections-panel";
import { GET } from "../app/api/discovery-jobs/[jobId]/route";
import {
  AWS_CREDENTIAL_MODE_REFUSED,
  AWS_CREDENTIAL_MODES,
  AWS_CREDENTIAL_REFUSALS,
  AWS_REFUSALS,
  AWS_ROLE_ARN_PATTERN,
} from "./aws-refusal-messages";
import { AZURE_BLOCK_REMEDIATION } from "./discovery-block";
import {
  DISCOVERY_INTERRUPTED_MESSAGE,
  DISCOVERY_CREDENTIAL_UNREADABLE_MESSAGE,
  DISCOVERY_NEVER_STARTED_MESSAGE,
  DISCOVERY_UNREACHABLE_MESSAGE,
} from "./discovery-jobs";
import {
  DISCOVERY_JOB_STATUSES,
  FIXED_JOB_ERRORS,
  FIXED_JOB_ERROR_PATTERNS,
  JOB_ERROR_SEE_LOGS,
  METRICS_SDK_MISSING,
  PROGRESS_SEE_LOGS,
  displaySafeJobError,
  displaySafeProgressEntry,
  displaySafeProgressLine,
  displaySafeProgressLog,
} from "./discovery-job-display";
import { parseAwsRoleArn } from "./aws-auth-mode";
import { MAX_LEN, sanitizeBackendDetail, summarizeErrorText } from "./summarize-error";

// Shared vectors (tests/fixtures/discovery_block_reasons.json): the block_reason
// strings the backend stores, pinned against the Python constants.
function findFixture(name: string): string {
  let dir = process.cwd();
  for (;;) {
    const candidate = join(dir, "tests", "fixtures", name);
    if (existsSync(candidate)) return candidate;
    const parent = dirname(dir);
    if (parent === dir) throw new Error(`Shared vectors not found: ${name}`);
    dir = parent;
  }
}
const BLOCK_REASONS = JSON.parse(readFileSync(findFixture("discovery_block_reasons.json"), "utf-8")) as {
  aws: Record<string, string>;
  azure: Record<string, string>;
  azure_all_collectors_failed: string;
};

const SENTINELS = [
  "arn:aws:iam::999988887777:role/Leak319",
  "RequestId: 5e1f-SENTINEL-319",
  "/subscriptions/0000-sentinel-319/resourceGroups/RG-SECRET-319",
];
const RAW = `(AuthorizationFailed) The client 'spn-319' with object id 'SENTINEL-319' does not have authorization on ${SENTINELS.join(" ")}`;

function expectNoSentinel(text: string | null): void {
  for (const sentinel of [...SENTINELS, "SENTINEL-319", "spn-319"]) expect(text ?? "").not.toContain(sentinel);
}

const T = "[09:14:02 UTC] ";
// Every progress line format pre-#312 discovery wrote with raw exception text
// (git show bd3505ea^:cna/modules/network/discovery/azure_discovery.py), with
// its display form.
const LEGACY_LINES: Array<[string, string]> = [
  ...["NVA scan", "BGP data", "Observability data", "Metrics", "Front Door WAF scan", "Defender for Cloud", "Workload inventory"].map(
    (label): [string, string] => [`${T}[Prod] ${label} skipped: ${RAW}`, `${T}[Prod] ${label} skipped: ${PROGRESS_SEE_LOGS}`],
  ),
  [`${T}FinOps/BC-DR analysis skipped: ${RAW}`, `${T}FinOps/BC-DR analysis skipped: ${PROGRESS_SEE_LOGS}`],
  [`${T}[Prod] WARNING — vnets: HTTP 403 — ${RAW}`, `${T}[Prod] WARNING — vnets: ${PROGRESS_SEE_LOGS}`],
  [`${T}[Prod] Metrics: ${RAW}`, `${T}[Prod] Metrics: ${PROGRESS_SEE_LOGS}`],
  [
    `${T}Pre-check: subscription 11111111-2222-3333-4444-555555555555 NOT accessible — ${RAW}. Verify SP has the Reader role on this subscription.`,
    `${T}Pre-check: subscription 11111111-2222-3333-4444-555555555555 NOT accessible — ${PROGRESS_SEE_LOGS}.`,
  ],
  [`${T}  Prod: BLOCKED — ${RAW}`, `${T}  Prod: BLOCKED — ${PROGRESS_SEE_LOGS}`],
  // A categorised-looking reason with provider text after it is not trusted.
  [`${T}  Prod: BLOCKED — other: ${RAW}`, `${T}  Prod: BLOCKED — ${PROGRESS_SEE_LOGS}`],
  // A raw head that contains a later marker cannot smuggle text past the first one.
  [`${T}[Prod] BGP data skipped: ${RAW} Metrics: other`, `${T}[Prod] BGP data skipped: ${PROGRESS_SEE_LOGS}`],
];

// Lines current discovery writes: fixed text only, shown unchanged.
const CURRENT_LINES = [
  `${T}[Prod] BGP data skipped (throttled)`,
  `${T}[Prod] NVA scan skipped (access_denied)`,
  `${T}[Prod] WARNING — vnets: access_denied`,
  `${T}[Prod] Metrics: throttled`,
  `${T}[Prod] Metrics: ${METRICS_SDK_MISSING}`,
  ...Object.entries(AZURE_BLOCK_REMEDIATION).map(
    ([category, remediation]) =>
      `${T}Pre-check: subscription 11111111-2222-3333-4444-555555555555 NOT accessible (${category}). ${remediation}`,
  ),
  ...Object.values(BLOCK_REASONS.azure).map((reason) => `${T}  Prod: BLOCKED — ${reason}`),
  `${T}  Prod: BLOCKED — ${BLOCK_REASONS.azure_all_collectors_failed}`,
  `${T}  Prod: BLOCKED — unknown error`,
  `${T}Assuming role arn:aws:iam::123456789012:role/CNADiscovery`,
  `${T}Discovery complete: 42 resources`,
];

describe("AZURE_BLOCK_REMEDIATION mirrors the backend", () => {
  it.each(Object.entries(BLOCK_REASONS.azure))("%s", (category, reason) => {
    expect(`${category}: ${AZURE_BLOCK_REMEDIATION[category]}`).toBe(reason);
  });
});

describe("displaySafeProgressLine (CORE #319)", () => {
  it.each(LEGACY_LINES)("redacts the provider text in %s", (line, shown) => {
    const out = displaySafeProgressLine(line);
    expectNoSentinel(out);
    expect(out).toBe(shown);
  });

  it.each(CURRENT_LINES)("shows a current line unchanged: %s", (line) => {
    expect(displaySafeProgressLine(line)).toBe(line);
  });
});

describe("displaySafeProgressLog (CORE #319)", () => {
  it("redacts every legacy line of a JSON log", () => {
    const shown = displaySafeProgressLog(JSON.stringify(LEGACY_LINES.map(([line]) => line)));
    expectNoSentinel(shown);
    expect(JSON.parse(shown ?? "[]")).toEqual(LEGACY_LINES.map(([, out]) => out));
  });

  it("returns a current log byte for byte", () => {
    const log = JSON.stringify(CURRENT_LINES);
    expect(displaySafeProgressLog(log)).toBe(log);
  });

  it("redacts a plain-text log line by line", () => {
    const shown = displaySafeProgressLog(LEGACY_LINES.map(([line]) => line).join("\n"));
    expectNoSentinel(shown);
    expect(shown).toBe(LEGACY_LINES.map(([, out]) => out).join("\n"));
    expect(displaySafeProgressLog(null)).toBeNull();
  });

  // CORE #319 review (PRRT_kwDOUbVS1c7HObEE): a multi-line exception message
  // continues on lines that do not start a new entry.
  it("redacts a plain-text entry's continuation lines with its tail", () => {
    const log = [
      `${T}[Prod] BGP data skipped: failed`,
      SENTINELS[1],
      `  ${SENTINELS[2]}`,
      CURRENT_LINES[0],
      `${T}[Prod] Discovery error`,
      `Traceback: ${SENTINELS[0]}`,
      CURRENT_LINES[1],
    ].join("\n");
    const shown = displaySafeProgressLog(log);
    expectNoSentinel(shown);
    expect(shown).toBe(
      [
        `${T}[Prod] BGP data skipped: ${PROGRESS_SEE_LOGS}`,
        CURRENT_LINES[0],
        `${T}[Prod] Discovery error`,
        PROGRESS_SEE_LOGS,
        CURRENT_LINES[1],
      ].join("\n"),
    );
  });

  it("redacts a multi-line JSON entry the same way", () => {
    const entries = [`${T}[Prod] BGP data skipped: failed\n${SENTINELS[1]}`, `${T}[Prod] Error\n${SENTINELS[0]}`];
    const shown = displaySafeProgressLog(JSON.stringify(entries));
    expectNoSentinel(shown);
    expect(JSON.parse(shown ?? "[]")).toEqual([
      `${T}[Prod] BGP data skipped: ${PROGRESS_SEE_LOGS}`,
      `${T}[Prod] Error\n${PROGRESS_SEE_LOGS}`,
    ]);
    expect(displaySafeProgressEntry(CURRENT_LINES[2])).toBe(CURRENT_LINES[2]);
  });

  // A continuation line that starts with "[" does not begin a new entry: only
  // the writer's "[hh:mm:ss UTC] " timestamp does.
  it("keeps a bracketed continuation line inside its entry", () => {
    const log = [`${T}[Prod] BGP data skipped: failed`, `[${SENTINELS[2]}]`, CURRENT_LINES[0]].join("\n");
    const shown = displaySafeProgressLog(log);
    expectNoSentinel(shown);
    expect(shown).toBe([`${T}[Prod] BGP data skipped: ${PROGRESS_SEE_LOGS}`, CURRENT_LINES[0]].join("\n"));
  });

  // CORE #319 review (PRRT_kwDOUbVS1c7HPIPr): the reviewer's exact case, a
  // bracketed continuation that is not the writer's timestamp.
  it("keeps the reviewer's bracketed RequestId continuation inside its entry", () => {
    const head = `${T}[Prod] BGP data skipped: failed`;
    const redacted = `${T}[Prod] BGP data skipped: ${PROGRESS_SEE_LOGS}`;
    const continuation = "[RequestId: SENTINEL-319]";
    const plain = displaySafeProgressLog([head, continuation, CURRENT_LINES[0]].join("\n"));
    expect(plain).not.toContain("SENTINEL-319");
    expect(plain).toBe([redacted, CURRENT_LINES[0]].join("\n"));
    const json = displaySafeProgressLog(JSON.stringify([`${head}\n${continuation}`, CURRENT_LINES[0]]));
    expect(json).not.toContain("SENTINEL-319");
    expect(JSON.parse(json ?? "[]")).toEqual([redacted, CURRENT_LINES[0]]);
  });

  it("does not show the contents of a non-string JSON entry", () => {
    const shown = displaySafeProgressLog(JSON.stringify([CURRENT_LINES[0], [SENTINELS[1]], { m: SENTINELS[0] }]));
    expectNoSentinel(shown);
    expect(JSON.parse(shown as string)).toEqual([CURRENT_LINES[0], PROGRESS_SEE_LOGS, PROGRESS_SEE_LOGS]);
  });

  it("returns a current plain-text log unchanged", () => {
    const log = CURRENT_LINES.join("\n");
    expect(displaySafeProgressLog(log)).toBe(log);
  });

  it("does not trust a BLOCKED reason naming an unknown collector", () => {
    const line = `${T}  Prod: BLOCKED — ${BLOCK_REASONS.azure.throttled} Affected collectors: RG-SECRET-319: throttled.`;
    expect(displaySafeProgressLine(line)).toBe(`${T}  Prod: BLOCKED — ${PROGRESS_SEE_LOGS}`);
  });
});

// errorMessage written by runs before PY-011 (str(exc)), and any other value
// that is not known to be fixed, next to the messages written today, which are
// shown unchanged.
const LEGACY_ERRORS = [
  RAW,
  `An error occurred (AccessDenied) when calling the AssumeRole operation: User: ${SENTINELS[0]} is not authorized`,
  `DefaultAzureCredential failed to retrieve a token. AADSTS700016: application SENTINEL-319 not found. ${SENTINELS[1]}`,
  `Code: ResourceGroupNotFound\nMessage: Resource group 'RG-SECRET-319' could not be found. ${SENTINELS[2]}`,
];
// Provider text with none of the usual provider shapes: no ARN, id or SDK name.
const UNSHAPED_PROVIDER_ERRORS = [
  "Resource 'kv-secret-prod' in group 'rg-finance' was not found",
  "other: Resource 'kv-secret-prod' in group 'rg-finance' was not found",
  "fetch failed",
];
const JOB_MESSAGES = JSON.parse(readFileSync(findFixture("discovery_job_error_messages.json"), "utf-8")) as {
  exact: string[];
  patterns: string[];
  aws_refusals: unknown;
  aws_credential_refusals: string[];
  aws_credential_mode_refused: string;
  aws_credential_modes: string[];
  aws_role_arn_pattern: string;
};
const ROLE = "arn:aws:iam::123456789012:role/CNADiscovery";
// Every AWS refusal and credential refusal template, filled in as the API writes it.
const AWS_REFUSAL_MESSAGES = Object.entries(AWS_REFUSALS).flatMap(([category, { messages, remediation }]) =>
  messages.flatMap((template) => {
    const text = `AWS discovery refused (${category}): ${template.split("{role}").join(ROLE)}`;
    return [text, `${text} Fix: ${remediation}`];
  }),
);
const CREDENTIAL_REFUSED_MESSAGES = [...AWS_CREDENTIAL_REFUSALS, AWS_CREDENTIAL_MODE_REFUSED].flatMap((body) =>
  AWS_CREDENTIAL_MODES.map((mode) => `Re-save this AWS credential on Cloud Credentials: ${body.split("{mode}").join(mode)}`),
);
const CURRENT_ERRORS = [
  ...JOB_MESSAGES.exact,
  ...AWS_REFUSAL_MESSAGES,
  ...CREDENTIAL_REFUSED_MESSAGES,
  // As the web stores a long credential refusal: bounded by summarizeErrorText.
  ...CREDENTIAL_REFUSED_MESSAGES.filter((m) => m.length > MAX_LEN).map((m) => summarizeErrorText(JSON.stringify({ detail: m }), "aws")),
  "AWS discovery refused (assume_role_denied): AssumeRole failed for arn:aws-us-gov:iam::123456789012:role/path/to/CNA+Scan@x: access denied.",
  // Role ARNs both credential validators accept (aws_credential_vectors.json).
  "AWS discovery refused (trust_probe_failed): Could not verify that arn:aws:iam::123456789012:role/team!network/Scanner requires the external ID; refusing to use it.",
  `AWS discovery refused (assume_role_denied): AssumeRole failed for arn:aws:iam::123456789012:role/${"p".repeat(510)}/${"n".repeat(64)}: access denied.`,
  "Discovery failed to start (API error 500).",
  "job is RUNNING, not QUEUED — it cannot be started again",
];

describe("displaySafeJobError (CORE #319)", () => {
  it.each(LEGACY_ERRORS)("never echoes legacy provider text: %s", (message) => {
    for (const cloud of ["azure", "aws"] as const) {
      const shown = displaySafeJobError(message, cloud);
      expectNoSentinel(shown);
      expect(shown).not.toContain("RG-SECRET-319");
    }
  });

  it.each(UNSHAPED_PROVIDER_ERRORS)("shows an unknown message as fixed text: %s", (message) => {
    for (const cloud of ["azure", "aws"] as const) {
      expect(displaySafeJobError(message, cloud)).toBe(JOB_ERROR_SEE_LOGS);
    }
  });

  it("maps legacy authorization text to the fixed advice", () => {
    expect(displaySafeJobError(RAW, "azure")).toMatch(/^Access denied by Azure/);
    expect(displaySafeJobError(LEGACY_ERRORS[3], "azure")).toBe(JOB_ERROR_SEE_LOGS);
  });

  it.each(CURRENT_ERRORS)("shows a current message unchanged: %s", (message) => {
    expect(displaySafeJobError(message, "azure")).toBe(message);
    expect(displaySafeJobError(message, "aws")).toBe(message);
  });

  it("an AWS refusal needs a known category", () => {
    expect(displaySafeJobError("AWS discovery refused (leak): Resource 'kv-secret-prod' was not found", "aws")).toBe(
      JOB_ERROR_SEE_LOGS,
    );
  });

  // CORE #319 review (PRRT_kwDOUbVS1c7HObEs): only whole writer templates.
  it.each([
    `Re-save this AWS credential on Cloud Credentials: ${SENTINELS[1]}`,
    "Re-save this AWS credential on Cloud Credentials: AWS credential mode LEAK-319 is not accepted by the API.",
    `${CREDENTIAL_REFUSED_MESSAGES[0]} ${SENTINELS[1]}`,
    `${CREDENTIAL_REFUSED_MESSAGES[1].slice(0, 80)}… ${SENTINELS[1]}`,
    `AWS discovery refused (assume_role_denied): ${SENTINELS[1]}`,
    `AWS discovery refused (assume_role_denied): AssumeRole failed for ${ROLE}: access denied. Fix: ${SENTINELS[1]}`,
    `AWS discovery refused (assume_role_denied): AssumeRole failed for ${ROLE}: access denied. ${SENTINELS[1]}`,
    `AWS discovery refused (assume_role_denied): AssumeRole failed for ${ROLE} ${SENTINELS[1]}: access denied.`,
    `AWS discovery refused (list_accounts_denied): ${SENTINELS[2]} may not call organizations:ListAccounts.`,
    `AWS discovery refused (own_account_refused): arn:aws:iam::12345:role/R is in this appliance's own AWS account; refusing to assume it.`,
    // Another category's remediation is not this one's.
    `AWS discovery refused (trust_probe_failed): Could not verify that ${ROLE} requires the external ID; refusing to use it. Fix: ${AWS_REFUSALS.assume_role_denied.remediation}`,
  ])("rejects refusal-shaped provider text: %s", (message) => {
    for (const cloud of ["azure", "aws"] as const) {
      const shown = displaySafeJobError(message, cloud);
      expect(shown).not.toBe(message);
      expectNoSentinel(shown);
    }
  });
});

// CORE #319 review (PRRT_kwDOUbVS1c7HPIQK): a refusal naming any role ARN the
// credential validators accept is shown; one naming a rejected ARN is not.
type Encoded = string | null | { repeat: string; count: number } | { concat: Encoded[] };
function expandVector(value: Encoded): string | null {
  if (value === null || typeof value === "string") return value;
  if ("repeat" in value) return value.repeat.repeat(value.count);
  return value.concat.map((part) => expandVector(part) ?? "").join("");
}
const ROLE_VECTORS = (
  JSON.parse(readFileSync(findFixture("aws_credential_vectors.json"), "utf-8")) as {
    role_arns: Array<{ value: Encoded; ok: boolean }>;
  }
).role_arns.map(({ value, ok }) => [expandVector(value) ?? "", ok] as const);

describe("AWS refusals name any valid role ARN (CORE #319)", () => {
  it.each(ROLE_VECTORS)("%s → shown: %s", (arn, ok) => {
    expect(parseAwsRoleArn(arn) !== null).toBe(ok);
    for (const [category, { messages, remediation }] of Object.entries(AWS_REFUSALS)) {
      for (const template of messages.filter((m) => m.includes("{role}"))) {
        const message = `AWS discovery refused (${category}): ${template.split("{role}").join(arn)}`;
        for (const text of [message, `${message} Fix: ${remediation}`]) {
          expect(displaySafeJobError(text, "aws") === text).toBe(ok);
        }
      }
    }
  });

  it("includes the reviewer's role ARN", () => {
    const arn = "arn:aws:iam::123456789012:role/team!network/Scanner";
    expect(ROLE_VECTORS).toContainEqual([arn, true]);
    const message = `AWS discovery refused (assume_role_denied): AssumeRole failed for ${arn}: access denied.`;
    expect(displaySafeJobError(message, "aws")).toBe(message);
  });

  it("rejects a long adversarial path quickly", () => {
    const arn = `arn:aws:iam::123456789012:role/${"a/".repeat(300)}${"r".repeat(70)}`;
    const message = `AWS discovery refused (assume_role_denied): AssumeRole failed for ${arn}: access denied.`;
    const started = performance.now();
    expect(displaySafeJobError(message, "aws")).not.toBe(message);
    expect(performance.now() - started).toBeLessThan(250);
  });
});

describe("the errorMessage allow-list mirrors the writers (CORE #319)", () => {
  // CORE #319 review (PRRT_kwDOUbVS1c7HPIQ0): BearerTokenMiddleware's 401 body,
  // stored by the web dispatch through sanitizeBackendDetail.
  it("allows the bearer-token middleware's detail as the web stores it", () => {
    const source = readFileSync(join(process.cwd(), "..", "cna-api", "auth.py"), "utf-8");
    const detail = /JSONResponse\(\{"detail": "([^"]+)"\}, status_code=401\)/.exec(source)?.[1];
    expect(detail).toBe("unauthorized");
    // The body Starlette's JSONResponse sends, as startFailureMessage receives it.
    const stored = sanitizeBackendDetail(JSON.stringify({ detail }), "Discovery failed to start (API error 401).", "azure");
    expect(stored).toBe(detail);
    for (const cloud of ["azure", "aws"] as const) {
      expect(displaySafeJobError(stored, cloud)).toBe(stored);
    }
  });

  it("matches the shared fixture", () => {
    expect([...FIXED_JOB_ERRORS].sort()).toEqual([...JOB_MESSAGES.exact].sort());
    expect(FIXED_JOB_ERROR_PATTERNS.map((p) => p.source)).toEqual(JOB_MESSAGES.patterns);
    expect(AWS_REFUSALS).toEqual(JOB_MESSAGES.aws_refusals);
    expect(AWS_CREDENTIAL_REFUSALS).toEqual(JOB_MESSAGES.aws_credential_refusals);
    expect(AWS_CREDENTIAL_MODE_REFUSED).toBe(JOB_MESSAGES.aws_credential_mode_refused);
    expect([...AWS_CREDENTIAL_MODES]).toEqual(JOB_MESSAGES.aws_credential_modes);
    expect(AWS_ROLE_ARN_PATTERN).toBe(JOB_MESSAGES.aws_role_arn_pattern);
  });

  it("allows every message the web reaper writes", () => {
    for (const message of [
      DISCOVERY_INTERRUPTED_MESSAGE,
      DISCOVERY_NEVER_STARTED_MESSAGE,
      DISCOVERY_UNREACHABLE_MESSAGE,
      DISCOVERY_CREDENTIAL_UNREADABLE_MESSAGE,
    ]) {
      expect(FIXED_JOB_ERRORS.has(message)).toBe(true);
    }
  });

  // CORE #324: a thrown /discovery/start error is stored as the fixed constant, never err.message.
  it("never stores a thrown error's text through failQueuedJob", () => {
    const source = readFileSync(
      join(process.cwd(), "app", "(dashboard)", "engagements", "[id]", "discovery", "actions.ts"),
      "utf-8",
    );
    expect(source).toMatch(/failQueuedJob\(job\.id, DISCOVERY_UNREACHABLE_MESSAGE\)/);
    // Every failQueuedJob reason is a literal, the fixed constant, or a value
    // built by startFailureMessage / startFailureReason — never an error's text.
    const calls = [...source.matchAll(/failQueuedJob\(/g)].length;
    const reasons = [...source.matchAll(/failQueuedJob\([^,]+, ([^)]+)\)/g)].map((m) => m[1].trim());
    expect(reasons).toHaveLength(calls);
    for (const reason of reasons) {
      expect(reason).toMatch(/^(?:"[^"]+"|DISCOVERY_UNREACHABLE_MESSAGE|DISCOVERY_CREDENTIAL_UNREADABLE_MESSAGE|message|reason)$/);
    }
    expect(source).toMatch(/const message = startFailureMessage\(/);
    expect(source).toMatch(/const reason = startFailureReason\(r\.reason\);/);
    // The payload (decrypt) is built outside the request try in both paths, so an
    // unreadable credential is never reported as an unreachable service.
    expect(source).not.toMatch(/body: JSON\.stringify\(buildStartPayload/);
    expect(source.match(/body: payload,/g)).toHaveLength(2);
  });

  // CORE #324: the status slot of start_discovery's 409 detail is the Prisma enum, nothing wider.
  it("limits the 'job is …, not QUEUED' slot to the DiscoveryJobStatus enum", () => {
    const schema = readFileSync(join(process.cwd(), "prisma", "schema.prisma"), "utf-8");
    const body = /enum DiscoveryJobStatus \{([^}]*)\}/.exec(schema)?.[1];
    expect(body).toBeDefined();
    const values = (body as string).split(/\s+/).filter((t) => /^[A-Z_]+$/.test(t));
    expect([...DISCOVERY_JOB_STATUSES]).toEqual(values);
    for (const status of values) {
      const message = `job is ${status}, not QUEUED — it cannot be started again`;
      expect(displaySafeJobError(message, "azure")).toBe(message);
    }
    for (const forged of ["RG_SECRET_324", "ACCOUNT_123456789012", "QUEUEDX"]) {
      const message = `job is ${forged}, not QUEUED — it cannot be started again`;
      expect(displaySafeJobError(message, "azure")).not.toContain(forged);
    }
  });

  it("allows every literal the discovery actions store with failQueuedJob", () => {
    const source = readFileSync(
      join(process.cwd(), "app", "(dashboard)", "engagements", "[id]", "discovery", "actions.ts"),
      "utf-8",
    );
    const busy = /const DISCOVERY_BUSY_MESSAGE = "([^"]+)";/.exec(source)?.[1];
    expect(busy).toBeDefined();
    const literals = [...source.matchAll(/failQueuedJob\([^,]+, "([^"]+)"\)/g)].map((m) => m[1]);
    expect(literals.length).toBeGreaterThan(0);
    const fallback = /`(Discovery failed to start \(API error )\$\{status\}(\)\.)`/.exec(source);
    expect(fallback).not.toBeNull();
    for (const message of [busy as string, ...literals, `${fallback?.[1]}503${fallback?.[2]}`]) {
      expect(displaySafeJobError(message, "azure")).toBe(message);
    }
  });
});

const legacyJob = {
  id: "job-1",
  engagementId: "eng-1",
  status: "FAILED",
  startedAt: null,
  completedAt: null,
  findingsCount: 0,
  errorMessage: RAW,
  progressLog: JSON.stringify([...LEGACY_LINES.map(([line]) => line), ...CURRENT_LINES]),
  credentialId: "cred-1",
  cancelRequestedAt: null,
  heartbeatAt: new Date(),
  createdAt: new Date(),
  topologyJson: null,
  updatedAt: new Date(),
};

beforeEach(() => {
  vi.resetAllMocks();
  mocks.requireSession.mockResolvedValue({ userId: "u1" });
  mocks.authorize.mockResolvedValue({ ok: true, userId: "u1" });
  mocks.requireEngagement.mockResolvedValue(undefined);
  mocks.jobUpdateMany.mockResolvedValue({ count: 0 });
  mocks.engagementFindUnique.mockResolvedValue({ id: "eng-1", members: [] });
  mocks.credentialFindMany.mockResolvedValue([]);
  mocks.jobFindMany.mockResolvedValue([legacyJob]);
  mocks.jobFindUnique.mockResolvedValue(legacyJob);
});

function findPanelProps(node: ReactNode): { jobs: Array<{ errorMessage: string | null; progressLog: string | null }> } | null {
  if (!node || typeof node !== "object") return null;
  if (Array.isArray(node)) {
    for (const child of node) {
      const found = findPanelProps(child);
      if (found) return found;
    }
    return null;
  }
  const element = node as ReactElement<{ children?: ReactNode; jobs?: unknown }>;
  if (element.type === ConnectionsPanel) return element.props as never;
  return findPanelProps(element.props?.children);
}

describe("legacy job rows reach the browser redacted (CORE #319)", () => {
  it("connections page props", async () => {
    const tree = await ConnectionsPage({ params: Promise.resolve({ id: "eng-1" }) });
    const props = findPanelProps(tree);
    expect(props).not.toBeNull();
    const serialized = JSON.stringify(props?.jobs);
    expectNoSentinel(serialized);
    const lines = JSON.parse(props?.jobs[0].progressLog ?? "[]") as string[];
    expect(lines.slice(LEGACY_LINES.length)).toEqual(CURRENT_LINES);
  });

  it("GET /api/discovery-jobs/[jobId] JSON", async () => {
    const res = await GET(new Request("http://x/api/discovery-jobs/job-1"), { params: Promise.resolve({ jobId: "job-1" }) });
    const text = await res.text();
    expectNoSentinel(text);
    const body = JSON.parse(text) as { progressLog: string };
    expect((JSON.parse(body.progressLog) as string[]).slice(LEGACY_LINES.length)).toEqual(CURRENT_LINES);
  });
});
