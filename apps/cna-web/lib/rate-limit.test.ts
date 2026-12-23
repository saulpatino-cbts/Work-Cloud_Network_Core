import { randomUUID } from "node:crypto";

import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import {
  DEFAULT_RATE_LIMIT,
  RATE_LIMIT_COUNTER_TRANSACTION_TIMEOUT_MS,
  RATE_LIMIT_CLEANUP_BATCH_SIZE,
  RATE_LIMIT_CLEANUP_INTERVAL_MS,
  RATE_LIMIT_CLEANUP_MAX_BATCHES,
  createPostgresRateLimitStore,
  createRateLimiter,
  hashRateLimitKey,
  type RateLimitSql,
  type RateLimitStore,
  type RateLimiter,
} from "./rate-limit";
import { createMemoryRateLimitStore } from "./rate-limit-memory-store";

/** Small cap so the bounding tests stay fast; production uses MAX_RATE_LIMIT_KEYS. */
const TEST_MAX_KEYS = 50;

describe("rate limiter over a shared store", () => {
  let store: RateLimitStore;
  let limiter: RateLimiter;

  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-09-23T00:00:00Z"));
    store = createMemoryRateLimitStore();
    limiter = createRateLimiter(store, { maxKeys: TEST_MAX_KEYS });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("allows up to the default limit then denies within the window", async () => {
    for (let i = 0; i < DEFAULT_RATE_LIMIT; i++) {
      expect(await limiter.check("u", "startDiscovery")).toBe(true);
    }
    expect(await limiter.check("u", "startDiscovery")).toBe(false);
  });

  it("gives two limiter instances over one store ONE budget (CORE #314)", async () => {
    // Two web replicas: separate limiter objects, separate process state,
    // the same database. Alternating between them must not double the budget.
    const replicaA = createRateLimiter(store, { maxKeys: TEST_MAX_KEYS });
    const replicaB = createRateLimiter(store, { maxKeys: TEST_MAX_KEYS });
    const results: boolean[] = [];
    for (let i = 0; i < 10; i++) {
      results.push(await (i % 2 === 0 ? replicaA : replicaB).check("admin", "byoKeyProbe", 5, 900_000));
    }
    expect(results.filter(Boolean)).toHaveLength(5);
    expect(await replicaA.check("admin", "byoKeyProbe", 5, 900_000)).toBe(false);
    expect(await replicaB.check("admin", "byoKeyProbe", 5, 900_000)).toBe(false);
  });

  it("keys independently per action and per user", async () => {
    for (let i = 0; i < 5; i++) await limiter.check("u", "actionA");
    expect(await limiter.check("u", "actionA")).toBe(false);
    expect(await limiter.check("u", "actionB")).toBe(true);
    expect(await limiter.check("other", "actionA")).toBe(true);
  });

  it("keeps the action separate from the key even when the key contains colons", async () => {
    const a = "2001:db8:0:1::/64";
    for (let i = 0; i < 5; i++) await limiter.check(a, "x");
    expect(await limiter.check(a, "x")).toBe(false);
    expect(await limiter.check("2001:db8:0:1:", "/64:x")).toBe(true);
  });

  it("starts a fresh budget when all attempts expire", async () => {
    for (let i = 0; i < 5; i++) await limiter.check("u", "act");
    expect(await limiter.check("u", "act")).toBe(false);
    vi.advanceTimersByTime(60_000);
    expect(await limiter.check("u", "act")).toBe(true);
  });

  it("preserves the rolling limit across a wall-clock minute boundary", async () => {
    vi.setSystemTime(new Date("2026-09-23T00:00:59.000Z"));
    expect(await limiter.check("u", "boundary", 5, 60_000)).toBe(true);
    vi.advanceTimersByTime(1_001);
    for (let i = 0; i < 4; i++) {
      expect(await limiter.check("u", "boundary", 5, 60_000)).toBe(true);
    }
    expect(await limiter.check("u", "boundary", 5, 60_000)).toBe(false);
  });

  it("honours a custom limit", async () => {
    expect(await limiter.check("u", "act", 2)).toBe(true);
    expect(await limiter.check("u", "act", 2)).toBe(true);
    expect(await limiter.check("u", "act", 2)).toBe(false);
  });

  it("refuses a malformed budget rather than guessing one", async () => {
    expect(await limiter.check("u", "act", 0)).toBe(false);
    expect(await limiter.check("u", "act", 5, 0)).toBe(false);
    expect(await limiter.check("u", "act", Number.NaN)).toBe(false);
    expect(await limiter.check("u", "act", 1.5)).toBe(false);
  });

  it("denies new keys at the cap instead of evicting live ones, per action", async () => {
    for (let i = 0; i < TEST_MAX_KEYS; i++) {
      expect(await limiter.check(`k-${i}`, "flooded")).toBe(true);
    }
    expect(await limiter.check("new", "flooded")).toBe(false);
    // An existing key keeps its own budget; nothing was evicted.
    expect(await limiter.check("k-0", "flooded")).toBe(true);
    // Another action is untouched.
    expect(await limiter.check("user", "other")).toBe(true);
    // Once the window passes the slots are live no more.
    vi.advanceTimersByTime(60_000);
    expect(await limiter.check("after", "flooded")).toBe(true);
  });

  it("never denies a reserved key at the cap", async () => {
    for (let i = 0; i < TEST_MAX_KEYS; i++) await limiter.check(`k-${i}`, "flooded");
    expect(await limiter.check("unreserved", "flooded")).toBe(false);
    expect(await limiter.check("edge-absent", "flooded", 3, 3_600_000, { reserved: true })).toBe(true);
  });

  it("expires each window against its own length, not the caller's", async () => {
    for (let i = 0; i < 3; i++) await limiter.check("long", "mixed", 3, 3_600_000);
    expect(await limiter.check("long", "mixed", 3, 3_600_000)).toBe(false);
    vi.advanceTimersByTime(120_000);
    for (let i = 0; i < 10; i++) await limiter.check(`short-${i}`, "mixed", 5, 60_000);
    await limiter.cleanupExpired();
    expect(await limiter.check("long", "mixed", 3, 3_600_000)).toBe(false);
  });

  it("consumeNotice fires once per key per window", async () => {
    expect(await limiter.consumeNotice("k", "notice")).toBe(false);
    await limiter.check("k", "notice");
    expect(await limiter.consumeNotice("k", "notice")).toBe(true);
    expect(await limiter.consumeNotice("k", "notice")).toBe(false);
    expect(await limiter.consumeNotice("k", "notice-elsewhere")).toBe(false);
    vi.advanceTimersByTime(60_000);
    await limiter.check("k", "notice");
    expect(await limiter.consumeNotice("k", "notice")).toBe(true);
  });

  it("reset clears only that key and action", async () => {
    for (let i = 0; i < 5; i++) await limiter.check("r", "act");
    await limiter.reset("r", "other");
    expect(await limiter.check("r", "act")).toBe(false);
    await limiter.reset("r", "act");
    expect(await limiter.check("r", "act")).toBe(true);
  });

  it("deletes expired rows in bounded batches, at most once per interval in the background", async () => {
    const deleteExpired = vi.fn(async () => RATE_LIMIT_CLEANUP_BATCH_SIZE);
    const counting: RateLimitStore = { ...store, deleteExpired };
    const paced = createRateLimiter(counting, { maxKeys: TEST_MAX_KEYS });
    await paced.check("a", "act");
    await vi.waitFor(() => expect(deleteExpired).toHaveBeenCalledTimes(RATE_LIMIT_CLEANUP_MAX_BATCHES));
    await paced.check("a", "act");
    expect(deleteExpired).toHaveBeenCalledTimes(RATE_LIMIT_CLEANUP_MAX_BATCHES);
    vi.advanceTimersByTime(RATE_LIMIT_CLEANUP_INTERVAL_MS);
    await paced.check("a", "act");
    await vi.waitFor(() => expect(deleteExpired).toHaveBeenCalledTimes(2 * RATE_LIMIT_CLEANUP_MAX_BATCHES));
  });
});

