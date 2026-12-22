import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/**
 * Board CORE #193 (security review F1/F2): discovery uses an appliance-identity
 * credential only after it passed Test and save, and sends only the external
 * ID the appliance generated — never the access-key mode's client-chosen one.
 */

const mocks = vi.hoisted(() => ({
  findUnique: vi.fn(),
  findMany: vi.fn(),
  jobCreate: vi.fn(),
  jobUpdate: vi.fn(),
  jobUpdateMany: vi.fn(),
  jobFindFirst: vi.fn(),
  executeRaw: vi.fn(),
  transaction: vi.fn(),
  fetch: vi.fn(),
  decrypt: vi.fn(),
}));

vi.mock("@/lib/prisma", () => ({
  prisma: {
    cloudCredential: { findUnique: mocks.findUnique, findMany: mocks.findMany },
    discoveryJob: {
      create: mocks.jobCreate, update: mocks.jobUpdate,
      updateMany: mocks.jobUpdateMany, findFirst: mocks.jobFindFirst,
    },
    $transaction: mocks.transaction,
    $executeRaw: mocks.executeRaw,
  },
}));
vi.mock("@/lib/engagement-authz", () => ({
  authorizeEngagement: vi.fn().mockResolvedValue({ ok: true, userId: "u1", email: null, role: "CONSULTANT" }),
  denialMessage: () => "denied",
}));
vi.mock("@/lib/rate-limit", () => ({ checkRateLimit: vi.fn().mockResolvedValue(true) }));
vi.mock("@/lib/crypto", () => ({ decrypt: (v: string) => mocks.decrypt(v) }));
vi.mock("@/lib/dedupe-findings", () => ({ dedupeDiscoveryFindings: vi.fn() }));
vi.mock("@/lib/api-client", () => ({ apiHeaders: (h: Record<string, string>) => h }));
vi.mock("next/cache", () => ({ revalidatePath: vi.fn() }));

import { startAllDiscovery, startDiscovery } from "@/app/(dashboard)/engagements/[id]/discovery/actions";
import { DISCOVERY_CREDENTIAL_UNREADABLE_MESSAGE, DISCOVERY_UNREACHABLE_MESSAGE } from "@/lib/discovery-jobs";
import { displaySafeJobError } from "@/lib/discovery-job-display";

const ENGAGEMENT = "eng1";
const GENERATED = `cna-${ENGAGEMENT}-${"a".repeat(32)}`;
const APPLIANCE = {
  id: "cred-1",
  engagementId: ENGAGEMENT,
  platform: "AWS",
  label: "Client AWS",
  awsAuthMode: "APPLIANCE_IDENTITY",
  awsRoleArn: "arn:aws:iam::000000000000:role/CNA-ReadOnly",
  awsRegions: [],
  awsExternalId: "stale-user-value",
  awsApplianceExternalId: GENERATED,
  awsVerifiedAt: new Date(0),
  awsAccessKeyId: null,
  awsSecretEnc: null,
};

function form(): FormData {
  const fd = new FormData();
  fd.set("engagementId", ENGAGEMENT);
  fd.set("credentialId", APPLIANCE.id);
  return fd;
}

beforeEach(() => {
  for (const m of Object.values(mocks)) m.mockReset();
  mocks.jobCreate.mockResolvedValue({ id: "job-1" });
  mocks.decrypt.mockImplementation((v: string) => v);
  mocks.jobFindFirst.mockResolvedValue(null);
  mocks.jobUpdateMany.mockResolvedValue({ count: 0 });
  // CORE #164: jobs are claimed in an interactive transaction (lock, reap, reuse-or-create).
  mocks.transaction.mockImplementation(async (fn: (tx: unknown) => unknown) =>
    fn({
      discoveryJob: { create: mocks.jobCreate, findFirst: mocks.jobFindFirst, updateMany: mocks.jobUpdateMany },
      $executeRaw: mocks.executeRaw,
    }));
  mocks.fetch.mockResolvedValue({ ok: true, text: async () => "" });
  vi.stubGlobal("fetch", mocks.fetch);
  vi.stubEnv("CNA_API_INTERNAL_URL", "http://api.internal");
});

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

