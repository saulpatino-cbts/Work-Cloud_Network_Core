import { describe, expect, it } from "vitest";

import { egressAckFeedback } from "../app/(dashboard)/admin/ai-engine/egress-ack-feedback";

// CORE #179: after "Record acknowledgement" succeeds the page revalidates and
// the form flips to "Withdraw"; selecting feedback by the acknowledged flag hid
// the success message. Feedback follows the last submitted action instead.

type Feedback = { success?: string; error?: string } | null;

const SET: Feedback = { success: "Data-egress acknowledgement recorded." };
const CLEAR: Feedback = { success: "Acknowledgement withdrawn." };

describe("egressAckFeedback", () => {
  it("shows the record result after the form flips to withdraw", () => {
    expect(egressAckFeedback("set", SET, null, true)).toBe(SET);
  });

  it("shows the withdraw result after the form flips to record", () => {
    expect(egressAckFeedback("clear", null, CLEAR, false)).toBe(CLEAR);
  });

  it("shows the record error, e.g. a stale configuration", () => {
    const stale: Feedback = { error: "changed since this page loaded" };
    expect(egressAckFeedback("set", stale, CLEAR, false)).toBe(stale);
  });

  it("hides a record success once a key change withdraws the acknowledgement (PR #305 review)", () => {
    expect(egressAckFeedback("set", SET, null, false)).toBeNull();
  });

  it("hides a withdraw success once the page shows an acknowledgement again", () => {
    expect(egressAckFeedback("clear", null, CLEAR, true)).toBeNull();
  });

  it("keeps the last action's error whatever the acknowledged state", () => {
    const failed: Feedback = { error: "Could not withdraw the acknowledgement." };
    expect(egressAckFeedback("clear", null, failed, true)).toBe(failed);
    expect(egressAckFeedback("set", failed, null, true)).toBe(failed);
  });

  it("shows nothing before any submission", () => {
    expect(egressAckFeedback(null, SET, CLEAR, false)).toBeNull();
  });
});