describe("fail closed", () => {
  const failing: RateLimitStore = {
    increment: vi.fn(async () => {
      throw Object.assign(new Error("connect ECONNREFUSED 10.0.0.5:5432 user=cna"), {
        name: "PrismaClientInitializationError",
      });
    }),
    consumeNotice: vi.fn(async () => {
      throw new Error("down");
    }),
    reset: vi.fn(async () => {
      throw new Error("down");
    }),
    deleteExpired: vi.fn(async () => 0),
  };

  it("denies when the store is unavailable and logs only the error name", async () => {
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    const limiter = createRateLimiter(failing);
    expect(await limiter.check("u", "chat", 20, 60_000)).toBe(false);
    expect(error).toHaveBeenCalledWith(
      "[rate-limit] store unavailable, request denied: PrismaClientInitializationError",
    );
    expect(JSON.stringify(error.mock.calls)).not.toContain("ECONNREFUSED");
    error.mockRestore();
  });

  it("denies when a new key is refused at the cap or the store returns nonsense", async () => {
    for (const result of [null, 0, Number.NaN, -1]) {
      const limiter = createRateLimiter({ ...failing, increment: async () => result });
      expect(await limiter.check("u", "act")).toBe(false);
    }
  });

  it("never throws from notice or reset", async () => {
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    const limiter = createRateLimiter(failing);
    expect(await limiter.consumeNotice("u", "act")).toBe(false);
    await expect(limiter.reset("u", "act")).resolves.toBeUndefined();
    error.mockRestore();
  });
});