/** Opaque stand-in for a sealed access-key blob; never decrypted in these tests. */
const SEALED_KEY_FIXTURE = "sealed-fixture";
/** The API's review-R3 422 detail for a non-conforming stored row (an allow-listed refusal). */
const REFUSAL =
  "Re-save this AWS credential on Cloud Credentials: AWS account IDs are exactly 12 digits. Check the account list returned by AWS Organizations.";

/** CORE #324: a thrown fetch error and a proxy's plain-text error page, each carrying a sentinel. */
const UNREACHABLE_SENTINEL = "connect ECONNREFUSED 10.31.9.24:8000 SENTINEL-324";
/** CORE #324: an access-key credential whose sealed secret cannot be decrypted. */
const DECRYPT_SENTINEL = "Unsupported state or unable to authenticate data SENTINEL-324-KEY";
const UNREADABLE_KEY_CREDENTIAL = {
  ...APPLIANCE, awsAuthMode: "ACCESS_KEY", awsApplianceExternalId: null, awsVerifiedAt: null,
  awsExternalId: "client-ext", awsAccessKeyId: "k", awsSecretEnc: SEALED_KEY_FIXTURE,
};
const PROXY_BODY = "upstream connect error: arn:aws:iam::123456789012:role/SENTINEL-324 RequestId: 5e1f";

/** CORE #164: start failures go through failQueuedJob — conditional on QUEUED. */
const failedMessages = () =>
  mocks.jobUpdateMany.mock.calls
    .map(([a]) => a as { where: { status?: string }; data: { status: string; errorMessage?: string } })
    .filter((a) => a.where.status === "QUEUED" && a.data.status === "FAILED")
    .map((a) => a.data.errorMessage);

describe("startDiscovery with appliance identity", () => {
  it("sends the generated external ID and no key", async () => {
    mocks.findUnique.mockResolvedValue(APPLIANCE);
    expect(await startDiscovery(null, form())).toEqual({ jobId: "job-1" });
    const body = JSON.parse(mocks.fetch.mock.calls[0][1].body);
    expect(body).toMatchObject({
      aws_auth_mode: "APPLIANCE_IDENTITY",
      aws_external_id: GENERATED,
      aws_access_key_id: null,
      aws_secret_access_key: null,
    });
  });

  it("refuses a credential that has not passed Test and save", async () => {
    mocks.findUnique.mockResolvedValue({ ...APPLIANCE, awsVerifiedAt: null });
    const result = await startDiscovery(null, form());
    expect(result.error).toMatch(/Test and save/);
    expect(mocks.jobCreate).not.toHaveBeenCalled();
    expect(mocks.fetch).not.toHaveBeenCalled();
  });

  it("keeps sending the client-chosen external ID for an access-key credential", async () => {
    mocks.findUnique.mockResolvedValue({
      ...APPLIANCE, awsAuthMode: "ACCESS_KEY", awsApplianceExternalId: null, awsVerifiedAt: null,
      awsExternalId: "client-ext", awsAccessKeyId: "k", awsSecretEnc: SEALED_KEY_FIXTURE,
    });
    await startDiscovery(null, form());
    const body = JSON.parse(mocks.fetch.mock.calls[0][1].body);
    expect(body).toMatchObject({ aws_auth_mode: "ACCESS_KEY", aws_external_id: "client-ext" });
  });

  it("shows what to re-save when the API refuses a stored credential (422)", async () => {
    mocks.findUnique.mockResolvedValue(APPLIANCE);
    mocks.fetch.mockResolvedValue({ ok: false, status: 422, text: async () => JSON.stringify({ detail: REFUSAL }) });
    const result = await startDiscovery(null, form());
    expect(result.error).toContain("Re-save this AWS credential");
    expect(result.error).toContain("exactly 12 digits");
    expect(failedMessages()).toEqual([result.error]);
  });

  it("tells the user the service is busy on a 503 and fails the job only while QUEUED", async () => {
    mocks.findUnique.mockResolvedValue(APPLIANCE);
    mocks.fetch.mockResolvedValue({ ok: false, status: 503, text: async () => "queue full" });
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    const result = await startDiscovery(null, form());
    error.mockRestore();
    expect(result.error).toMatch(/busy.*try again shortly/i);
    expect(failedMessages()).toEqual([result.error]);
    expect(mocks.jobUpdate).not.toHaveBeenCalled();
  });

  // CORE #324: a thrown fetch error (it can name hosts, addresses or provider
  // text) stays in the server log; the job row stores only the fixed message.
  it("stores the fixed unreachable message, not the thrown text, when /discovery/start throws", async () => {
    mocks.findUnique.mockResolvedValue(APPLIANCE);
    mocks.fetch.mockRejectedValue(new TypeError(UNREACHABLE_SENTINEL));
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    const result = await startDiscovery(null, form());
    expect(error).toHaveBeenCalled();
    error.mockRestore();
    expect(result.error).toBeDefined();
    expect(failedMessages()).toEqual([DISCOVERY_UNREACHABLE_MESSAGE]);
    expect(JSON.stringify(mocks.jobUpdateMany.mock.calls)).not.toContain("SENTINEL-324");
    expect(JSON.stringify(result)).not.toContain("SENTINEL-324");
    expect(displaySafeJobError(DISCOVERY_UNREACHABLE_MESSAGE, "aws")).toBe(DISCOVERY_UNREACHABLE_MESSAGE);
  });
});

