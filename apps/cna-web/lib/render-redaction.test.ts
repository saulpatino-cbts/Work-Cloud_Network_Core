import { existsSync, readdirSync, readFileSync } from "node:fs";
import { dirname, join, relative } from "node:path";
import { describe, expect, it } from "vitest";

import {
  BLOCKED_FINDING_CAUSES,
  BLOCKED_FINDING_DESCRIPTION,
  BLOCKED_FINDING_LEGACY_DESCRIPTION,
  BLOCKED_FINDING_MISSING_REASON,
  BLOCKED_FINDING_UNKNOWN_REASON,
  blockedFindingPromptDescription,
  displaySafeFindingDescription,
} from "./discovery-block";
import {
  BLOCK_REASON_SEE_LOGS,
  DISCOVERY_REASON_CATEGORIES,
  rebuiltBlockReason,
  summarizeBlockReason,
  summarizeErrorText,
} from "./summarize-error";

// CORE #319: rows a discovery run wrote before CORE #312 can hold raw provider
// error text. Every page renders blocked findings through
// displaySafeFindingDescription and the inventory renders block_reason through
// summarizeBlockReason, so none of these provider-shaped sentinels reach a page.
const SENTINELS = [
  "arn:aws:iam::999988887777:role/Leak319",
  "RequestId: 5e1f-SENTINEL-319",
  "/subscriptions/0000-sentinel-319/resourceGroups/RG-SECRET-319",
];
const RAW_PROVIDER_TEXT = `The client 'spn-319' with object id 'SENTINEL-319' does not have permission on ${SENTINELS.join(" ")}`;
const BLOCKED_TITLE = "Discovery blocked for subscription 'Prod'";
// The template apps/cna-api wrote before CORE #312, with the raw reason inlined.
const LEGACY_DESCRIPTION = `The service principal lacks permissions to discover subscription sub-1. Reason: ${RAW_PROVIDER_TEXT}. Network topology is unknown for this subscription.`;

function expectNoSentinel(text: string): void {
  for (const sentinel of [...SENTINELS, "SENTINEL-319", "spn-319"]) expect(text).not.toContain(sentinel);
}

describe("displaySafeFindingDescription (CORE #319)", () => {
  it("replaces a legacy blocked description that carries provider text", () => {
    const shown = displaySafeFindingDescription(BLOCKED_TITLE, LEGACY_DESCRIPTION);
    expectNoSentinel(shown);
    expect(shown).toBe(blockedFindingPromptDescription(BLOCKED_FINDING_UNKNOWN_REASON));
  });

  it("keeps only the category of an earlier categorised description", () => {
    const shown = displaySafeFindingDescription(BLOCKED_TITLE, `… Reason: throttled: ${RAW_PROVIDER_TEXT}. Network topology is unknown.`);
    expectNoSentinel(shown);
    expect(shown).toBe(blockedFindingPromptDescription("throttled"));
  });

  it("does not trust a current-looking prefix followed by provider text on another line", () => {
    const tampered = `Discovery could not read subscription sub-1. Reason category: other. x\n${RAW_PROVIDER_TEXT} Network topology is unknown for this subscription.`;
    const shown = displaySafeFindingDescription(BLOCKED_TITLE, tampered);
    expectNoSentinel(shown);
    expect(shown).toBe(blockedFindingPromptDescription("other"));
  });

  it("shows a current blocked description unchanged", () => {
    const current =
      "Discovery could not read subscription 11111111-2222-3333-4444-555555555555. Reason category: auth_failed. Azure rejected the discovery credential. Network topology is unknown for this subscription.";
    expect(displaySafeFindingDescription(BLOCKED_TITLE, current)).toBe(current);
  });

  it("leaves normal findings unchanged, even when they quote resource ids", () => {
    const description = "NSG on /subscriptions/abc/resourceGroups/rg-app allows RDP (3389) from Internet.";
    expect(displaySafeFindingDescription("NSG allows RDP from Internet", description)).toBe(description);
    expect(displaySafeFindingDescription("Untitled", null)).toBe("");
  });
});

describe("summarizeBlockReason (CORE #319)", () => {
  it.each(["azure", "aws"] as const)("never echoes a legacy free-text %s reason", (cloud) => {
    const shown = summarizeBlockReason(`ResourceNotFound: ${SENTINELS.join(" ")}\nraw details`, cloud);
    expectNoSentinel(shown);
    expect(shown).toBe(BLOCK_REASON_SEE_LOGS);
  });

  it("never echoes a legacy JSON error body", () => {
    const shown = summarizeBlockReason(JSON.stringify({ error: { message: `Conflict ${SENTINELS[0]}` } }));
    expectNoSentinel(shown);
    expect(shown).toBe(BLOCK_REASON_SEE_LOGS);
  });

  it("maps legacy authorization text to the fixed advice, without the text", () => {
    const azure = summarizeBlockReason(`AuthorizationFailed: ${RAW_PROVIDER_TEXT}`, "azure");
    expectNoSentinel(azure);
    expect(azure).toMatch(/^Access denied by Azure/);
    const aws = summarizeBlockReason(`AccessDenied: ${RAW_PROVIDER_TEXT}`, "aws");
    expectNoSentinel(aws);
    expect(aws).toMatch(/^Access denied by AWS/);
  });

  it("falls back to the generic text for a missing reason", () => {
    expect(summarizeBlockReason(null)).toBe(BLOCK_REASON_SEE_LOGS);
    expect(summarizeBlockReason("  ")).toBe(BLOCK_REASON_SEE_LOGS);
  });

  it.each(DISCOVERY_REASON_CATEGORIES.filter((c) => c !== "access_denied"))(
    "shows a categorised %s reason's fixed remediation",
    (category) => {
      const reason = rebuiltBlockReason(category, "azure");
      expect(summarizeBlockReason(reason, "azure")).toBe(reason);
      // A remediation the backend never writes is rebuilt, not echoed.
      expect(summarizeBlockReason(`${category}: Re-run discovery later.`, "azure")).toBe(reason);
    },
  );

  it("keeps summarizeErrorText's readable first line for backend error details", () => {
    expect(summarizeErrorText("Discovery failed to start: credential not found\ntrace")).toBe(
      "Discovery failed to start: credential not found",
    );
  });
});

