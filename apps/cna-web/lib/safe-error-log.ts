/**
 * Log fields for an error thrown by an AI provider SDK or a downstream call
 * (CORE #179, F-12). SDK errors can carry request metadata and headers, so
 * only the error class and HTTP status are ever logged — never the object.
 * A subclass that does not assign `name` inherits "Error", so the constructor
 * name is logged instead; an explicitly assigned name is kept.
 */
export function safeErrorFields(err: unknown): { name: string; status: unknown } {
  return {
    name: err instanceof Error ? errorClassName(err) : typeof err,
    status: (err as { status?: unknown } | null)?.status ?? null,
  };
}

function errorClassName(err: Error): string {
  if (err.name !== "Error") return err.name;
  const ctorName = (err.constructor as { name?: unknown } | undefined)?.name;
  return typeof ctorName === "string" && ctorName ? ctorName : err.name;
}
