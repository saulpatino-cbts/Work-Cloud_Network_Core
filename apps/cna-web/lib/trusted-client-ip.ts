/**
 * Trusted-edge client IP resolution — pure functions, no I/O (CORE T-712).
 *
 * WHY A HEADER CAN BE TRUSTED AT ALL
 * ----------------------------------
 * A client-IP header is evidence of the real caller only when (a) an edge the
 * operator controls writes it from the TCP connection *it* terminated, and
 * (b) nothing else can reach the origin to forge it. Both halves are
 * required: an origin reachable directly from the internet makes every header
 * a free-text field the attacker fills in. Neither appliance exposes its
 * containers directly — the web tier is addressable only through its cloud's
 * edge — so the headers below are edge-written, with the caveats recorded per
 * cloud. "Connection-derived" is the bar; "the edge set it" is not enough,
 * because an edge may set a header *from another header the client sent*.
 *
 * AZURE — Front Door, `X-Azure-SocketIP`
 *   Deliberately NOT `X-Azure-ClientIP`. Microsoft's own documentation says
 *   of `X-Azure-SocketIP`: "Represents the socket IP address associated with
 *   the TCP connection that the current request originated from. A request's
 *   client IP address might not be equal to its socket IP address because
 *   **the client IP can be arbitrarily overwritten by a user**", and of
 *   `X-Azure-ClientIP`: "a request coming from a proxy might add the
 *   X-Forwarded-For header to indicate the IP address of the original
 *   caller". Front Door's `client_ip` server variable is documented the same
 *   way: "If there was an `X-Forwarded-For` header in the request, then the
 *   client IP address is picked from the header."
 *   (learn.microsoft.com/azure/frontdoor/front-door-http-headers-protocol and
 *   .../rule-set-server-variables, both checked 2026-12-10.)
 *   So `X-Azure-ClientIP` is viewer-controlled and worthless as a rate-limit
 *   key; `X-Azure-SocketIP` is the connection-derived value. It is a single
 *   address, never a list: a comma means two header instances were merged,
 *   which Front Door does not produce, so we refuse rather than guess.
 *
 * AWS — CloudFront → ALB, `X-Forwarded-For`
 *   The AWS appliance's CloudFront distribution uses the AWS-managed
 *   `AllViewerExceptHostHeader` origin request policy, which forwards viewer
 *   headers but adds no `CloudFront-Viewer-*` headers — so
 *   `CloudFront-Viewer-Address` is NOT available at the origin and
 *   `X-Forwarded-For` is the only carrier.
 *
 *   X-Forwarded-For is APPENDED to, not overwritten, and this path has TWO
 *   trusted appending hops: CloudFront appends the viewer's IP, then the ALB
 *   appends the CloudFront edge IP it saw. At the container the value reads
 *
 *       <anything the client sent…>, <real viewer IP>, <CloudFront edge IP>
 *                                     ^^^^^^^^^^^^^^^
 *   so the trustworthy element is the SECOND FROM THE RIGHT. A hop can only
 *   ever append, so nothing the client sends can shift that element
 *   rightwards; everything to its left is attacker-controlled and ignored.
 *
 *   CONTRACT DEPENDENCY, core ↔ appliance: `trustedHops: 2` is exactly the
 *   ALB's default `routing.http.xff_header_processing.mode = append` plus
 *   CloudFront's append. If the AWS appliance ever sets that attribute to
 *   `preserve`, there is one appending hop and the second-from-right element
 *   becomes the client's own — a silent, total bypass. `remove` drops the
 *   header and sends everyone to the untrusted budget. Changing the ALB
 *   attribute, or CloudFront's origin request policy, is a change to this
 *   table.
 *
 * RESIDUAL RISK ON AWS, recorded and NOT fixed here
 *   The hop reasoning holds only while CloudFront is the sole route to the
 *   ALB. The AWS appliance's ALB security group is still open to the internet
 *   on `main`; restricting it to the
 *   `com.amazonaws.global.cloudfront.origin-facing` managed prefix list is in
 *   flight there (ARCH-01) and unmerged. Until it lands, a caller who reaches
 *   the ALB directly AND sends their own `X-Forwarded-For` manufactures a
 *   two-element list and is treated as trusted. Even after it lands, that
 *   prefix list admits every CloudFront distribution in the world, so the
 *   complete control is a secret origin header enforced at the ALB — tracked
 *   in the AWS appliance, not here. This module cannot close it from the core.
 *
 * FAIL CLOSED
 * -----------
 * When the trusted address cannot be established we do NOT fall back to a
 * client-supplied header and we do NOT give every caller a shared bucket with
 * the normal budget. Unresolvable callers land in one of two small shared
 * budgets, split by whether the edge wrote nothing (`EDGE_ABSENT_*`, the
 * emergency path a real operator takes during an outage) or wrote something
 * we refuse to believe (`EDGE_REJECTED_*`, an adversarial shape). The split
 * matters because on Azure a viewer can reach the second state through the
 * edge; see `EDGE_REJECTED_RATE_LIMIT` for the documentation behind that.
 * Both keys are fixed constants this module supplies, so they are `reserved`
 * in the limiter and exempt from its key cap: a flood of distinct addresses
 * must never make the break-glass fallback itself unavailable.
 *
 * Known cost, recorded and not fixed here: anyone who can reach the origin
 * directly can hold `EDGE_ABSENT_RATE_LIMIT_KEY` at zero, which denies
 * break-glass. The only real answer is an origin unreachable except through
 * the edge; see the AWS residual risk above.
 *
 * KEY SPACE
 * ---------
 * IPv4 is keyed per address. IPv6 is keyed per /64, because a single attacker
 * routinely controls a whole /64 (or wider) and per-address keying would hand
 * them 2^64 buckets — the budget would be meaningless. The cost is that
 * subscribers sharing a /64 share a bucket.
 *
 * SCOPE LIMIT, recorded as a follow-up: the counter behind this is the
 * per-process in-memory limiter in `./rate-limit`, so the effective budget is
 * multiplied by the replica count. Fixing the key is independent of fixing
 * the counter; a shared (database-backed) counter is tracked separately.
 */

