import type { ReactElement, ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// CORE #164 (T-706) round-7 review findings, driven through the real client
// components with React's hooks replaced by recorders (no DOM in this suite):
// - PRRT_kwDOUbVS1c7HKO_M: the bulk-discover notice is shown even when no
//   credential was already running (it carries partial-failure counts).
// - PRRT_kwDOUbVS1c7HKPAC: when the deliverable row is gone, the progress
//   poller stops and refreshes instead of spinning forever; a request error
//   keeps polling.

const hooks = vi.hoisted(() => ({
  setters: [] as ReturnType<typeof vi.fn>[],
  effects: [] as (() => void | (() => void))[],
  refresh: vi.fn(),
  getProgress: vi.fn(),
  startAll: vi.fn(),
}));

vi.mock("react", async (importOriginal) => {
  const actual = await importOriginal<typeof import("react")>();
  return {
    ...actual,
    useState: <T,>(init: T | (() => T)) => {
      const setter = vi.fn();
      hooks.setters.push(setter);
      return [typeof init === "function" ? (init as () => T)() : init, setter];
    },
    useEffect: (fn: () => void | (() => void)) => { hooks.effects.push(fn); },
    // Run the transition body immediately; the test awaits its promise via flush().
    useTransition: () => [false, (fn: () => unknown) => { void fn(); }],
  };
});
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: hooks.refresh }) }));
vi.mock("@/app/(dashboard)/engagements/[id]/discovery/actions", () => ({
  cancelDiscovery: vi.fn(), startDiscovery: vi.fn(), startAllDiscovery: hooks.startAll,
}));
vi.mock("@/app/(dashboard)/engagements/[id]/cloud-credentials/actions", () => ({ deleteCloudCredential: vi.fn() }));
vi.mock("@/app/(dashboard)/engagements/[id]/deliverables/actions", () => ({ getDeliverableProgress: hooks.getProgress }));

import { BulkDiscoverButton } from "@/app/(dashboard)/engagements/[id]/connections/connections-panel";
import {
  DeliverableProgress, progressPollOutcome,
} from "@/app/(dashboard)/engagements/[id]/deliverables/deliverable-progress";

const POLL_MS = 3_000;
const flush = async () => { for (let i = 0; i < 10; i += 1) await Promise.resolve(); };

beforeEach(() => {
  hooks.setters.length = 0;
  hooks.effects.length = 0;
  hooks.refresh.mockReset();
  hooks.getProgress.mockReset();
  hooks.startAll.mockReset();
  vi.useFakeTimers();
});
afterEach(() => { vi.useRealTimers(); });

function findButton(node: ReactNode): ReactElement<{ onClick: () => void }> | null {
  if (!node || typeof node !== "object") return null;
  if (Array.isArray(node)) {
    for (const child of node) {
      const found = findButton(child);
      if (found) return found;
    }
    return null;
  }
  const el = node as ReactElement<{ children?: ReactNode; onClick?: () => void }>;
  if (el.type === "button") return el as ReactElement<{ onClick: () => void }>;
  return findButton(el.props?.children);
}

describe("bulk discover notice (PRRT_kwDOUbVS1c7HKO_M)", () => {
  it("shows the returned message even when nothing was already running", async () => {
    const message = "Started 1 discovery job(s). 1 credential(s) could not be queued — try again.";
    hooks.startAll.mockResolvedValue({ started: 1, alreadyRunning: 0, message });
    const tree = BulkDiscoverButton({ engagementId: "eng-1", allHaveRun: true, noneHaveRun: false, anyActive: false });
    findButton(tree)?.props.onClick();
    await flush();
    const received = hooks.setters.flatMap((s) => s.mock.calls.map(([v]) => v));
    expect(received).toContain(message);
    expect(hooks.refresh).toHaveBeenCalled();
  });
});

describe("progressPollOutcome (pure)", () => {
  it("retries on a request error, stops on a missing row, ends on a terminal status", () => {
    expect(progressPollOutcome({ ok: false })).toBe("retry");
    expect(progressPollOutcome({ ok: true, progress: null })).toBe("gone");
    expect(progressPollOutcome({ ok: true, progress: { status: "FAILED", steps: [] } })).toBe("terminal");
    expect(progressPollOutcome({ ok: true, progress: { status: "RUNNING", steps: [] } })).toBe("continue");
  });
});

describe("DeliverableProgress poller (PRRT_kwDOUbVS1c7HKPAC)", () => {
  function startPolling() {
    DeliverableProgress({ deliverableId: "d-1" });
    expect(hooks.effects).toHaveLength(1);
    return hooks.effects[0]();
  }

  it("stops polling and refreshes once the row is gone", async () => {
    hooks.getProgress.mockResolvedValue(null);
    startPolling();
    await flush();
    expect(hooks.refresh).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(POLL_MS * 3);
    expect(hooks.getProgress).toHaveBeenCalledTimes(1); // no further polls
  });

  it("keeps polling through transient request errors", async () => {
    hooks.getProgress.mockRejectedValue(new Error("network"));
    startPolling();
    await flush();
    await vi.advanceTimersByTimeAsync(POLL_MS * 2);
    expect(hooks.getProgress).toHaveBeenCalledTimes(3);
    expect(hooks.refresh).not.toHaveBeenCalled();
  });

  it("keeps polling while generating, then stops on a terminal status", async () => {
    hooks.getProgress
      .mockResolvedValueOnce({ status: "RUNNING", steps: [] })
      .mockResolvedValue({ status: "COMPLETED", steps: [] });
    startPolling();
    await flush();
    expect(hooks.refresh).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(POLL_MS);
    expect(hooks.refresh).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(POLL_MS * 2);
    expect(hooks.getProgress).toHaveBeenCalledTimes(2);
  });
});
