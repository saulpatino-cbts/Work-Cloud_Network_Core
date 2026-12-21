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
    expect(egressAckFeedback("set", SET, null)).toBe(SET);
  });

  it("shows the withdraw result after the form flips to record", () => {
    expect(egressAckFeedback("clear", null, CLEAR)).toBe(CLEAR);
  });

  it("shows the record error, e.g. a stale configuration", () => {
    const stale: Feedback = { error: "changed since this page loaded" };
    expect(egressAckFeedback("set", stale, CLEAR)).toBe(stale);
  });

  it("shows nothing before any submission", () => {
    expect(egressAckFeedback(null, SET, CLEAR)).toBeNull();
  });
});