import { isIP } from "node:net";

/** The action name the break-glass login counts under in the rate limiter. */
export const LOCAL_ADMIN_RATE_LIMIT_ACTION = "local-admin-login";

/** A rate-limit budget. Declared here once; never inlined at a call site. */
export interface RateLimitPolicy {
  readonly attempts: number;
  readonly windowMs: number;
}

/**
 * Budget for a caller whose address the trusted edge established.
 * NOTE: multiplied by the replica count — see the scope limit above.
 */
export const TRUSTED_RATE_LIMIT: RateLimitPolicy = {
  attempts: 5,
  windowMs: 15 * 60 * 1000, // 15 minutes
};

/**
 * THE EMERGENCY BUDGET. Used when the edge wrote nothing at all — the header
 * is absent, or `CNA_APPLIANCE_CLOUD` is unusable. That is a configuration or
 * outage condition, and this is the path a real operator takes when the edge
 * is down, so it is small but not punitive. A successful login clears its
 * key, so a mistyped password during an incident does not eat it permanently.
 */
export const EDGE_ABSENT_RATE_LIMIT: RateLimitPolicy = {
  attempts: 3,
  windowMs: 60 * 60 * 1000, // 1 hour
};

/**
 * Used when the request *did* carry something where the trusted address
 * belongs but it could not be believed — merged header instances, a value
 * that is not an address, or too few hops. That is an adversarial shape, not
 * an outage, so it is tighter.
 *
 * WHY THIS IS A SEPARATE BUCKET FROM `EDGE_ABSENT_RATE_LIMIT_KEY`, and not
 * decoration: on Azure a viewer can reach this state through Front Door.
 * Microsoft documents Front Door as removing only `X-FD-*` headers from the
 * viewer request and as *appending* its own `X-Azure-SocketIP`, so a viewer
 * who sends that header produces two merged instances, which we refuse (we
 * will not guess which half is real). If the two states shared one bucket, an
 * attacker could spend the emergency budget from anywhere on the internet,
 * three requests an hour, forever, and break-glass would be unreachable
 * exactly when it is needed. Splitting them means a viewer coming through the
 * edge can only drain THIS bucket; the one an operator needs during an edge
 * outage is reachable only from a path that bypasses the edge.
 *
 * The complete fix belongs in the Azure appliance: a Front Door rules-engine
 * rule that deletes inbound `X-Azure-SocketIP` and `X-Azure-ClientIP` from
 * viewer requests. Recorded as a core ↔ appliance dependency; not fixable
 * from the core.
 */
