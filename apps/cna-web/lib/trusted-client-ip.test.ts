import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { checkRateLimit, resetRateLimit, setRateLimitStoreForTesting } from "./rate-limit";
import { createMemoryRateLimitStore } from "./rate-limit-memory";
import {
  EDGE_REJECTED_RATE_LIMIT,
  EDGE_REJECTED_RATE_LIMIT_KEY,
  IPV6_KEY_PREFIX_BITS,
  LOCAL_ADMIN_RATE_LIMIT_ACTION,
  TRUSTED_EDGE_BY_CLOUD,
  TRUSTED_RATE_LIMIT,
  EDGE_ABSENT_RATE_LIMIT,
  EDGE_ABSENT_RATE_LIMIT_KEY,
  addressKey,
  elementFromRight,
  parseTrustedEdgeCloud,
  rateLimitPlanFor,
  resolveTrustedClientIp,
} from "./trusted-client-ip";

/** Builds a real Headers object so multi-instance joining behaves as at runtime. */
function headersOf(pairs: Array<[string, string]>): Headers {
  const headers = new Headers();
  for (const [name, value] of pairs) headers.append(name, value);
  return headers;
}

describe("TRUSTED_EDGE_BY_CLOUD", () => {
  it("pins the per-cloud header contract", () => {
    // Each appliance's edge writes exactly this header from the TCP
    // connection. Changing a row changes a core <-> appliance assumption.
    expect(TRUSTED_EDGE_BY_CLOUD.azure).toEqual({
      header: "x-azure-socketip",
      form: "overwrite",
      trustedHops: 1,
    });
    expect(TRUSTED_EDGE_BY_CLOUD.aws).toEqual({
      header: "x-forwarded-for",
      form: "append",
      trustedHops: 2,
    });
  });

  it("never trusts X-Azure-ClientIP, which Front Door takes from X-Forwarded-For", () => {
    // Microsoft documents X-Azure-ClientIP as overwritable by the viewer;
    // only X-Azure-SocketIP is connection-derived. Guard against a revert.
    const headers = headersOf([["x-azure-clientip", "203.0.113.99"]]);
    expect(resolveTrustedClientIp(headers, "azure")).toEqual({
      trusted: false,
      reason: "header-missing",
    });
  });
});

describe("parseTrustedEdgeCloud", () => {
  it.each([
    ["azure", "azure"],
    ["aws", "aws"],
    ["  AWS  ", "aws"],
    ["Azure", "azure"],
  ] as const)("accepts %j", (input, expected) => {
    expect(parseTrustedEdgeCloud(input)).toBe(expected);
  });

  it.each([undefined, null, "", "   ", "gcp", "az", "none", "aws2"])(
    "refuses %j rather than defaulting to a cloud",
    (input) => {
      // normalizeApplianceCloud() in ai-engine-rules defaults the unknown to
      // "azure"; harmless for an AI engine, a silent bypass or outage here.
      expect(parseTrustedEdgeCloud(input)).toBeNull();
    }
  );

  it("fails closed when the cloud is unknown, whatever headers are present", () => {
    const headers = headersOf([
      ["x-azure-socketip", "198.51.100.10"],
      ["x-forwarded-for", "198.51.100.10, 203.0.113.5"],
    ]);
    expect(resolveTrustedClientIp(headers, parseTrustedEdgeCloud("gcp"))).toEqual({
      trusted: false,
      reason: "cloud-unknown",
    });
  });
});