// Wiring guard: the engagement pages render finding descriptions and
// block_reason only through the helpers above. findings-client.tsx renders the
// FindingItem description that findings/page.tsx already made display-safe on
// the server, so the raw text never reaches the client bundle either.
const ENGAGEMENT_PAGES = join(process.cwd(), "app", "(dashboard)", "engagements", "[id]");
// A JSX expression; a `${f.description}` template literal (keyword classifiers) is not rendered.
const RAW_DESCRIPTION_RENDER = /(?<!\$)\{\s*f\.description\s*\}/;
const RAW_BLOCK_REASON_RENDER = /summarizeErrorText\([^)]*block_reason/;
const CLIENT_RENDERS_SANITIZED_ITEMS = join("findings", "findings-client.tsx");

function pageSources(dir: string): Array<[string, string]> {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry): Array<[string, string]> => {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) return pageSources(path);
    return entry.name.endsWith(".tsx") ? [[relative(ENGAGEMENT_PAGES, path), readFileSync(path, "utf-8")]] : [];
  });
}

describe("engagement pages render stored discovery text only through the display helpers", () => {
  const sources = pageSources(ENGAGEMENT_PAGES);

  it.each(sources.filter(([path]) => path !== CLIENT_RENDERS_SANITIZED_ITEMS))("%s renders no raw finding description", (_path, source) => {
    expect(source).not.toMatch(RAW_DESCRIPTION_RENDER);
  });

  it.each(sources)("%s renders no raw block_reason", (_path, source) => {
    expect(source).not.toMatch(RAW_BLOCK_REASON_RENDER);
  });

  it("findings/page.tsx hands the client display-safe descriptions", () => {
    const page = sources.find(([path]) => path === join("findings", "page.tsx"))?.[1] ?? "";
    expect(page).toContain("description: displaySafeFindingDescription(f.title, f.description)");
  });

  it("the inventory renders block_reason through summarizeBlockReason", () => {
    const page = sources.find(([path]) => path === join("inventory", "page.tsx"))?.[1] ?? "";
    expect(page.match(/summarizeBlockReason\(s\.block_reason, applianceCloud\)/g)).toHaveLength(2);
  });
});

// ─── Shared vectors (tests/fixtures/blocked_finding_descriptions.json) ─────
// The blocked-subscription descriptions apps/cna-api writes, pinned against the
// Python constants by tests/unit/test_render_redaction.py. A description is shown
// as is only when it is exactly one of them (CORE #319 review L2).
type BlockedDescriptionVectors = {
  template: string;
  causes: Record<string, string>;
  legacy_template: string;
  legacy_reasons: string[];
  accepted: string[];
  rejected: string[];
};

function findSharedVectors(name: string): string {
  let dir = process.cwd();
  for (;;) {
    const candidate = join(dir, "tests", "fixtures", name);
    if (existsSync(candidate)) return candidate;
    const parent = dirname(dir);
    if (parent === dir) throw new Error(`Shared vectors not found: ${name}`);
    dir = parent;
  }
}

const DESCRIPTIONS = JSON.parse(
  readFileSync(findSharedVectors("blocked_finding_descriptions.json"), "utf-8"),
) as BlockedDescriptionVectors;

describe("blocked finding descriptions match the backend (CORE #319 L2)", () => {
  it("mirrors the backend templates and fixed fields", () => {
    expect(BLOCKED_FINDING_DESCRIPTION).toBe(DESCRIPTIONS.template);
    expect(BLOCKED_FINDING_CAUSES).toEqual(DESCRIPTIONS.causes);
    expect(BLOCKED_FINDING_LEGACY_DESCRIPTION).toBe(DESCRIPTIONS.legacy_template);
    expect([BLOCKED_FINDING_MISSING_REASON, BLOCKED_FINDING_UNKNOWN_REASON]).toEqual(DESCRIPTIONS.legacy_reasons);
  });

  it.each(DESCRIPTIONS.accepted)("shows %s unchanged", (description) => {
    expect(displaySafeFindingDescription(BLOCKED_TITLE, description)).toBe(description);
  });

  it.each(DESCRIPTIONS.rejected)("rebuilds %s from fixed text", (description) => {
    const shown = displaySafeFindingDescription(BLOCKED_TITLE, description);
    expect(shown).not.toBe(description);
    expectNoSentinel(shown);
    expect(shown).not.toContain("999988887777");
  });
});