export const EDGE_REJECTED_RATE_LIMIT: RateLimitPolicy = {
  attempts: 2,
  windowMs: 60 * 60 * 1000, // 1 hour
};

/** Bucket for "the edge wrote nothing". A constant, never an address. */
export const EDGE_ABSENT_RATE_LIMIT_KEY = "edge-absent";
/** Bucket for "the edge's slot held something we refuse to believe". */
export const EDGE_REJECTED_RATE_LIMIT_KEY = "edge-rejected";

/** Appliance clouds this module knows an edge for. */
export type TrustedEdgeCloud = "azure" | "aws";

/** How the trusted edge of one cloud presents the client address. */
export interface TrustedEdge {
  /** Lower-case header name the edge writes from the TCP connection. */
  readonly header: string;
  /**
   * `overwrite` — the edge replaces the whole header, so the value is exactly
   * one address. `append` — a comma-separated list each hop appends to.
   */
  readonly form: "overwrite" | "append";
  /**
   * For `append`: how many elements the trusted hops contribute on the right.
   * The viewer address is the `trustedHops`-th element counting from the
   * right. For `overwrite` this is always 1.
   */
  readonly trustedHops: number;
}

/**
 * The per-cloud trusted edge, declared once. `CNA_APPLIANCE_CLOUD` (runtime
 * environment contract, injected by each appliance's Terraform) selects the
 * row at runtime.
 */
export const TRUSTED_EDGE_BY_CLOUD: Readonly<Record<TrustedEdgeCloud, TrustedEdge>> = {
  // Front Door's connection-derived address. NOT x-azure-clientip — see above.
  azure: { header: "x-azure-socketip", form: "overwrite", trustedHops: 1 },
  // CloudFront appends the viewer address, then the ALB appends the edge's.
  aws: { header: "x-forwarded-for", form: "append", trustedHops: 2 },
};

/** Why a client address could not be established. */
export type UntrustedReason =
  /** `CNA_APPLIANCE_CLOUD` did not name a cloud this module has an edge for. */
  | "cloud-unknown"
  /** The trusted edge's header was not on the request at all. */
  | "header-missing"
  /** A list where the edge writes a single value — someone else contributed. */
  | "header-not-single-value"
  /** Fewer elements than the trusted hops append — the edge was bypassed. */
  | "insufficient-trusted-hops"
  /** The element the trusted hop should have written is not an IP address. */
  | "address-malformed";

export type ClientIpResolution =
  | { readonly trusted: true; readonly key: string }
  | { readonly trusted: false; readonly reason: UntrustedReason };

/** Longest textual address we will consider (IPv6 with an IPv4 tail, plus a port). */
const MAX_ADDRESS_LENGTH = 64;

/** Bits of an IPv6 address a bucket is keyed on. One allocation, one bucket. */
export const IPV6_KEY_PREFIX_BITS = 64;
const IPV6_KEY_HEXTETS = IPV6_KEY_PREFIX_BITS / 16;

/**
 * Resolves `CNA_APPLIANCE_CLOUD` strictly. Unlike `normalizeApplianceCloud`
 * in `ai-engine-rules` — which defaults anything unknown to `"azure"`,
 * harmless when picking an AI engine — an unrecognised value here must NOT
 * silently select a cloud, because reading the wrong cloud's header is either
 * a total bypass or a silent outage. Anything else yields `null` and the
 * caller fails closed.
 */
export function parseTrustedEdgeCloud(value: string | null | undefined): TrustedEdgeCloud | null {
  const normalized = value?.trim().toLowerCase();
  return normalized === "azure" || normalized === "aws" ? normalized : null;
}