describe("resolveTrustedClientIp — Azure (Front Door)", () => {
  it("trusts the address Front Door took from the TCP connection", () => {
    const headers = headersOf([["x-azure-socketip", "198.51.100.10"]]);
    expect(resolveTrustedClientIp(headers, "azure")).toEqual({
      trusted: true,
      key: "198.51.100.10",
    });
  });

  it("reduces an IPv6 caller to its /64", () => {
    const headers = headersOf([["x-azure-socketip", " 2001:DB8:0:1:abcd::9 "]]);
    expect(resolveTrustedClientIp(headers, "azure")).toEqual({
      trusted: true,
      key: "2001:db8:0:1::/64",
    });
  });

  it("ignores X-Forwarded-For entirely on Azure", () => {
    const headers = headersOf([["x-forwarded-for", "203.0.113.9, 203.0.113.10"]]);
    expect(resolveTrustedClientIp(headers, "azure")).toEqual({
      trusted: false,
      reason: "header-missing",
    });
  });

  it("refuses a duplicated header rather than guessing which half is real", () => {
    // Two instances are joined with ", " by the Headers API; Front Door emits
    // exactly one, so a forger contributed the other.
    const headers = headersOf([
      ["x-azure-socketip", "203.0.113.9"],
      ["x-azure-socketip", "198.51.100.10"],
    ]);
    expect(resolveTrustedClientIp(headers, "azure")).toEqual({
      trusted: false,
      reason: "header-not-single-value",
    });
  });

  it.each(["not-an-ip", "198.51.100.10 evil", "0:0", "::1::2", "999.1.1.1"])(
    "refuses the forged value %j",
    (value) => {
      const headers = headersOf([["x-azure-socketip", value]]);
      expect(resolveTrustedClientIp(headers, "azure")).toEqual({
        trusted: false,
        reason: "address-malformed",
      });
    }
  );
});

describe("resolveTrustedClientIp — AWS (CloudFront in front of an ALB)", () => {
  it("takes the element CloudFront appended, not the client's and not the ALB's", () => {
    // client-supplied…, viewer address (CloudFront), edge address (ALB)
    const headers = headersOf([
      ["x-forwarded-for", "10.0.0.1, 192.0.2.77, 198.51.100.10, 203.0.113.5"],
    ]);
    expect(resolveTrustedClientIp(headers, "aws")).toEqual({
      trusted: true,
      key: "198.51.100.10",
    });
  });

  it("handles the clean two-hop case with no client-supplied prefix", () => {
    const headers = headersOf([["x-forwarded-for", "198.51.100.10, 203.0.113.5"]]);
    expect(resolveTrustedClientIp(headers, "aws")).toEqual({
      trusted: true,
      key: "198.51.100.10",
    });
  });

  it("ignores a spoofed prefix however long, and does not split the whole list", () => {
    const forged = Array.from({ length: 2000 }, (_, i) => `10.${i >> 8}.${i & 0xff}.1`).join(", ");
    const headers = headersOf([["x-forwarded-for", `${forged}, 198.51.100.10, 203.0.113.5`]]);
    expect(resolveTrustedClientIp(headers, "aws")).toEqual({
      trusted: true,
      key: "198.51.100.10",
    });
  });

  it("is unaffected by a duplicated header, which only lengthens the list", () => {
    const headers = headersOf([
      ["x-forwarded-for", "10.0.0.1"],
      ["x-forwarded-for", "198.51.100.10, 203.0.113.5"],
    ]);
    expect(resolveTrustedClientIp(headers, "aws")).toEqual({
      trusted: true,
      key: "198.51.100.10",
    });
  });

  it("refuses a single-element list — the trusted hops were not traversed", () => {
    // What a caller reaching the ALB directly, without sending XFF, produces.
    const headers = headersOf([["x-forwarded-for", "203.0.113.5"]]);
    expect(resolveTrustedClientIp(headers, "aws")).toEqual({
      trusted: false,
      reason: "insufficient-trusted-hops",
    });
  });

  it("refuses when the trusted element is not an address", () => {
    const headers = headersOf([["x-forwarded-for", "not-an-ip, 203.0.113.5"]]);
    expect(resolveTrustedClientIp(headers, "aws")).toEqual({
      trusted: false,
      reason: "address-malformed",
    });
  });

  it("ignores X-Azure-SocketIP entirely on AWS", () => {
    const headers = headersOf([["x-azure-socketip", "198.51.100.10"]]);
    expect(resolveTrustedClientIp(headers, "aws")).toEqual({
      trusted: false,
      reason: "header-missing",
    });
  });

  it("documents the unfixed residual risk: a direct-to-ALB caller forges two hops", () => {
    // The ALB is still internet-reachable on the AWS appliance's main branch.
    // A caller who reaches it directly and sends their own X-Forwarded-For
    // gets their chosen value appended-to by the ALB and is trusted. This
    // test pins the behaviour so the day the ALB is restricted to CloudFront
    // (AWS appliance ARCH-01), or an origin secret is enforced, whoever makes
    // that change sees exactly what it buys.
    const headers = headersOf([["x-forwarded-for", "203.0.113.99, 192.0.2.50"]]);
    expect(resolveTrustedClientIp(headers, "aws")).toEqual({
      trusted: true,
      key: "203.0.113.99", // attacker-chosen — only the network control stops this
    });
  });
});

