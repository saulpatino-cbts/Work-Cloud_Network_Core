// Simple in-memory rate limiter for Next.js Server Actions (OWA-02)
// Since Server Actions execute in the Node.js runtime, this Map persists across requests.
//
// The map is bounded (CORE T-712). It was written for keys that are
// authenticated user ids — a small, trusted set — but it is now also keyed by
// client IP on the break-glass login, where an unauthenticated remote caller
// influences the key. Without a bound, every address that ever reached the
// endpoint would occupy an entry forever, which is remote memory exhaustion.
// So: an entry is deleted once its window has emptied, and the whole map is
// capped. Reaching the cap means something abnormal is happening, and the
// limiter then denies rather than evicting — eviction would itself be the
// bypass, since a caller able to churn keys could evict their own bucket on
// demand.
const rateLimitMap = new Map<string, number[]>();

/**
 * Most distinct keys held at once. Far above any legitimate working set
 * (authenticated users plus the addresses of real callers), far below
 * anything that threatens the container's memory.
 */
export const MAX_RATE_LIMIT_KEYS = 10_000;

function keyOf(userId: string, actionName: string): string {
  // `\u0000` cannot appear in a header value or a user id, so the two parts
  // can never run together ambiguously (an IPv6 key is full of colons).
  return `${userId}\u0000${actionName}`;
}

/** Drops every entry whose window has fully elapsed. */
function sweep(now: number, windowMs: number): void {
  for (const [key, timestamps] of rateLimitMap) {
    if (timestamps.length === 0 || now - timestamps[timestamps.length - 1] >= windowMs) {
      rateLimitMap.delete(key);
    }
  }
}

/**
 * Checks if a caller has exceeded their rate limit for a specific action.
 * Default: 5 requests per 60 seconds.
 */
export async function checkRateLimit(
  userId: string,
  actionName: string,
  limit: number = 5,
  windowMs: number = 60000
): Promise<boolean> {
  const key = keyOf(userId, actionName);
  const now = Date.now();
  const timestamps = rateLimitMap.get(key) || [];

  // Filter out timestamps older than the window
  const activeTimestamps = timestamps.filter((t) => now - t < windowMs);

  if (activeTimestamps.length >= limit) {
    return false;
  }

  if (!rateLimitMap.has(key) && rateLimitMap.size >= MAX_RATE_LIMIT_KEYS) {
    sweep(now, windowMs);
    // Still full after a sweep: refuse rather than make room. Denying is the
    // safe direction for the endpoints this guards.
    if (rateLimitMap.size >= MAX_RATE_LIMIT_KEYS) return false;
  }

  activeTimestamps.push(now);
  rateLimitMap.set(key, activeTimestamps);
  return true;
}

/**
 * Clears a caller's budget for an action. Used after a *successful*
 * break-glass login so that attempts a legitimate operator actually spent —
 * including a mistyped password — do not keep eating the emergency budget
 * (CORE T-712). An attacker who reaches this has already authenticated, so
 * the reset costs nothing.
 */
export async function resetRateLimit(userId: string, actionName: string): Promise<void> {
  rateLimitMap.delete(keyOf(userId, actionName));
}