/**
 * Reduces one header element to the bucket key for that caller, or null if it
 * is not an address. Strips an optional port and IPv6 brackets, unwraps
 * IPv4-mapped IPv6 so one caller cannot occupy two buckets, and truncates
 * IPv6 to `IPV6_KEY_PREFIX_BITS`. Over-long input is rejected before any
 * parsing so a hostile header cannot grow the limiter's key space.
 *
 * Validation is `node:net`'s `isIP`, not a regex: it is strict (it rejects
 * `0:0`, `::1::2` and other shapes a loose pattern accepts) and it cannot
 * backtrack.
 */
export function addressKey(value: string): string | null {
  const trimmed = value.trim();
  if (!trimmed || trimmed.length > MAX_ADDRESS_LENGTH) return null;

  // `[2001:db8::1]:443` → `2001:db8::1`
  const bracketed = /^\[([0-9a-fA-F:.]{2,45})\](?::\d{1,5})?$/.exec(trimmed);
  let candidate = bracketed ? bracketed[1] : trimmed;

  // `198.51.100.10:46532` → `198.51.100.10`. Exactly one colon means a port;
  // more than one means IPv6, which is never port-suffixed without brackets.
  if (!bracketed && candidate.split(":").length === 2) candidate = candidate.split(":")[0];

  // Drop an IPv6 scope id (`fe80::1%eth0`). It is not part of the routable
  // address, so keeping it would give one caller two buckets. Stripped before
  // isIP rather than relying on isIP to accept it, so the behaviour does not
  // depend on the Node build's address grammar.
  const zone = candidate.indexOf("%");
  if (zone !== -1) candidate = candidate.slice(0, zone);

  const version = isIP(candidate);
  if (version === 4) return candidate;
  if (version !== 6) return null;

  const hextets = expandIpv6(candidate.toLowerCase());
  if (!hextets) return null;
  // `::` is the unspecified address: never a caller, so never a bucket.
  // (A scope id such as `%eth0` is accepted by isIP and dropped here; it is
  // not part of the routable address and keeping it would only split a key.)
  if (hextets.every((h) => h === "0")) return null;

  // `::ffff:198.51.100.10` is the same host as `198.51.100.10`; key it once.
  if (hextets.slice(0, 5).every((h) => h === "0") && hextets[5] === "ffff") {
    const high = Number.parseInt(hextets[6], 16);
    const low = Number.parseInt(hextets[7], 16);
    return `${high >> 8}.${high & 0xff}.${low >> 8}.${low & 0xff}`;
  }

  // Trailing zero hextets are collapsed so the key reads as a real CIDR an
  // operator can paste into a tool (`2001:db8::/64`, not `2001:db8:0:0::/64`).
  const prefix = hextets.slice(0, IPV6_KEY_HEXTETS);
  while (prefix.length > 1 && prefix[prefix.length - 1] === "0") prefix.pop();
  return `${prefix.join(":")}::/${IPV6_KEY_PREFIX_BITS}`;
}

/**
 * Expands a syntactically valid IPv6 address to its eight hextets, without
 * leading zeros. Canonicalising this way means `2001:db8::1` and
 * `2001:0db8:0000:0000:0000:0000:0000:0001` produce one key, not two.
 */
function expandIpv6(address: string): string[] | null {
  let head = address;

  // An IPv4 tail (`::ffff:1.2.3.4`) becomes the final two hextets.
  if (head.lastIndexOf(".") !== -1) {
    const lastColon = head.lastIndexOf(":");
    const quad = head.slice(lastColon + 1);
    if (isIP(quad) !== 4) return null;
    const [a, b, c, d] = quad.split(".").map(Number);
    head =
      head.slice(0, lastColon + 1) +
      `${((a << 8) | b).toString(16)}:${((c << 8) | d).toString(16)}`;
  }

  const halves = head.split("::");
  if (halves.length > 2) return null;
  const left = halves[0] ? halves[0].split(":") : [];
  const right = halves.length === 2 && halves[1] ? halves[1].split(":") : [];
  if (halves.length === 1) {
    return left.length === 8 ? left.map(stripLeadingZeros) : null;
  }
  const missing = 8 - left.length - right.length;
  if (missing < 0) return null;
  return [...left, ...Array<string>(missing).fill("0"), ...right].map(stripLeadingZeros);
}