describe("createPostgresRateLimitStore", () => {
  function fakeSql(queryResults: unknown[][] = [[{ count: 1 }]]) {
    const capturedQueries: Array<[TemplateStringsArray, unknown[]]> = [];
    const queryRaw = vi.fn(async <T>(strings: TemplateStringsArray, ...values: unknown[]) => {
      capturedQueries.push([strings, values]);
      return (queryResults.shift() ?? []) as T;
    });
    const executeRaw = vi.fn(async () => 1);
    const transaction = vi.fn(async <T>(
      work: (transaction: RateLimitSql) => Promise<T>,
      options: { timeout: number },
    ) => {
      void options;
      return work(sql);
    });
    const sql = { $queryRaw: queryRaw, $executeRaw: executeRaw, $transaction: transaction } as unknown as RateLimitSql;
    return { sql, queryRaw, executeRaw, transaction, capturedQueries };
  }

  it("sends every value as a bound parameter and the key only as its hash", async () => {
    const { sql, capturedQueries } = fakeSql([
      [],
      [{ nowMs: BigInt(1_800_000_000_000), attempts: null }],
      [],
      [{ nowMs: BigInt(1_800_000_000_000), attempts: null }],
      [{ count: 0 }],
      [{ count: 1 }],
    ]);
    const store = createPostgresRateLimitStore(async () => sql);
    const key = "198.51.100.7";
    const count = await store.increment({
      action: "local-admin",
      keyHash: hashRateLimitKey(key),
      windowMs: 900_000,
      limit: 5,
      reserved: false,
      maxKeys: 10_000,
    });
    expect(count).toBe(1);
    const [strings, values] = capturedQueries.find(([query]) =>
      query.join("").includes('INSERT INTO "RateLimitCounter"'),
    )!;
    const text = strings.join("$");
    expect(text).toContain("ON CONFLICT");
    expect(text).not.toContain(key);
    expect(values).toContain(hashRateLimitKey(key));
    expect(values).not.toContain(key);
    expect(JSON.stringify(values)).not.toContain(key);
  });

  it("serializes new-key admission for the action in a bounded transaction", async () => {
    const { sql, capturedQueries, transaction } = fakeSql([
      [],
      [{ nowMs: BigInt(1_800_000_000_000), attempts: null }],
      [],
      [{ nowMs: BigInt(1_800_000_000_000), attempts: null }],
      [{ count: 0 }],
      [{ count: 1 }],
    ]);
    const store = createPostgresRateLimitStore(async () => sql);
    await store.increment({
      action: "local-admin",
      keyHash: hashRateLimitKey("198.51.100.8"),
      windowMs: 900_000,
      limit: 5,
      reserved: false,
      maxKeys: 10,
    });
    expect(transaction).toHaveBeenCalledOnce();
    expect(transaction).toHaveBeenCalledWith(
      expect.any(Function),
      { timeout: RATE_LIMIT_COUNTER_TRANSACTION_TIMEOUT_MS },
    );
    const sqlText = capturedQueries.map(([strings]) => strings.join("$")).join("\n");
    expect(sqlText).toContain("pg_advisory_xact_lock");
    expect(sqlText).toContain('INSERT INTO "RateLimitCounter"');
    expect(sqlText).toContain("LIMIT $");
  });

  it("maps a new key refusal at the action cap to null", async () => {
    const { sql } = fakeSql([
      [],
      [{ nowMs: BigInt(1_800_000_000_000), attempts: null }],
      [],
      [{ nowMs: BigInt(1_800_000_000_000), attempts: null }],
      [{ count: 1 }],
    ]);
    const store = createPostgresRateLimitStore(async () => sql);
    expect(
      await store.increment({ action: "a", keyHash: "h", windowMs: 1, limit: 1, reserved: false, maxKeys: 1 }),
    ).toBeNull();
  });

  it("keeps the rolling attempt history inside the caller's window", async () => {
    const { sql, capturedQueries } = fakeSql([
      [],
      [{ nowMs: BigInt(10_000), attempts: [BigInt(5_000)] }],
      [{ count: 2 }],
    ]);
    const store = createPostgresRateLimitStore(async () => sql);
    expect(await store.increment({
      action: "a",
      keyHash: "h",
      windowMs: 6_000,
      limit: 2,
      reserved: false,
      maxKeys: 1,
    })).toBe(2);
    const sqlText = capturedQueries.map(([strings]) => strings.join("$")).join("\n");
    expect(sqlText).toContain('UPDATE "RateLimitCounter"');
    expect(sqlText).not.toContain("INSERT");
  });

  it("never re-creates a live key whose row was pruned in flight without the cap check", async () => {
    // F1: the key was live when read, then expired and was pruned before the
    // write. The UPDATE finds nothing, so it goes through locked admission.
    const { sql, capturedQueries } = fakeSql([
      [],
      [{ nowMs: BigInt(10_000), attempts: [BigInt(9_999)] }],
      [],
      [],
      [{ nowMs: BigInt(10_001), attempts: null }],
      [{ count: 1 }],
    ]);
    const store = createPostgresRateLimitStore(async () => sql);
    expect(await store.increment({
      action: "a",
      keyHash: "edge",
      windowMs: 1_000,
      limit: 5,
      reserved: false,
      maxKeys: 1,
    })).toBeNull();
    const sqlText = capturedQueries.map(([strings]) => strings.join("$")).join("\n");
    expect(sqlText).toContain('UPDATE "RateLimitCounter"');
    expect(sqlText).not.toContain("INSERT");
  });

  it("timestamps a new key after waiting for the action admission lock", async () => {
    const { sql, capturedQueries } = fakeSql([
      [],
      [{ nowMs: BigInt(10_000), attempts: null }],
      [],
      [{ nowMs: BigInt(20_000), attempts: null }],
      [{ count: 0 }],
      [{ count: 1 }],
    ]);
    const store = createPostgresRateLimitStore(async () => sql);
    await store.increment({
      action: "a",
      keyHash: "h",
      windowMs: 5_000,
      limit: 1,
      reserved: false,
      maxKeys: 1,
    });
    const [, values] = capturedQueries.find(([query]) =>
      query.join("").includes('INSERT INTO "RateLimitCounter"'),
    )!;
    expect(values[3]).toBe(JSON.stringify(["20000"]));
    expect(values[4]).toBe(25_000);
  });

  it("rechecks the row cap when an expired key was pruned during admission", async () => {
    const { sql, capturedQueries } = fakeSql([
      [],
      [{ nowMs: BigInt(10_000), attempts: [BigInt(1)] }],
      [],
      [{ nowMs: BigInt(20_000), attempts: null }],
      [{ count: 1 }],
    ]);
    const store = createPostgresRateLimitStore(async () => sql);
    expect(await store.increment({
      action: "a",
      keyHash: "expired",
      windowMs: 1_000,
      limit: 1,
      reserved: false,
      maxKeys: 1,
    })).toBeNull();
    const lockValues = capturedQueries
      .filter(([query]) => query.join("").includes("pg_advisory_xact_lock"))
      .map(([, values]) => values[0]);
    // Per-key lock first, then the action lock, then the reread.
    expect(lockValues).toEqual([JSON.stringify(["a", "expired", 1_000]), "a"]);
    const actionLockAt = capturedQueries.findIndex(
      ([query, values]) => query.join("").includes("pg_advisory_xact_lock") && values[0] === "a",
    );
    expect(capturedQueries[actionLockAt + 1][0].join("")).toContain("LEFT JOIN");
    expect(capturedQueries.some(([query]) =>
      query.join("").includes('INSERT INTO "RateLimitCounter"'),
    )).toBe(false);
  });

  it("denies through the limiter when the client cannot be loaded", async () => {
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    const limiter = createRateLimiter(
      createPostgresRateLimitStore(async () => {
        throw new Error("Cannot find module '.prisma/client'");
      }),
    );
    expect(await limiter.check("u", "act")).toBe(false);
    error.mockRestore();
  });
});