describe("startAllDiscovery with appliance identity", () => {
  it("skips unverified appliance-identity credentials", async () => {
    const unverified = { ...APPLIANCE, id: "cred-2", label: "Pending AWS", awsVerifiedAt: null };
    mocks.findMany.mockResolvedValue([APPLIANCE, unverified]);
    // Review R4: the skipped label is returned and logged, not dropped silently.
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    expect(await startAllDiscovery(ENGAGEMENT)).toMatchObject({
      started: 1, alreadyRunning: 0, skippedUnverified: ["Pending AWS"],
    });
    expect(warn.mock.calls[0][1]).toEqual(["Pending AWS"]);
    warn.mockRestore();
    expect(mocks.jobCreate).toHaveBeenCalledTimes(1);
    expect(mocks.jobCreate.mock.calls[0][0].data.credentialId).toBe("cred-1");
  });

  it("starts nothing when every credential is unverified", async () => {
    mocks.findMany.mockResolvedValue([{ ...APPLIANCE, awsVerifiedAt: null }]);
    const result = await startAllDiscovery(ENGAGEMENT);
    expect(result.error).toMatch(/Test and save/);
    expect(result.error).toContain("Client AWS");
    expect(result.skippedUnverified).toEqual(["Client AWS"]);
    expect(mocks.fetch).not.toHaveBeenCalled();
  });

  it("records what to re-save on a job the API refused (422)", async () => {
    mocks.findMany.mockResolvedValue([APPLIANCE]);
    mocks.fetch.mockResolvedValue({ ok: false, status: 422, text: async () => JSON.stringify({ detail: REFUSAL }) });
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    await startAllDiscovery(ENGAGEMENT);
    error.mockRestore();
    const failed = failedMessages();
    expect(failed).toHaveLength(1);
    expect(failed[0]).toContain("Re-save this AWS credential");
    expect(failed[0]).not.toMatch(/^Error:/);
  });

  it("marks a 503 (queue full) job FAILED with the busy message, conditionally", async () => {
    mocks.findMany.mockResolvedValue([APPLIANCE]);
    mocks.fetch.mockResolvedValue({ ok: false, status: 503, text: async () => "queue full" });
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    const result = await startAllDiscovery(ENGAGEMENT);
    error.mockRestore();
    expect(result.error).toBeDefined();
    expect(failedMessages()).toEqual([expect.stringMatching(/busy.*try again shortly/i)]);
  });

  // CORE #324 review: a rejected fetch's text (hosts, addresses) stays in the server log.
  it("stores the fixed unreachable message, not the thrown text, when /discovery/start throws", async () => {
    mocks.findMany.mockResolvedValue([APPLIANCE]);
    mocks.fetch.mockRejectedValue(new TypeError(UNREACHABLE_SENTINEL));
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    const result = await startAllDiscovery(ENGAGEMENT);
    expect(error).toHaveBeenCalled();
    error.mockRestore();
    expect(failedMessages()).toEqual([DISCOVERY_UNREACHABLE_MESSAGE]);
    expect(JSON.stringify(mocks.jobUpdateMany.mock.calls)).not.toContain("SENTINEL-324");
    expect(JSON.stringify(result)).not.toContain("SENTINEL-324");
  });

  it("stores the fixed unreachable message when reading the error body throws", async () => {
    mocks.findMany.mockResolvedValue([APPLIANCE]);
    mocks.fetch.mockResolvedValue({ ok: false, status: 502, text: async () => { throw new Error(UNREACHABLE_SENTINEL); } });
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    await startAllDiscovery(ENGAGEMENT);
    error.mockRestore();
    expect(failedMessages()).toEqual([DISCOVERY_UNREACHABLE_MESSAGE]);
  });

  it("stores the status text, not a proxy's non-JSON body", async () => {
    mocks.findMany.mockResolvedValue([APPLIANCE]);
    mocks.fetch.mockResolvedValue({ ok: false, status: 502, text: async () => PROXY_BODY });
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    const result = await startAllDiscovery(ENGAGEMENT);
    error.mockRestore();
    expect(failedMessages()).toEqual(["Discovery failed to start (API error 502)."]);
    expect(JSON.stringify(mocks.jobUpdateMany.mock.calls)).not.toContain("SENTINEL-324");
    expect(JSON.stringify(result)).not.toContain("SENTINEL-324");
  });
});

