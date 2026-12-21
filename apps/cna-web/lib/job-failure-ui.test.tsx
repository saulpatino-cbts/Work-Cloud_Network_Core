import { readFileSync } from "node:fs";
import { join } from "node:path";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

// CORE #164 (T-706) UI review findings:
// - PRRT_kwDOUbVS1c7HH4C7: the discovery Cancel button must stay clickable
//   while a cancel request is pending (aria-busy, not disabled).
// - PRRT_kwDOUbVS1c7HH4ET: the reaper's "interrupted" reason must be shown by
//   both deliverable failure UIs.

vi.mock("react", async (importOriginal) => {
  const actual = await importOriginal<typeof import("react")>();
  // Render the Cancel button as if its transition were in flight.
  return { ...actual, useTransition: () => [true, (fn: () => void) => fn()] };
});
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn() }) }));
vi.mock("@/app/(dashboard)/engagements/[id]/discovery/actions", () => ({
  cancelDiscovery: vi.fn(), startDiscovery: vi.fn(), startAllDiscovery: vi.fn(),
}));
vi.mock("@/app/(dashboard)/engagements/[id]/cloud-credentials/actions", () => ({ deleteCloudCredential: vi.fn() }));
vi.mock("@/app/(dashboard)/engagements/[id]/deliverables/actions", () => ({ getDeliverableProgress: vi.fn() }));

import { CancelDiscoveryButton } from "@/app/(dashboard)/engagements/[id]/connections/connections-panel";
import { DeliverableProgressView } from "@/app/(dashboard)/engagements/[id]/deliverables/deliverable-progress";
import { CANCEL_PENDING_LABEL } from "./discovery-cancel-label";
import { FATAL_STEP_ID, INTERRUPTED_STEP_ID, generationFailureMessage } from "./deliverable-failure";

const job = {
  id: "job-1", status: "RUNNING", startedAt: null, completedAt: null, findingsCount: 0,
  errorMessage: null, progressLog: null, credentialId: "cred-a", cancelRequestedAt: null,
} as const;

describe("CancelDiscoveryButton while a cancel is in flight", () => {
  it("is not disabled, is aria-busy, and keeps the pending label", () => {
    const html = renderToStaticMarkup(<CancelDiscoveryButton job={job} />);
    expect(html).toContain("<button");
    expect(html).not.toMatch(/\bdisabled\b/);
    expect(html).toContain('aria-busy="true"');
    expect(html).toContain(CANCEL_PENDING_LABEL);
  });
});

const interrupted = { stepId: INTERRUPTED_STEP_ID, label: "Generation was interrupted — generate again.", status: "failed" as const };
const fatal = { stepId: FATAL_STEP_ID, label: "Generation failed: boom", status: "failed" as const };

describe("generationFailureMessage", () => {
  it("prefers the interrupted reason, then the fatal reason, then the fallback", () => {
    expect(generationFailureMessage([fatal, interrupted], "fb")).toBe(interrupted.label);
    expect(generationFailureMessage([fatal], "fb")).toBe(fatal.label);
    expect(generationFailureMessage([], "fb")).toBe("fb");
  });
});

describe("failure UIs show the interrupted reason", () => {
  it("DeliverableProgressView renders the reaper's interrupted label for a FAILED row", () => {
    const html = renderToStaticMarkup(<DeliverableProgressView status="FAILED" steps={[interrupted]} />);
    expect(html).toContain(interrupted.label);
    expect(html).not.toContain("delete and regenerate");
  });

  it("the interactive-assessment button derives its failure text from the shared helper", () => {
    const src = readFileSync(
      join(__dirname, "../app/(dashboard)/engagements/[id]/presentation/_components/create-assessment-button.tsx"),
      "utf8",
    );
    expect(src).toContain("generationFailureMessage(");
    expect(src).not.toMatch(/stepId\s*===\s*["']fatal["']/);
  });
});