function stripLeadingZeros(hextet: string): string {
  const stripped = hextet.replace(/^0+/, "");
  return stripped === "" ? "0" : stripped;
}

/**
 * Returns the `fromRight`-th comma-separated element counting from the right
 * (1 = rightmost), or null when the list is shorter than that. Scans from the
 * right instead of splitting so a 16 KB header cannot force thousands of
 * allocations per request.
 */
export function elementFromRight(raw: string, fromRight: number): string | null {
  let end = raw.length;
  for (let i = 1; i < fromRight; i++) {
    // lastIndexOf clamps a negative position to 0 instead of returning -1, so
    // end === 0 (a leading comma) must be caught here, not by the search.
    if (end === 0) return null;
    const comma = raw.lastIndexOf(",", end - 1);
    if (comma === -1) return null;
    end = comma;
  }
  if (end === 0) return null;
  const start = raw.lastIndexOf(",", end - 1);
  return raw.slice(start + 1, end);
}

/**
 * Minimal view of the headers this module reads. `Headers` satisfies it, so a
 * `NextRequest`'s headers pass straight in and a test needs no request.
 */
export interface HeaderReader {
  get(name: string): string | null;
}

/**
 * Establishes the caller's bucket key from the trusted edge of `cloud`, or
 * explains why it could not. Never reads a header other than that cloud's — a
 * value an untrusted hop may have set is not a weaker signal, it is no signal.
 */
export function resolveTrustedClientIp(
  headers: HeaderReader,
  cloud: TrustedEdgeCloud | null
): ClientIpResolution {
  if (cloud === null) return { trusted: false, reason: "cloud-unknown" };

  const edge = TRUSTED_EDGE_BY_CLOUD[cloud];
  const raw = headers.get(edge.header);
  if (raw === null || raw.trim() === "") return { trusted: false, reason: "header-missing" };

  if (edge.form === "overwrite") {
    // Two instances of the header are joined with ", " by the Headers API.
    // The trusted edge emits exactly one, so a list means someone else
    // contributed and we cannot tell which half is real: refuse it.
    if (raw.includes(",")) return { trusted: false, reason: "header-not-single-value" };
    const key = addressKey(raw);
    return key ? { trusted: true, key } : { trusted: false, reason: "address-malformed" };
  }

  const element = elementFromRight(raw, edge.trustedHops);
  // Fewer elements than trusted hops means the request did not traverse them.
  if (element === null) return { trusted: false, reason: "insufficient-trusted-hops" };
  const key = addressKey(element);
  return key ? { trusted: true, key } : { trusted: false, reason: "address-malformed" };
}

/** The bucket key and budget a resolution earns. */
export interface RateLimitPlan {
  readonly key: string;
  readonly policy: RateLimitPolicy;
  readonly trusted: boolean;
  /**
   * True for the two fail-closed buckets, whose keys are fixed constants this
   * module supplies rather than anything a caller influences. The limiter
   * exempts them from its key cap, so a flood of distinct addresses can never
   * make the break-glass fallback itself unavailable.
   */
  readonly reserved: boolean;
}

/** Reasons that mean the edge wrote nothing — outage or misconfiguration. */
const EDGE_ABSENT_REASONS: ReadonlySet<UntrustedReason> = new Set<UntrustedReason>([
  "cloud-unknown",
  "header-missing",
]);

/**
 * Maps a resolution onto its bucket. An unresolved caller gets one of two
 * shared buckets, never a per-request free pass and never a client-supplied
 * value — see the two policies above for why there are two.
 */
export function rateLimitPlanFor(resolution: ClientIpResolution): RateLimitPlan {
  if (resolution.trusted) {
    return { key: resolution.key, policy: TRUSTED_RATE_LIMIT, trusted: true, reserved: false };
  }
  return EDGE_ABSENT_REASONS.has(resolution.reason)
    ? {
        key: EDGE_ABSENT_RATE_LIMIT_KEY,
        policy: EDGE_ABSENT_RATE_LIMIT,
        trusted: false,
        reserved: true,
      }
    : {
        key: EDGE_REJECTED_RATE_LIMIT_KEY,
        policy: EDGE_REJECTED_RATE_LIMIT,
        trusted: false,
        reserved: true,
      };
}
