import { currentKeyId } from "./crypto";

/**
 * Startup check of the credential keyring (CORE #165 review, F-7). Called once
 * from instrumentation.ts register(), Node runtime only.
 *
 * Deliberately WARN-ONLY. A malformed keyring already fails closed on every
 * encrypt/decrypt (and portal-token signing); crashing the server as well
 * would also take down every page that never touches a credential, and could
 * crash-loop a customer appliance on upgrade. The health route is left
 * DB-only for the same reason. What this adds is an early, explicit log line
 * instead of the first failure surfacing on an unrelated user action.
 *
 * Nothing configured (local dev, a deployment that stores no credentials) is
 * not an error and is skipped. Messages come from lib/crypto.ts, which never
 * includes a key; the logged key id is a non-secret fingerprint.
 */
export type KeyringCheck =
  | { status: "unconfigured" }
  | { status: "ok"; currentKeyId: string }
  | { status: "invalid"; message: string };

export function checkCredentialKeyring(): KeyringCheck {
  const configured =
    !!process.env.CREDENTIAL_ENCRYPTION_KEY?.trim() ||
    !!process.env.CREDENTIAL_ENCRYPTION_KEYS_PREVIOUS?.trim();
  if (!configured) return { status: "unconfigured" };
  try {
    return { status: "ok", currentKeyId: currentKeyId() };
  } catch (error) {
    return { status: "invalid", message: error instanceof Error ? error.message : "invalid keyring" };
  }
}

export function logCredentialKeyringCheck(): void {
  const result = checkCredentialKeyring();
  if (result.status === "unconfigured") return;
  if (result.status === "ok") {
    console.info(
      JSON.stringify({ level: "info", source: "credentialKeyring", currentKeyId: result.currentKeyId }),
    );
    return;
  }
  console.error(
    JSON.stringify({
      level: "error",
      source: "credentialKeyring",
      message: `Credential keyring is invalid; stored credentials cannot be read or written: ${result.message}`,
    }),
  );
}