// Against a real PostgreSQL with the migrations applied. CI runs this in the
// "Prisma Migrations (PostgreSQL 16)" job; locally, point the variable at a
// disposable database. Skipped otherwise — the unit suites above still run.
const databaseUrl = process.env.CNA_RATE_LIMIT_TEST_DATABASE_URL;

describe.skipIf(!databaseUrl)("PostgreSQL store (CNA_RATE_LIMIT_TEST_DATABASE_URL)", () => {
  type Client = RateLimitSql & { $disconnect(): Promise<void> };
  const clients: Client[] = [];
  const action = `it-${randomUUID()}`;

  async function newClient(): Promise<Client> {
    const { PrismaClient } = await import("@prisma/client");
    const client = new PrismaClient({ datasourceUrl: databaseUrl }) as unknown as Client;
    clients.push(client);
    return client;
  }

  let replicaA: RateLimiter;
  let replicaB: RateLimiter;
  let sqlA: Client;
  let sqlB: Client;

  beforeAll(async () => {
    // Two clients, two connection pools: two replicas.
    sqlA = await newClient();
    sqlB = await newClient();
    replicaA = createRateLimiter(createPostgresRateLimitStore(async () => sqlA), { maxKeys: TEST_MAX_KEYS });
    replicaB = createRateLimiter(createPostgresRateLimitStore(async () => sqlB), { maxKeys: TEST_MAX_KEYS });
  });

  afterAll(async () => {
    if (sqlA) {
      await sqlA.$executeRaw`DELETE FROM "RateLimitCounter" WHERE "action" LIKE ${`${action}%`}`;
    }
    await Promise.all(clients.map((c) => c.$disconnect()));
  });

  it("two replicas racing on one key share exactly one budget", async () => {
    const limit = 5;
    const attempts = Array.from({ length: 40 }, (_, i) =>
      (i % 2 === 0 ? replicaA : replicaB).check("admin", `${action}-race`, limit, 3_600_000),
    );
    const results = await Promise.all(attempts);
    expect(results.filter(Boolean)).toHaveLength(limit);
    const rows = await sqlA.$queryRaw<Array<{ count: number; keyHash: string }>>`
      SELECT cardinality("attempts") AS "count", "keyHash"
        FROM "RateLimitCounter" WHERE "action" = ${`${action}-race`}`;
    expect(rows).toHaveLength(1);
    expect(rows[0].count).toBe(limit);
    expect(rows[0].keyHash).toBe(hashRateLimitKey("admin"));
  });

  it("refuses new keys at the cap but never a reserved key", async () => {
    const capped = `${action}-cap`;
    for (let i = 0; i < TEST_MAX_KEYS - 1; i++) await replicaA.check(`k-${i}`, capped, 5, 3_600_000);
    const race = await Promise.all(
      Array.from({ length: 20 }, (_, i) =>
        (i % 2 === 0 ? replicaA : replicaB).check(`racing-${i}`, capped, 5, 3_600_000),
      ),
    );
    expect(race.filter(Boolean)).toHaveLength(1);
    const actionRows = await sqlA.$queryRaw<Array<{ count: bigint }>>`
      SELECT count(*) FROM "RateLimitCounter" WHERE "action" = ${capped}`;
    expect(Number(actionRows[0].count)).toBe(TEST_MAX_KEYS);
    expect(await replicaB.check("new", capped, 5, 3_600_000)).toBe(false);
    expect(await replicaB.check("k-0", capped, 5, 3_600_000)).toBe(true);
    expect(await replicaB.check("edge-absent", capped, 3, 3_600_000, { reserved: true })).toBe(true);
  });

  it("does not reactivate an expired key past the cap while racing a new key", async () => {
    const capped = `${action}-expired-cap`;
    await sqlA.$executeRaw`
      INSERT INTO "RateLimitCounter" ("action", "keyHash", "windowMs", "attempts", "expiresAt")
      VALUES (${capped}, ${hashRateLimitKey("expired")}, 60000, ARRAY[1::bigint], 1)`;
    const cappedA = createRateLimiter(
      createPostgresRateLimitStore(async () => sqlA),
      { maxKeys: 1 },
    );
    const cappedB = createRateLimiter(
      createPostgresRateLimitStore(async () => sqlB),
      { maxKeys: 1 },
    );
    const results = await Promise.all([
      cappedA.check("expired", capped, 1, 60_000),
      cappedB.check("new", capped, 1, 60_000),
    ]);
    expect(results.filter(Boolean)).toHaveLength(1);
    const rows = await sqlA.$queryRaw<Array<{ count: bigint }>>`
      SELECT count(*) FROM "RateLimitCounter" WHERE "action" = ${capped}`;
    expect(Number(rows[0].count)).toBe(1);
  });

  it("shares the notice and the reset across replicas", async () => {
    const noticed = `${action}-notice`;
    for (let i = 0; i < 4; i++) await replicaA.check("ip", noticed, 3, 3_600_000);
    expect(await replicaB.consumeNotice("ip", noticed)).toBe(true);
    expect(await replicaA.consumeNotice("ip", noticed)).toBe(false);
    await replicaB.reset("ip", noticed);
    expect(await replicaA.check("ip", noticed, 3, 3_600_000)).toBe(true);
  });

  it("cleanup deletes expired rows and leaves live ones", async () => {
    const swept = `${action}-sweep`;
    await sqlA.$executeRaw`
      INSERT INTO "RateLimitCounter" ("action", "keyHash", "windowMs", "attempts", "expiresAt")
      SELECT ${swept}, 'expired-' || g, 60000, ARRAY[1::bigint], 60000 FROM generate_series(1, 25) AS g`;
    await replicaA.check("live", swept, 5, 3_600_000);
    await replicaA.cleanupExpired();
    const rows = await sqlA.$queryRaw<Array<{ keyHash: string }>>`
      SELECT "keyHash" FROM "RateLimitCounter" WHERE "action" = ${swept}`;
    expect(rows.map((r) => r.keyHash)).toEqual([hashRateLimitKey("live")]);
  });
});