describe("an unreadable credential is not an unreachable service (CORE #324)", () => {
  it("startDiscovery stores the credential message and sends nothing", async () => {
    mocks.findUnique.mockResolvedValue(UNREADABLE_KEY_CREDENTIAL);
    mocks.decrypt.mockImplementation(() => { throw new Error(DECRYPT_SENTINEL); });
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    const result = await startDiscovery(null, form());
    expect(error).toHaveBeenCalled();
    error.mockRestore();
    expect(mocks.fetch).not.toHaveBeenCalled();
    expect(failedMessages()).toEqual([DISCOVERY_CREDENTIAL_UNREADABLE_MESSAGE]);
    expect(result.error).toBe(DISCOVERY_CREDENTIAL_UNREADABLE_MESSAGE);
    expect(JSON.stringify(mocks.jobUpdateMany.mock.calls)).not.toContain("SENTINEL-324");
    expect(JSON.stringify(result)).not.toContain("SENTINEL-324");
  });

  it("startAllDiscovery stores the credential message and sends nothing", async () => {
    mocks.findMany.mockResolvedValue([UNREADABLE_KEY_CREDENTIAL]);
    mocks.decrypt.mockImplementation(() => { throw new Error(DECRYPT_SENTINEL); });
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    const result = await startAllDiscovery(ENGAGEMENT);
    expect(error).toHaveBeenCalled();
    error.mockRestore();
    expect(mocks.fetch).not.toHaveBeenCalled();
    expect(failedMessages()).toEqual([DISCOVERY_CREDENTIAL_UNREADABLE_MESSAGE]);
    expect(JSON.stringify(mocks.jobUpdateMany.mock.calls)).not.toContain("SENTINEL-324");
    expect(JSON.stringify(result)).not.toContain("SENTINEL-324");
  });
});

describe("startDiscovery stores only allow-listed start details (CORE #324)", () => {
  it("stores the status text, not a proxy's non-JSON body", async () => {
    mocks.findUnique.mockResolvedValue(APPLIANCE);
    mocks.fetch.mockResolvedValue({ ok: false, status: 502, text: async () => PROXY_BODY });
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    const result = await startDiscovery(null, form());
    error.mockRestore();
    expect(failedMessages()).toEqual(["Discovery failed to start (API error 502)."]);
    expect(JSON.stringify(mocks.jobUpdateMany.mock.calls)).not.toContain("SENTINEL-324");
    expect(JSON.stringify(result)).not.toContain("SENTINEL-324");
  });

  it("shows the fixed fallback for a 422 whose body is not an API refusal", async () => {
    mocks.findUnique.mockResolvedValue(APPLIANCE);
    mocks.fetch.mockResolvedValue({ ok: false, status: 422, text: async () => PROXY_BODY });
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    const result = await startDiscovery(null, form());
    error.mockRestore();
    expect(result.error).toBe("Discovery refused this credential. Re-save it on Cloud Credentials.");
    expect(failedMessages()).toEqual(["Discovery failed to start (API error 422)."]);
  });
});
