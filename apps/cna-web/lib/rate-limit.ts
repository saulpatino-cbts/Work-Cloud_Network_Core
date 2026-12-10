// Simple in-memory rate limiter for Next.js Server Actions (OWA-02).
// Since Server Actions execute in the Node.js runtime, this state persists
// across requests.
//
// Bounding and partitioning (CORE T-712)
// --------------------------------------
// This was written for keys that are authenticated user ids — a small,
// trusted set. It is now also keyed by client address on the break-glass
// login, where an unauthenticated remote caller influences the key. Three
// consequences, all handled here:
//
//  1. Unbounded growth. Every address that ever reached the endpoint would
//     occupy an entry forever, which is remote memory exhaustion. Entries are
//     therefore swept once their own window has elapsed, and each namespace
//     is capped.
//  2. Cross-feature denial of service. A single shared map would let address
//     churn on the login fill the cap and refuse every *authenticated* server
//     action, and refuse the fail-closed bucket that keeps break-glass
//     reachable. So each action name gets its own map with its own cap, and a
//     caller may mark a key `reserved` — a key the code itself supplies, not
//     one derived from a request — which is exempt from the cap.
//  3. Eviction as a bypass. At the cap we refuse a new key rather than evict
//     a live one, because a caller able to churn keys could otherwise evict
//     their own exhausted bucket on demand. For the same reason the sweep is
//     driven by each entry's OWN window, never the window of whoever happened
//     to trigger it: a 60-second caller must not be able to clear a
//     15-minute or 1-hour bucket.
interface Entry {
  /** Attempt times inside the current window. */
  timestamps: number[];
  /** When this entry may be swept — derived from its own windowMs. */
  expiresAt: number;
  /** Whether a "this key is now limited" notice has already been taken. */
  noticed: boolean;
}

interface Namespace {
  entries: Map<string, Entry>;
  lastSweepAt: number;
}

const namespaces = new Map<string, Namespace>();

/** Most distinct keys one action may hold at once. */
export const MAX_RATE_LIMIT_KEYS = 10_000;

/** Minimum gap between sweeps of one namespace, so a full map cannot be walked per request. */
const MIN_SWEEP_INTERVAL_MS = 1_000;

function namespaceOf(actionName: string): Namespace {
  let namespace = namespaces.get(actionName);
  if (!namespace) {
    namespace = { entries: new Map(), lastSweepAt: 0 };
    namespaces.set(actionName, namespace);
  }
  return namespace;
}

/**
 * True when `timestamp` is outside `windowMs` of `now`. A timestamp in the
 * future — which a backwards clock step produces — counts as expired rather
 * than as immortal, so an NTP correction cannot pin an entry forever.
 */
function isExpired(now: number, timestamp: number, windowMs: number): boolean {
  const elapsed = now - timestamp;
  return elapsed < 0 || elapsed >= windowMs;
}

/** Drops every entry in this namespace whose own window has fully elapsed. */
function sweep(namespace: Namespace, now: number): void {
  for (const [key, entry] of namespace.entries) {
    const newest = entry.timestamps[entry.timestamps.length - 1];
    // Expired, empty, or stamped in the future by a backwards clock step —
    // the last would otherwise hold a cap slot that can never be reclaimed.
    if (entry.timestamps.length === 0 || now >= entry.expiresAt || newest > now) {
      namespace.entries.delete(key);
    }
  }
  namespace.lastSweepAt = now;
}

/** Options for callers that need more than the default behaviour. */
export interface RateLimitOptions {
  /**
   * Marks a key the code itself supplies — a fixed constant, not a value
   * derived from a request — so it is exempt from the key cap. Only safe for
   * a bounded set of literal keys; never for anything an attacker influences.
   */
  reserved?: boolean;
}

/**
 * Checks if a caller has exceeded their rate limit for a specific action.
 * Default: 5 requests per 60 seconds.
 */
export async function checkRateLimit(
  userId: string,
  actionName: string,
  limit: number = 5,
  windowMs: number = 60000,
  options: RateLimitOptions = {}
): Promise<boolean> {
  const namespace = namespaceOf(actionName);
  const now = Date.now();
  const existing = namespace.entries.get(userId);

  // Filter out timestamps outside the window
  const activeTimestamps = existing
    ? existing.timestamps.filter((t) => !isExpired(now, t, windowMs))
    : [];

  if (activeTimestamps.length >= limit) {
    return false;
  }

  if (!existing && !options.reserved && namespace.entries.size >= MAX_RATE_LIMIT_KEYS) {
    if (now - namespace.lastSweepAt >= MIN_SWEEP_INTERVAL_MS) sweep(namespace, now);
    // Still full after a sweep: refuse rather than make room.
    if (namespace.entries.size >= MAX_RATE_LIMIT_KEYS) return false;
  }

  activeTimestamps.push(now);
  namespace.entries.set(userId, {
    timestamps: activeTimestamps,
    expiresAt: now + windowMs,
    noticed: existing?.noticed ?? false,
  });
  return true;
}

/**
 * Returns true the first time it is called for a key that is currently
 * limited, and false on every later call until that key's window lapses.
 * Lets a caller log "this key is now rate limited" exactly once per key per
 * window instead of once per blocked request, which an attacker controls.
 */
export async function consumeRateLimitNotice(
  userId: string,
  actionName: string
): Promise<boolean> {
  const entry = namespaces.get(actionName)?.entries.get(userId);
  if (!entry || entry.noticed) return false;
  entry.noticed = true;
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
  namespaces.get(actionName)?.entries.delete(userId);
}
