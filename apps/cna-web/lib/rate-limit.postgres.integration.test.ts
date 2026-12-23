import { createHash, randomUUID } from "node:crypto";

import { PrismaClient } from "@prisma/client";
import { afterAll, describe, expect, it } from "vitest";

import { createPostgresRateLimitStore } from "./rate-limit";

const integrationRequested = process.env.CNA_RATE_LIMIT_POSTGRES_INTEGRATION === "1";

function getDisposableDatabaseUrl(): string | undefined {
  if (!integrationRequested) return undefined;
  const configuredDatabaseUrl = process.env.DATABASE_URL;
  if (!configuredDatabaseUrl) {
    throw new Error(
      "DATABASE_URL must point to a disposable migrated database for the PostgreSQL integration test."
    );
  }

  const url = new URL(configuredDatabaseUrl);
  if (
    !["postgres:", "postgresql:"].includes(url.protocol) ||
    url.hostname !== "127.0.0.1" ||
    url.pathname !== "/cna_migrations" ||
    [...url.searchParams].some(([name, value]) => name !== "sslmode" || value !== "disable")
  ) {
    throw new Error(
      "DATABASE_URL must target the local, disposable cna_migrations database."
    );
  }
  return configuredDatabaseUrl;
}

const disposableDatabaseUrl = getDisposableDatabaseUrl();
const clients: PrismaClient[] = [];

function createTestClient(): PrismaClient {
  if (!disposableDatabaseUrl) {
    throw new Error("The disposable PostgreSQL test database is not configured.");
  }

  const client = new PrismaClient({
    datasources: { db: { url: disposableDatabaseUrl } },
  });
  clients.push(client);
  return client;
}

afterAll(async () => {
  await Promise.all(clients.map((client) => client.$disconnect()));
});

describe.skipIf(!disposableDatabaseUrl)("PostgreSQL rate-limit store integration", () => {
  it(
    "shares one atomic budget across two independent store instances",
    async () => {
      const firstStore = createPostgresRateLimitStore(createTestClient());
      const secondStore = createPostgresRateLimitStore(createTestClient());
      const namespace = `integration-${randomUUID()}`;
      const key = `synthetic-key-${randomUUID()}`;
      const limit = 3;

      try {
        const decisions = await Promise.all(
          Array.from({ length: 12 }, (_, index) =>
            (index % 2 === 0 ? firstStore : secondStore).check(
              namespace,
              key,
              limit,
              60_000,
              false
            )
          )
        );

        expect(decisions.filter(Boolean)).toHaveLength(limit);
        expect(decisions.filter((allowed) => !allowed)).toHaveLength(9);
        expect(await firstStore.check(namespace, key, limit, 60_000, false)).toBe(false);
        expect(await secondStore.check(namespace, key, limit, 60_000, false)).toBe(false);
        expect(await secondStore.check(namespace, key, limit, 120_000, false)).toBe(true);
      } finally {
        await firstStore.reset(namespace, key);
      }
    },
    15_000
  );

  it("reclaims expired capacity before admitting a new caller without evicting live buckets", async () => {
    const client = createTestClient();
    const store = createPostgresRateLimitStore(client, { maxKeysPerNamespace: 2, cleanupBatch: 1 });
    const namespace = `integration-${randomUUID()}`;
    const windowMs = 60_000;
    const liveKey = "synthetic-live";
    const hash = (key: string) => createHash("sha256").update(key).digest("hex");
    const now = Date.now();
    const expiredHit = new Date(now - 2 * windowMs);
    await client.rateLimitBucket.createMany({
      data: [
        { namespace, keyHash: hash(liveKey), windowMs, hits: [new Date(now)], expiresAt: new Date(now + windowMs) },
        { namespace, keyHash: hash("synthetic-expired"), windowMs, hits: [expiredHit], expiresAt: new Date(now - windowMs) },
      ],
    });

    try {
      expect(await store.check(namespace, "synthetic-new", 1, windowMs, false)).toBe(true);
      expect(await store.check(namespace, liveKey, 1, windowMs, false)).toBe(false);
      expect(await store.check(namespace, "synthetic-overflow", 1, windowMs, false)).toBe(false);
    } finally {
      await client.rateLimitBucket.deleteMany({ where: { namespace } });
    }
  });

  it("cancels a check that cannot acquire the bucket lock", async () => {
    const holder = createTestClient();
    const store = createPostgresRateLimitStore(createTestClient());
    const namespace = `integration-${randomUUID()}`;
    const key = "synthetic-locked";
    const windowMs = 60_000;

    try {
      expect(await store.check(namespace, key, 2, windowMs, false)).toBe(true);
      await holder.$transaction(async (tx) => {
        await tx.$queryRaw`SELECT 1 FROM "RateLimitBucket" WHERE "namespace" = ${namespace} FOR UPDATE`;
        await expect(store.check(namespace, key, 2, windowMs, false)).rejects.toMatchObject({
          meta: { code: "55P03" },
        });
      });
      expect(await store.check(namespace, key, 2, windowMs, false)).toBe(true);
    } finally {
      await store.reset(namespace, key);
    }
  });
});