describe("resolveTrustedClientIp — header absent", () => {
  it.each(["azure", "aws"] as const)("reports header-missing on %s", (cloud) => {
    expect(resolveTrustedClientIp(headersOf([]), cloud)).toEqual({
      trusted: false,
      reason: "header-missing",
    });
  });

  it.each(["azure", "aws"] as const)("treats an empty value as missing on %s", (cloud) => {
    const headers = headersOf([[TRUSTED_EDGE_BY_CLOUD[cloud].header, "   "]]);
    expect(resolveTrustedClientIp(headers, cloud)).toEqual({
      trusted: false,
      reason: "header-missing",
    });
  });
});

describe("elementFromRight", () => {
  // Elements are returned verbatim, separator whitespace included;
  // addressKey() does the trimming.
  it.each([
    ["a, b, c", 1, " c"],
    ["a, b, c", 2, " b"],
    ["a, b, c", 3, "a"],
    ["a", 1, "a"],
  ] as const)("picks element %s from the right of %s", (raw, n, expected) => {
    expect(elementFromRight(raw, n)).toBe(expected);
  });

  it.each([
    ["a", 2],
    ["a, b", 3],
    ["", 2],
  ] as const)("returns null when %j is shorter than %i elements", (raw, n) => {
    expect(elementFromRight(raw, n)).toBeNull();
  });
});

describe("addressKey", () => {
  it("strips an IPv4 port", () => {
    expect(addressKey("198.51.100.10:46532")).toBe("198.51.100.10");
  });

  it("strips IPv6 brackets and port, then reduces to the prefix", () => {
    expect(addressKey("[2001:db8:0:1::1]:443")).toBe("2001:db8:0:1::/64");
  });

  it("gives one caller one key regardless of IPv6 spelling", () => {
    const compressed = addressKey("2001:db8::1");
    const expanded = addressKey("2001:0db8:0000:0000:0000:0000:0000:0001");
    expect(compressed).toBe("2001:db8::/64");
    expect(expanded).toBe(compressed);
  });

  it("unwraps IPv4-mapped IPv6 so the same host is not two buckets", () => {
    expect(addressKey("::ffff:198.51.100.10")).toBe("198.51.100.10");
    expect(addressKey("[::ffff:198.51.100.10]:443")).toBe("198.51.100.10");
    expect(addressKey("::ffff:c633:640a")).toBe("198.51.100.10");
  });

  it("collapses a whole IPv6 /64 into one bucket", () => {
    // A single attacker routinely controls a /64. Per-address keying would
    // hand them 2^64 budgets, so the prefix is the bucket.
    expect(IPV6_KEY_PREFIX_BITS).toBe(64);
    const keys = new Set(
      ["2001:db8:0:1::1", "2001:db8:0:1::2", "2001:db8:0:1:ffff:ffff:ffff:ffff"].map(addressKey)
    );
    expect(keys).toEqual(new Set(["2001:db8:0:1::/64"]));
    // A different /64 is still a different bucket.
    expect(addressKey("2001:db8:0:2::1")).toBe("2001:db8:0:2::/64");
  });

  it("drops an IPv6 scope id rather than letting it split a key", () => {
    // node:net accepts `%eth0`; it is not part of the routable address, and
    // keeping it would give one caller two buckets.
    expect(addressKey("fe80::1%eth0")).toBe("fe80::/64");
    expect(addressKey("fe80::1")).toBe("fe80::/64");
  });

  it("rejects an over-long value so a hostile header cannot grow the key space", () => {
    expect(addressKey("a".repeat(300))).toBeNull();
    expect(addressKey(`${"0:".repeat(40)}1`)).toBeNull();
  });

  it.each([
    "",
    "   ",
    "::",
    "localhost",
    "198.51.100.10 evil",
    "1.2.3.4.5",
    "2130706433",
    "0x7f000001",
    "0:0",
    ":::::",
    "::1::2",
    "999.1.1.1",
    "1.2.3",
  ])("rejects %j", (value) => {
    expect(addressKey(value)).toBeNull();
  });

  it("can never produce the shared untrusted key", () => {
    // Pins the invariant that a trusted caller cannot be steered into, or
    // collide with, the fail-closed bucket.
    const probes = [
      EDGE_ABSENT_RATE_LIMIT_KEY,
      `${EDGE_ABSENT_RATE_LIMIT_KEY} `,
      "198.51.100.10",
      "2001:db8::1",
      "::ffff:1.2.3.4",
    ];
    for (const probe of probes) {
      expect(addressKey(probe)).not.toBe(EDGE_ABSENT_RATE_LIMIT_KEY);
    }
  });
});

