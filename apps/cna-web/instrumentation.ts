// Server-side error reporting (Next.js `onRequestError` hook).
// Production builds redact Server Component errors in the browser and replace
// them with a digest; this hook logs the full error + digest to stderr as one
// JSON line so Container Apps / Log Analytics can correlate the digest a user
// reports with the real message.
//
// CORE #219 — THE ONLY PLACE THIS APPLICATION LOGS INBOUND REQUEST HEADERS.
// Next.js types the `request` parameter as
// `{ path: string; method: string; headers: { [key: string]: string | string[] } }`
// (https://nextjs.org/docs/app/api-reference/file-conventions/instrumentation,
// read 2026-12-12), so the whole header set — including the AWS appliance's
// CloudFront→ALB origin-verify secret, which an ALB cannot strip and which
// therefore arrives on every request — is in scope here for free. It goes
// through `safeRequestHeaders`, which emits an allow-list and nothing else.
// `lib/log-redaction.guard.test.ts` fails the build if any shipped file under
// `apps/cna-web` logs headers without it.
//
// CORE #320 — a delivery-portal request path CARRIES A 30-DAY BEARER TOKEN
// (`/api/portal/<token>`). `path`, `message` and `stack` all go through
// `redactPortalTokens`, so an error that escapes a portal route cannot copy
// the token into the container log.
import { redactPortalTokens, safeRequestHeaders } from "@/lib/log-redaction";

// CORE #165: one warn-only keyring check at server start (see
// lib/credential-keyring-check.ts for why it never throws). Node runtime only:
// lib/crypto.ts needs node:crypto.
export async function register() {
  if (process.env.NEXT_RUNTIME === "nodejs") {
    const { logCredentialKeyringCheck } = await import("./lib/credential-keyring-check");
    logCredentialKeyringCheck();
    // CORE #318 item 1: record the BYO configuration (configuration epoch) so
    // a provider or deploy-epoch change withdraws the data-egress
    // acknowledgement even if nothing reads it before a revert. In every mode,
    // including saas. Startup waits at most BYO_ACK_STARTUP_TIMEOUT_MS; the
    // observation then repeats in the background for the life of the process
    // (every 60 s after a commit, 5 s doubling to 300 s after a failure; one
    // attempt in flight), so this replica re-fences an ack recorded under
    // another replica's configuration. An invalid configuration still
    // withdraws the ack (re-tokening a valid stored row) but is never
    // recorded. Its timers are unref'd, so they
    // never hold the process open: the loop ends with the process, and no
    // shutdown listener is installed (one would suppress Node's default
    // signal exit). Never throws; logs the error class only.
    try {
      const { startByoConfigObservation } = await import("./lib/ai-byo-credentials");
      await startByoConfigObservation();
    } catch (error) {
      console.warn("[byo-ack] startup configuration observation skipped:", (error as Error)?.constructor?.name ?? "Error");
    }
  }
}

export async function onRequestError(
  err: unknown,
  request: { path: string; method: string; headers?: Record<string, string | string[]> },
  context: { routerKind: string; routePath: string; routeType: string },
) {
  const error = err instanceof Error ? err : new Error(String(err));
  console.error(
    JSON.stringify({
      level: "error",
      source: "onRequestError",
      message: redactPortalTokens(error.message),
      digest: (error as Error & { digest?: string }).digest,
      stack: redactPortalTokens(error.stack),
      path: redactPortalTokens(request.path),
      method: request.method,
      route: context.routePath,
      routeType: context.routeType,
      // Allow-listed request headers only, plus a count of what was withheld.
      // Called inline on purpose: the guard test requires the redaction call
      // to appear inside the logging call, so an alias cannot slip past it.
      requestHeaders: safeRequestHeaders(request.headers ?? {}),
    }),
  );
}
