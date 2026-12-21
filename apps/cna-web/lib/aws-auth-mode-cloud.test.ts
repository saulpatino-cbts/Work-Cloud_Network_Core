import { existsSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";

/**
 * PR #307 review: the appliance-identity gate is a direct comparison — trim,
 * then case-sensitive `aws` — and never borrows the general AI-engine
 * normaliser. The normaliser is replaced here with one that case-folds (the
 * failure mode the review described), so every shared vector row ("AWS" and
 * "Aws" included) proves both helpers ignore it.
 */

vi.mock("@/lib/ai-engine-rules", () => ({
  normalizeApplianceCloud: (value: string | null | undefined) =>
    (value ?? "").trim().toLowerCase() === "aws" ? "aws" : "azure",
}));

import { applianceCloudIsAws, serverApplianceCloud } from "@/lib/aws-auth-mode";

type Encoded = string | null | { repeat: string; count: number } | { concat: Encoded[] };
type CloudRow = { value: Encoded; is_aws: boolean };

const FIXTURE = join("tests", "fixtures", "aws_credential_vectors.json");

function findFixture(): string {
  let dir = __dirname;
  for (;;) {
    const candidate = join(dir, FIXTURE);
    if (existsSync(candidate)) return candidate;
    const parent = dirname(dir);
    if (parent === dir) throw new Error(`Shared vectors not found: ${FIXTURE}`);
    dir = parent;
  }
}

function expand(value: Encoded): string | null {
  if (value === null || typeof value === "string") return value;
  if ("repeat" in value) return value.repeat.repeat(value.count);
  return value.concat.map((part) => expand(part) ?? "").join("");
}

const ROWS = (
  JSON.parse(readFileSync(findFixture(), "utf-8")) as { appliance_cloud: CloudRow[] }
).appliance_cloud;
const CASES = ROWS.map((r) => [JSON.stringify(r.value), r] as const);

describe("appliance-identity cloud gate is a direct trimmed exact comparison", () => {
  const original = process.env.CNA_APPLIANCE_CLOUD;
  afterEach(() => {
    if (original === undefined) delete process.env.CNA_APPLIANCE_CLOUD;
    else process.env.CNA_APPLIANCE_CLOUD = original;
  });

  it("the shared vectors include the case variants this guards", () => {
    expect(ROWS).toContainEqual({ value: "AWS", is_aws: false });
    expect(ROWS).toContainEqual({ value: "Aws", is_aws: false });
  });

  it.each(CASES)("applianceCloudIsAws(%s)", (_n, row) => {
    expect(applianceCloudIsAws(expand(row.value))).toBe(row.is_aws);
  });

  it.each(CASES)("serverApplianceCloud() with CNA_APPLIANCE_CLOUD=%s", (_n, row) => {
    const value = expand(row.value);
    if (value === null) delete process.env.CNA_APPLIANCE_CLOUD;
    else process.env.CNA_APPLIANCE_CLOUD = value;
    expect(serverApplianceCloud()).toBe(row.is_aws ? "aws" : "azure");
  });
});