describe("rateLimitPlanFor", () => {
  it("gives a trusted caller their own bucket and the normal budget", () => {
    expect(rateLimitPlanFor({ trusted: true, key: "198.51.100.10" })).toEqual({
      key: "198.51.100.10",
      policy: TRUSTED_RATE_LIMIT,
      trusted: true,
      reserved: false,
    });
  });

  it("fails closed onto a tight shared bucket, never a per-request free pass", () => {
    const plan = rateLimitPlanFor({ trusted: false, reason: "header-missing" });
    expect(plan).toEqual({
      key: EDGE_ABSENT_RATE_LIMIT_KEY,
      policy: EDGE_ABSENT_RATE_LIMIT,
      trusted: false,
      reserved: true,
    });
    expect(plan.policy.attempts).toBeLessThan(TRUSTED_RATE_LIMIT.attempts);
    expect(plan.policy.windowMs).toBeGreaterThan(TRUSTED_RATE_LIMIT.windowMs);
  });

  it("keeps the emergency bucket separate from the one a forged request reaches", () => {
    // On Azure a viewer can produce "header-not-single-value" through Front
    // Door (it appends its own X-Azure-SocketIP beside a client-sent one).
    // If that shared a bucket with the outage path, anyone on the internet
    // could spend the emergency budget and deny break-glass.
    const absent = ["cloud-unknown", "header-missing"] as const;
    const rejected = [
      "header-not-single-value",
      "insufficient-trusted-hops",
      "address-malformed",
    ] as const;
    for (const reason of absent) {
      expect(rateLimitPlanFor({ trusted: false, reason }).key).toBe(EDGE_ABSENT_RATE_LIMIT_KEY);
    }
    for (const reason of rejected) {
      expect(rateLimitPlanFor({ trusted: false, reason }).key).toBe(EDGE_REJECTED_RATE_LIMIT_KEY);
    }
    expect(EDGE_REJECTED_RATE_LIMIT_KEY).not.toBe(EDGE_ABSENT_RATE_LIMIT_KEY);
    // The adversarial shape gets the tighter budget of the two.
    expect(EDGE_REJECTED_RATE_LIMIT.attempts).toBeLessThan(EDGE_ABSENT_RATE_LIMIT.attempts);
  });

  it("marks both fail-closed buckets reserved so the key cap cannot deny them", () => {
    for (const reason of [
      "cloud-unknown",
      "header-missing",
      "header-not-single-value",
      "insufficient-trusted-hops",
      "address-malformed",
    ] as const) {
      expect(rateLimitPlanFor({ trusted: false, reason }).reserved).toBe(true);
    }
  });
});

