import { describe, expect, it } from "vitest";

import { safeErrorFields } from "./safe-error-log";

// CORE #179 (M-3/F-12): only the error class and HTTP status reach the log.

describe("safeErrorFields", () => {
  it("keeps the class name and status and drops everything else", () => {
    const err = Object.assign(new TypeError("request to provider failed"), {
      status: 401,
      headers: { authorization: "Bearer not-a-real-token" },
      request: { body: "assessment data" },
    });

    const fields = safeErrorFields(err);

    expect(fields).toEqual({ name: "TypeError", status: 401 });
    expect(JSON.stringify(fields)).not.toContain("not-a-real-token");
    expect(JSON.stringify(fields)).not.toContain("assessment data");
  });

  it("handles non-Error values without echoing them", () => {
    expect(safeErrorFields("secret-ish text")).toEqual({ name: "string", status: null });
    expect(safeErrorFields(null)).toEqual({ name: "object", status: null });
    expect(safeErrorFields(undefined)).toEqual({ name: "undefined", status: null });
  });
});
