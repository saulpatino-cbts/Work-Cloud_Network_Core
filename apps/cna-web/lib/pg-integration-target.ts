/**
 * Target guard for the destructive real-PostgreSQL integration tests
 * (ai-byo-credentials.pg.test.ts; PR #332 review, F1). Those tests delete
 * AppSetting and AuditEvent rows, so they may run only against a disposable
 * local database, never one inherited from an application environment.
 *
 * Pure and dependency-free: it parses the URL without importing Prisma or
 * connecting. The returned problem names the rule that failed and never the
 * URL, host, user or password.
 */

export const PG_INTEGRATION_LOOPBACK_HOSTS: readonly string[] = ["127.0.0.1", "localhost", "::1"];
export const PG_INTEGRATION_DATABASE_RULE = 'the database name must be "cna_migrations" or end in "_test"';

/** Null when `databaseUrl` is a permitted target, else the rule it breaks. */
export function pgIntegrationTargetProblem(databaseUrl: string | undefined): string | null {
  if (!databaseUrl?.trim()) return "CNA_PG_INTEGRATION=1 requires DATABASE_URL to be set.";
  let url: URL;
  try {
    url = new URL(databaseUrl.trim());
  } catch {
    return "DATABASE_URL must be a postgres:// or postgresql:// URL.";
  }
  if (url.protocol !== "postgres:" && url.protocol !== "postgresql:") {
    return "DATABASE_URL must be a postgres:// or postgresql:// URL.";
  }
  // WHATWG URL keeps the brackets on an IPv6 host.
  const host = url.hostname.replace(/^\[(.*)\]$/, "$1").toLowerCase();
  // libpq and Prisma accept a host override in the query string; refuse it
  // rather than reason about which one wins.
  const hostOverride = [...url.searchParams.keys()].some((key) => key.toLowerCase() === "host" || key.toLowerCase() === "hostaddr");
  if (!PG_INTEGRATION_LOOPBACK_HOSTS.includes(host) || hostOverride) {
    return `DATABASE_URL must point at a loopback host (${PG_INTEGRATION_LOOPBACK_HOSTS.join(", ")}) with no host override.`;
  }
  let database: string;
  try {
    database = decodeURIComponent(url.pathname.replace(/^\//, ""));
  } catch {
    return `DATABASE_URL: ${PG_INTEGRATION_DATABASE_RULE}.`;
  }
  if (database !== "cna_migrations" && !(database.endsWith("_test") && database.length > "_test".length)) {
    return `DATABASE_URL: ${PG_INTEGRATION_DATABASE_RULE}.`;
  }
  return null;
}