describe("the limit actually trips", () => {
  beforeEach(() => {
    setRateLimitStoreForTesting(createMemoryRateLimitStore());
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-10T00:00:00Z"));
  });
  afterEach(() => {
    setRateLimitStoreForTesting(null);
    vi.useRealTimers();
  });

  /** Mirrors what the route does, against an action unique to each test. */
  async function attempt(headers: Headers, cloud: "azure" | "aws" | null, action: string) {
    const plan = rateLimitPlanFor(resolveTrustedClientIp(headers, cloud));
    return {
      plan,
      allowed: await checkRateLimit(plan.key, action, plan.policy.attempts, plan.policy.windowMs, {
        reserved: plan.reserved,
      }),
    };
  }

  it("denies a trusted caller after TRUSTED_RATE_LIMIT.attempts within the window", async () => {
    const action = `${LOCAL_ADMIN_RATE_LIMIT_ACTION}-trusted-${Math.random()}`;
    const headers = headersOf([["x-azure-socketip", "198.51.100.10"]]);
    for (let i = 0; i < TRUSTED_RATE_LIMIT.attempts; i++) {
      expect((await attempt(headers, "azure", action)).allowed).toBe(true);
    }
    expect((await attempt(headers, "azure", action)).allowed).toBe(false);

    // A different trusted caller still has their own budget.
    const other = headersOf([["x-azure-socketip", "203.0.113.9"]]);
    expect((await attempt(other, "azure", action)).allowed).toBe(true);

    // And the budget returns once the window elapses.
    vi.advanceTimersByTime(TRUSTED_RATE_LIMIT.windowMs + 1);
    expect((await attempt(headers, "azure", action)).allowed).toBe(true);
  });

  it("does not give an IPv6 attacker a fresh budget per address in their /64", async () => {
    const action = `${LOCAL_ADMIN_RATE_LIMIT_ACTION}-v6-${Math.random()}`;
    for (let i = 0; i < TRUSTED_RATE_LIMIT.attempts; i++) {
      const headers = headersOf([["x-azure-socketip", `2001:db8:0:1::${i + 1}`]]);
      expect((await attempt(headers, "azure", action)).allowed).toBe(true);
    }
    // A sixth, from yet another address in the same /64, is denied.
    const next = headersOf([["x-azure-socketip", "2001:db8:0:1:dead:beef::9"]]);
    expect((await attempt(next, "azure", action)).allowed).toBe(false);
    // A genuinely different /64 is unaffected.
    const elsewhere = headersOf([["x-azure-socketip", "2001:db8:0:2::1"]]);
    expect((await attempt(elsewhere, "azure", action)).allowed).toBe(true);
  });

  it("denies edge-absent callers collectively after EDGE_ABSENT_RATE_LIMIT.attempts", async () => {
    const action = `${LOCAL_ADMIN_RATE_LIMIT_ACTION}-absent-${Math.random()}`;
    for (let i = 0; i < EDGE_ABSENT_RATE_LIMIT.attempts; i++) {
      const { plan, allowed } = await attempt(headersOf([]), "aws", action);
      expect(plan.key).toBe(EDGE_ABSENT_RATE_LIMIT_KEY);
      expect(allowed).toBe(true);
    }
    expect((await attempt(headersOf([]), "aws", action)).allowed).toBe(false);
  });

  it("does not let a forged request drain the emergency budget", async () => {
    // The attack this split exists for: a viewer through Front Door can
    // produce header-not-single-value at will. Exhausting that bucket must
    // leave the edge-absent bucket — the one an operator needs during an edge
    // outage — untouched.
    const action = `${LOCAL_ADMIN_RATE_LIMIT_ACTION}-split-${Math.random()}`;
    const forged = headersOf([
      ["x-azure-socketip", "203.0.113.99"],
      ["x-azure-socketip", "198.51.100.10"],
    ]);
    for (let i = 0; i < EDGE_REJECTED_RATE_LIMIT.attempts; i++) {
      const { plan, allowed } = await attempt(forged, "azure", action);
      expect(plan.key).toBe(EDGE_REJECTED_RATE_LIMIT_KEY);
      expect(allowed).toBe(true);
    }
    expect((await attempt(forged, "azure", action)).allowed).toBe(false);

    // The emergency path still has its full budget.
    for (let i = 0; i < EDGE_ABSENT_RATE_LIMIT.attempts; i++) {
      expect((await attempt(headersOf([]), "azure", action)).allowed).toBe(true);
    }
  });

  it("does not let an untrusted caller consume a trusted caller's budget", async () => {
    const action = `${LOCAL_ADMIN_RATE_LIMIT_ACTION}-isolation-${Math.random()}`;
    for (let i = 0; i < EDGE_ABSENT_RATE_LIMIT.attempts; i++) {
      await attempt(headersOf([]), "aws", action);
    }
    expect((await attempt(headersOf([]), "aws", action)).allowed).toBe(false);

    const trusted = headersOf([["x-forwarded-for", "198.51.100.10, 203.0.113.5"]]);
    expect((await attempt(trusted, "aws", action)).allowed).toBe(true);
  });

  it("sends a misconfigured appliance to the shared bucket, not to a wrong header", async () => {
    const action = `${LOCAL_ADMIN_RATE_LIMIT_ACTION}-misconfig-${Math.random()}`;
    const headers = headersOf([["x-azure-socketip", "198.51.100.10"]]);
    const { plan } = await attempt(headers, parseTrustedEdgeCloud("gcp"), action);
    expect(plan.key).toBe(EDGE_ABSENT_RATE_LIMIT_KEY);
    expect(plan.policy).toBe(EDGE_ABSENT_RATE_LIMIT);
  });

  it("restores the budget on a successful login, as the route does", async () => {
    const action = `${LOCAL_ADMIN_RATE_LIMIT_ACTION}-reset-${Math.random()}`;
    const headers = headersOf([["x-azure-socketip", "198.51.100.10"]]);
    for (let i = 0; i < TRUSTED_RATE_LIMIT.attempts; i++) {
      await attempt(headers, "azure", action);
    }
    expect((await attempt(headers, "azure", action)).allowed).toBe(false);

    // The route calls this only after the password verified.
    await resetRateLimit("198.51.100.10", action);
    expect((await attempt(headers, "azure", action)).allowed).toBe(true);
  });
});

