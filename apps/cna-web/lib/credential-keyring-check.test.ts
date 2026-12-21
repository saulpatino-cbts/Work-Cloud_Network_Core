import { afterEach, describe, expect, it, vi } from "vitest";

import { checkCredentialKeyring, logCredentialKeyringCheck } from "./credential-keyring-check";

const KEY = Buffer.alloc(32, 0x5a).toString("base64"); // synthetic test key

function keys(current: string, previous = ""): void {
  vi.stubEnv("CREDENTIAL_ENCRYPTION_KEY", current);
  vi.stubEnv("CREDENTIAL_ENCRYPTION_KEYS_PREVIOUS", previous);
}

describe("startup credential keyring check (warn-only)", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
  });

  it("skips an unconfigured keyring silently", () => {
    keys("");
    const error = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const info = vi.spyOn(console, "info").mockImplementation(() => undefined);
    expect(checkCredentialKeyring()).toEqual({ status: "unconfigured" });
    logCredentialKeyringCheck();
    expect(error).not.toHaveBeenCalled();
    expect(info).not.toHaveBeenCalled();
  });

  it("reports the current key id of a valid keyring", () => {
    keys(KEY);
    expect(checkCredentialKeyring()).toMatchObject({ status: "ok", currentKeyId: expect.stringMatching(/^[0-9a-f]{16}$/) });
  });

  it("logs a malformed keyring without throwing and without the key", () => {
    keys(KEY, `${KEY}`);
    const error = vi.spyOn(console, "error").mockImplementation(() => undefined);
    expect(() => logCredentialKeyringCheck()).not.toThrow();
    const line = String(error.mock.calls[0][0]);
    expect(line).toContain("CREDENTIAL_ENCRYPTION_KEYS_PREVIOUS entry 1 duplicates another key in the keyring");
    expect(line).not.toContain(KEY);
  });

  it("flags previous keys configured without a current key", () => {
    keys("", KEY);
    expect(checkCredentialKeyring()).toEqual({ status: "invalid", message: "CREDENTIAL_ENCRYPTION_KEY is not set" });
  });
});
