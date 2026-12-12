import { describe, expect, it } from "vitest";
import {
  LOGGABLE_REQUEST_HEADERS,
  MAX_LOGGED_HEADER_VALUE_LENGTH,
  NEVER_LOGGED_REQUEST_HEADERS,
  TRUNCATION_MARKER,
  safeRequestHeaders,
} from "./log-redaction";

/**
 * CORE #219. The AWS appliance's CloudFront stamps an origin-verify secret on
 * every origin request and the ALB cannot strip it, so the value reaches this
 * container on every request. These tests prove the redaction works, not
 * merely that today's code happens not to log it.
 */

/** The live secret in every case below. Must never appear in any output. */
const ORIGIN_VERIFY_SECRET = "0f3b9c1d-not-a-real-secret-but-shaped-like-one";

function allOutput(value: unknown): string {
  return JSON.stringify(value);
}

describe("the two header lists", () => {
  it("names the origin-verify header the AWS appliance sends", () => {
    // Issue #219 action 2: on the list, lower-case, matched case-insensitively.
    expect(NEVER_LOGGED_REQUEST_HEADERS.has("x-cna-origin-verify")).toBe(true);
  });

  it("keeps the allow-list and the never-log list disjoint", () => {
    // The deny list is a backstop: widening the allow-list must not be able to
    // re-expose a header we have already decided never to log.
    const overlap = [...NEVER_LOGGED_REQUEST_HEADERS].filter((name) =>
      LOGGABLE_REQUEST_HEADERS.has(name)
    );
    expect(overlap).toEqual([]);
  });

  it("holds only lower-case names, since matching lower-cases the input", () => {
    for (const name of [...LOGGABLE_REQUEST_HEADERS, ...NEVER_LOGGED_REQUEST_HEADERS]) {
      expect(name).toBe(name.toLowerCase());
    }
  });
});

describe("safeRequestHeaders — the origin-verify secret", () => {
  it.each([
    "x-cna-origin-verify",
    "X-CNA-Origin-Verify",
    "X-Cna-ORIGIN-verify",
    "x-CNA-origin-VERIFY",
  ])("drops %s — HTTP header names are case-insensitive", (name) => {
    const summary = safeRequestHeaders({ [name]: ORIGIN_VERIFY_SECRET });
    expect(summary.logged).toEqual({});
    expect(summary.redacted).toBe(1);
    expect(allOutput(summary)).not.toContain(ORIGIN_VERIFY_SECRET);
  });

  it("drops it from a Headers instance too, not just a plain object", () => {
    const headers = new Headers({ "X-CNA-Origin-Verify": ORIGIN_VERIFY_SECRET });
    const summary = safeRequestHeaders(headers);
    expect(summary.logged).toEqual({});
    expect(allOutput(summary)).not.toContain(ORIGIN_VERIFY_SECRET);
  });

  it("drops it when it arrives beside headers that ARE logged", () => {
    const summary = safeRequestHeaders({
      "content-type": "application/json",
      "x-cna-origin-verify": ORIGIN_VERIFY_SECRET,
      "user-agent": "curl/8.23.0",
    });
    expect(summary.logged).toEqual({
      "content-type": "application/json",
      "user-agent": "curl/8.23.0",
    });
    expect(summary.redacted).toBe(1);
    expect(allOutput(summary)).not.toContain(ORIGIN_VERIFY_SECRET);
  });

  it("drops an array-valued instance (Next.js hands string | string[])", () => {
    const summary = safeRequestHeaders({
      "x-cna-origin-verify": [ORIGIN_VERIFY_SECRET, `${ORIGIN_VERIFY_SECRET}-2`],
    });
    expect(allOutput(summary)).not.toContain(ORIGIN_VERIFY_SECRET);
    expect(summary.redacted).toBe(1);
  });

  it("redacts by name, so a rotated secret is still dropped", () => {
    const rotated = "a-completely-different-value-after-rotation";
    const summary = safeRequestHeaders({ "x-cna-origin-verify": rotated });
    expect(allOutput(summary)).not.toContain(rotated);
  });
});

describe("safeRequestHeaders — default-deny is the actual control", () => {
  // The AWS appliance's header NAME is an operator-settable Terraform
  // variable, and Azure has not decided whether it needs an equivalent
  // (Azure appliance #83). A deny-list alone would fail open for both.
  it.each([
    "x-renamed-origin-verify",
    "x-cna-edge-shared-secret",
    "x-azure-origin-verify",
    "x-some-header-nobody-has-invented-yet",
  ])("drops the unknown header %s without it being named anywhere", (name) => {
    const summary = safeRequestHeaders({ [name]: ORIGIN_VERIFY_SECRET });
    expect(summary.logged).toEqual({});
    expect(summary.redacted).toBe(1);
    expect(allOutput(summary)).not.toContain(ORIGIN_VERIFY_SECRET);
    // Not even the header's own name reaches the log.
    expect(allOutput(summary)).not.toContain(name);
  });

  it("reports only a count for what it withheld — no names, no lengths", () => {
    const summary = safeRequestHeaders({
      "x-cna-origin-verify": ORIGIN_VERIFY_SECRET,
      authorization: "Bearer eyJhbGciOi.secret.payload",
      cookie: "__Secure-authjs.session-token=deadbeef",
      "x-unknown": "whatever",
    });
    expect(summary).toEqual({ logged: {}, redacted: 4 });
  });

  it.each([...NEVER_LOGGED_REQUEST_HEADERS])("never logs %s", (name) => {
    const summary = safeRequestHeaders({ [name]: ORIGIN_VERIFY_SECRET });
    expect(summary.logged).toEqual({});
    expect(allOutput(summary)).not.toContain(ORIGIN_VERIFY_SECRET);
  });
});

describe("safeRequestHeaders — what it does emit", () => {
  it("lower-cases names and keeps allow-listed values", () => {
    const summary = safeRequestHeaders({ "Content-Type": "text/plain", Host: "cna.example" });
    expect(summary.logged).toEqual({ "content-type": "text/plain", host: "cna.example" });
    expect(summary.redacted).toBe(0);
  });

  it("joins a repeated allow-listed header rather than dropping half of it", () => {
    const summary = safeRequestHeaders({ accept: ["text/html", "application/json"] });
    expect(summary.logged.accept).toBe("text/html, application/json");
  });

  it("bounds a long value so a caller cannot inflate log volume", () => {
    const long = "u".repeat(MAX_LOGGED_HEADER_VALUE_LENGTH * 3);
    const summary = safeRequestHeaders({ "user-agent": long });
    expect(summary.logged["user-agent"]).toBe(
      "u".repeat(MAX_LOGGED_HEADER_VALUE_LENGTH) + TRUNCATION_MARKER
    );
  });

  it("ignores an undefined value rather than logging the string 'undefined'", () => {
    const summary = safeRequestHeaders({ "content-type": undefined });
    expect(summary).toEqual({ logged: {}, redacted: 0 });
  });

  it("handles an empty header set", () => {
    expect(safeRequestHeaders({})).toEqual({ logged: {}, redacted: 0 });
    expect(safeRequestHeaders(new Headers())).toEqual({ logged: {}, redacted: 0 });
  });

  it("strips control characters so a viewer cannot forge a log line", () => {
    const summary = safeRequestHeaders({ "user-agent": "curl/8\r\nFAKE: injected\u0000" });
    expect(summary.logged["user-agent"]).toBe("curl/8  FAKE: injected ");
  });

  it("tolerates whitespace around a name", () => {
    const summary = safeRequestHeaders({ " Content-Type ": "application/json" });
    expect(summary.logged).toEqual({ "content-type": "application/json" });
  });
});