/**
 * CORE #223 action 3. The clauses above each pin one link in the chain. This
 * table pins the WHOLE chain in one place — the raw `CNA_APPLIANCE_CLOUD`
 * string an appliance's Terraform injects, through the header that string
 * makes authoritative, to the rate-limit bucket a caller lands in — so that
 * editing the table in `trusted-client-ip.ts` is a deliberate change with a
 * failing test attached, not a quiet one.
 *
 * Read a row as: "if the appliance sets CNA_APPLIANCE_CLOUD to this, then this
 * header and no other decides the bucket, and a request the edge would
 * produce is budgeted like this".
 */
describe("CNA_APPLIANCE_CLOUD is a security-relevant input (CORE #223)", () => {
  const ADDRESS = "198.51.100.10";
  const EDGE_IP = "203.0.113.5";

  interface Vector {
    readonly env: string | null | undefined;
    readonly trustedHeader: string | null;
    /** Headers of a well-formed request that cloud's edge would produce. */
    readonly wellFormed: Array<[string, string]>;
    readonly expectedKey: string;
    readonly expectedPolicy: typeof TRUSTED_RATE_LIMIT;
  }

  // `null` as well as `undefined`: `parseTrustedEdgeCloud` accepts both, and
  // an absent environment variable reads as one or the other depending on the
  // typing in force at the call site.
  const UNUSABLE_VALUES = ["gcp", "", "  ", "azure-gov", "oci", undefined, null] as const;

  const VECTORS: ReadonlyArray<Vector> = [
    {
      env: "azure",
      trustedHeader: "x-azure-socketip",
      wellFormed: [["x-azure-socketip", ADDRESS]],
      expectedKey: ADDRESS,
      expectedPolicy: TRUSTED_RATE_LIMIT,
    },
    {
      // Upper case on purpose: the parser lower-cases and trims.
      env: "AWS",
      trustedHeader: "x-forwarded-for",
      wellFormed: [["x-forwarded-for", `${ADDRESS}, ${EDGE_IP}`]],
      expectedKey: ADDRESS,
      expectedPolicy: TRUSTED_RATE_LIMIT,
    },
    // Everything below is a value an appliance must never inject. Each one
    // fails closed onto the shared emergency bucket rather than trusting the
    // other cloud's header — the behaviour `.env.example` records as the
    // deliberate alternative to making an unrecognised value fatal at startup.
    ...UNUSABLE_VALUES.map((env) => ({
      env,
      trustedHeader: null,
      wellFormed: [
        ["x-azure-socketip", ADDRESS],
        ["x-forwarded-for", `${ADDRESS}, ${EDGE_IP}`],
      ] as Array<[string, string]>,
      expectedKey: EDGE_ABSENT_RATE_LIMIT_KEY,
      expectedPolicy: EDGE_ABSENT_RATE_LIMIT,
    })),
  ];

  it.each(VECTORS.map((vector) => [JSON.stringify(vector.env), vector] as const))(
    "CNA_APPLIANCE_CLOUD=%s selects its documented header and bucket",
    (_label, vector) => {
      const cloud = parseTrustedEdgeCloud(vector.env);
      expect(cloud === null ? null : TRUSTED_EDGE_BY_CLOUD[cloud].header).toBe(
        vector.trustedHeader
      );

      const plan = rateLimitPlanFor(resolveTrustedClientIp(headersOf(vector.wellFormed), cloud));
      expect(plan.key).toBe(vector.expectedKey);
      expect(plan.policy).toBe(vector.expectedPolicy);
      expect(plan.trusted).toBe(vector.trustedHeader !== null);
    }
  );

  it("never reads the other cloud's header, whatever the request carries", () => {
    // The cost of a wrong value is a shared bucket, never a bypass: an Azure
    // appliance mis-set to `aws` must not start believing X-Forwarded-For,
    // which on Azure is viewer-controlled end to end.
    const azureShaped = headersOf([["x-azure-socketip", ADDRESS]]);
    const asAws = rateLimitPlanFor(
      resolveTrustedClientIp(azureShaped, parseTrustedEdgeCloud("aws"))
    );
    expect(asAws.trusted).toBe(false);
    expect(asAws.key).toBe(EDGE_ABSENT_RATE_LIMIT_KEY);

    const awsShaped = headersOf([["x-forwarded-for", `${ADDRESS}, ${EDGE_IP}`]]);
    const asAzure = rateLimitPlanFor(
      resolveTrustedClientIp(awsShaped, parseTrustedEdgeCloud("azure"))
    );
    expect(asAzure.trusted).toBe(false);
    expect(asAzure.key).toBe(EDGE_ABSENT_RATE_LIMIT_KEY);
  });

  it("covers every cloud the table knows, so a new row cannot be added untested", () => {
    const covered = new Set(
      VECTORS.map((vector) => parseTrustedEdgeCloud(vector.env)).filter(
        (cloud): cloud is "azure" | "aws" => cloud !== null
      )
    );
    expect([...covered].sort()).toEqual(Object.keys(TRUSTED_EDGE_BY_CLOUD).sort());
  });
});
