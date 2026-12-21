/**
 * Log fields for an error thrown by an AI provider SDK or a downstream call
 * (CORE #179, F-12). SDK errors can carry request metadata and headers, so
 * only the error class and HTTP status are ever logged — never the object.
 */
export function safeErrorFields(err: unknown): { name: string; status: unknown } {
  return {
    name: err instanceof Error ? err.name : typeof err,
    status: (err as { status?: unknown } | null)?.status ?? null,
  };
}
