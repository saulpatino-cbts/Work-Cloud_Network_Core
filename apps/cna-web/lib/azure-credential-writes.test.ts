import { beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  audit: vi.fn(),
  authorize: vi.fn(),
  create: vi.fn(),
  encrypt: vi.fn(),
  revalidate: vi.fn(),
  transaction: vi.fn(),
  updateMany: vi.fn(),
}));

vi.mock("@/lib/prisma", () => ({
  prisma: {
    cloudCredential: {
      create: mocks.create,
      updateMany: mocks.updateMany,
      upsert: () => { throw new Error("Expected a platform-scoped credential write."); },
    },
    $transaction: mocks.transaction,
  },
}));
vi.mock("@/lib/audit", () => ({ recordAuditEvent: mocks.audit }));
vi.mock("@/lib/engagement-authz", () => ({ authorizeEngagement: mocks.authorize }));
vi.mock("@/lib/rate-limit", () => ({ checkRateLimit: vi.fn() }));
vi.mock("@/lib/crypto", () => ({ encrypt: mocks.encrypt }));
vi.mock("@/lib/api-client", () => ({ apiHeaders: vi.fn() }));
vi.mock("next/cache", () => ({ revalidatePath: mocks.revalidate }));

import {
  addBulkCredentials,
  addCloudCredential,
} from "@/app/(dashboard)/engagements/[id]/cloud-credentials/actions";

const ENGAGEMENT = "engagement-test";
const SHARED_LABEL = "shared-label";
const AZURE_LABEL = "existing-azure";
const NEW_LABEL = "new-azure";
const SUBMITTED_VALUE = "synthetic input";
const SEALED_VALUE = "synthetic ciphertext";
const CONFLICT = "A credential with this label already exists in another mode, or was changed while saving. Reload the page, then delete it or choose another label.";
const FIELDS = {
  tenantId: "default-tenant",
  subscriptionIds: ["sub-1", "sub-2"],
  spClientId: "client-test",
  spSecretEnc: SEALED_VALUE,
};

type Key = { engagementId: string; label: string };
type AzureFields = typeof FIELDS;
type NewAzureRow = Key & AzureFields & { platform: "AZURE" };
type Row = Key & Partial<AzureFields> & {
  id: string;
  platform: "AWS" | "AZURE";
  awsAuthMode?: "APPLIANCE_IDENTITY";
  awsApplianceExternalId?: string;
};
type UpdateFilter = Partial<Pick<Row, "engagementId" | "label" | "platform">>;

const AWS_ROW: Row = {
  id: "aws-row",
  engagementId: ENGAGEMENT,
  label: SHARED_LABEL,
  platform: "AWS",
  awsAuthMode: "APPLIANCE_IDENTITY",
  awsApplianceExternalId: "synthetic-external-id",
};
const AZURE_ROW: Row = {
  ...FIELDS,
  id: "azure-row",
  engagementId: ENGAGEMENT,
  label: AZURE_LABEL,
  platform: "AZURE",
  tenantId: "old-tenant",
  subscriptionIds: ["old-subscription"],
};

function sameKey(row: Row, key: Key) {
  return row.engagementId === key.engagementId && row.label === key.label;
}

function writes(rows: Row[]) {
  return {
    updateMany: vi.fn(async ({ where, data }: { where: UpdateFilter; data: AzureFields }) => {
      const matches = rows.filter((row) =>
        (where.engagementId === undefined || row.engagementId === where.engagementId) &&
        (where.label === undefined || row.label === where.label) &&
        (where.platform === undefined || row.platform === where.platform),
      );
      for (const row of matches) Object.assign(row, data);
      return { count: matches.length };
    }),
    create: vi.fn(async ({ data }: { data: NewAzureRow }) => {
      if (rows.some((row) => sameKey(row, data))) {
        throw Object.assign(new Error("Synthetic database detail"), { code: "P2002" });
      }
      const row = { ...data, id: `new-credential-${rows.length}` };
      rows.push(row);
      return row;
    }),
  };
}

function useStore(...seed: Row[]) {
  // A single batch works on a snapshot; only a resolved callback commits.
  const committed = structuredClone(seed);
  const staged = structuredClone(seed);
  const txWrites = writes(staged);
  const rootWrites = writes(committed);
  mocks.create.mockImplementation(rootWrites.create);
  mocks.updateMany.mockImplementation(rootWrites.updateMany);
  function simulateTransactionDuration(durationMs: number) {
    mocks.transaction.mockImplementation(async (
      work: (tx: { cloudCredential: typeof txWrites }) => Promise<void>,
      options?: { timeout?: number },
    ) => {
      await work({ cloudCredential: txWrites });
      if (durationMs > (options?.timeout ?? 5_000)) {
        throw Object.assign(new Error("Synthetic transaction detail"), { code: "P2028" });
      }
      committed.splice(0, committed.length, ...staged);
    });
  }
  simulateTransactionDuration(0);
  return { committed, staged, txWrites, simulateTransactionDuration };
}

function single(label: string) {
  const form = new FormData();
  form.set("engagementId", ENGAGEMENT);
  form.set("label", ` ${label} `);
  form.set("tenantId", FIELDS.tenantId);
  form.set("subscriptionIds", "sub-1, , sub-2");
  form.set("spClientId", FIELDS.spClientId);
  form.set("spClientSecret", SUBMITTED_VALUE);
  return addCloudCredential(null, form);
}

function bulk(subscriptions: Parameters<typeof addBulkCredentials>[0]["subscriptions"]) {
  return addBulkCredentials({
    engagementId: ENGAGEMENT,
    tenantId: ` ${FIELDS.tenantId} `,
    spClientId: FIELDS.spClientId,
    spClientSecret: SUBMITTED_VALUE,
    subscriptions,
  });
}

function expectNoSuccessEffects() {
  expect(mocks.audit).not.toHaveBeenCalled();
  expect(mocks.revalidate).not.toHaveBeenCalled();
}

function expectSuccessEffects() {
  expect(mocks.encrypt).toHaveBeenCalledExactlyOnceWith(SUBMITTED_VALUE);
  expect(mocks.audit).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
    action: "credential.save",
    engagementId: ENGAGEMENT,
    metadata: expect.objectContaining({ platform: "AZURE" }),
  }));
  const audit = JSON.stringify(mocks.audit.mock.calls);
  expect(audit).not.toContain(SUBMITTED_VALUE);
  expect(audit).not.toContain(SEALED_VALUE);
  expect(mocks.revalidate).toHaveBeenCalledExactlyOnceWith(`/engagements/${ENGAGEMENT}`);
}

beforeEach(() => {
  vi.resetAllMocks();
  mocks.authorize.mockResolvedValue({ ok: true, userId: "user-test", role: "ANALYST" });
  mocks.encrypt.mockReturnValue(SEALED_VALUE);
});

describe("single Azure credential write", () => {
  it("returns the fixed conflict and leaves the AWS row unchanged", async () => {
    const { committed } = useStore(AWS_ROW);

    const result = await single(SHARED_LABEL);

    expect(committed).toEqual([AWS_ROW]);
    expect(result).toEqual({ error: CONFLICT });
    expectNoSuccessEffects();
  });

  it("updates the same Azure row without creating a new one", async () => {
    const { committed } = useStore(AZURE_ROW);

    await expect(single(AZURE_LABEL)).resolves.toEqual({ success: true });

    expect(committed).toEqual([{ ...AZURE_ROW, ...FIELDS }]);
    expect(mocks.create).not.toHaveBeenCalled();
    expectSuccessEffects();
  });

  it("creates an Azure row without touching other engagements or labels", async () => {
    const otherEngagementRow = { ...AZURE_ROW, id: "other-engagement-row", engagementId: "other-engagement" };
    const otherLabelRow = { ...AZURE_ROW, label: NEW_LABEL };
    const { committed } = useStore(otherEngagementRow, otherLabelRow);

    await expect(single(AZURE_LABEL)).resolves.toEqual({ success: true });

    expect(committed).toEqual([
      otherEngagementRow,
      otherLabelRow,
      { ...FIELDS, id: expect.any(String), engagementId: ENGAGEMENT, label: AZURE_LABEL, platform: "AZURE" },
    ]);
    expectSuccessEffects();
  });
});

describe("bulk Azure credential write", () => {
  it("rolls back a prior Azure update and insert if an AWS row has the last label", async () => {
    const { committed, staged } = useStore(AZURE_ROW, AWS_ROW);

    const result = await bulk([
      { name: AZURE_LABEL, subscriptionId: "replacement-subscription" },
      { name: NEW_LABEL, subscriptionId: "new-subscription" },
      { name: SHARED_LABEL, subscriptionId: "shared-subscription" },
    ]);

    expect(committed).toEqual([AZURE_ROW, AWS_ROW]);
    expect(staged).toEqual([
      { ...AZURE_ROW, ...FIELDS, subscriptionIds: ["replacement-subscription"] },
      AWS_ROW,
      { ...FIELDS, id: expect.any(String), engagementId: ENGAGEMENT, label: NEW_LABEL, platform: "AZURE", subscriptionIds: ["new-subscription"] },
    ]);
    expect(result).toEqual({ error: CONFLICT });
    expectNoSuccessEffects();
  });

  it("commits beyond Prisma's default timeout, using the last duplicate and each effective tenant", async () => {
    const { committed, txWrites, simulateTransactionDuration } = useStore(AZURE_ROW);
    simulateTransactionDuration(6_000);

    await expect(bulk([
      { name: AZURE_LABEL, subscriptionId: "discarded-subscription", tenantId: "discarded-tenant" },
      { name: NEW_LABEL, subscriptionId: "new-subscription", tenantId: " " },
      { name: AZURE_LABEL, subscriptionId: "replacement-subscription", tenantId: " tenant-override " },
    ])).resolves.toEqual({ success: true, count: 2 });

    expect(committed).toEqual([
      { ...AZURE_ROW, ...FIELDS, tenantId: "tenant-override", subscriptionIds: ["replacement-subscription"] },
      { ...FIELDS, id: expect.any(String), engagementId: ENGAGEMENT, label: NEW_LABEL, platform: "AZURE", subscriptionIds: ["new-subscription"] },
    ]);
    expect(mocks.transaction).toHaveBeenCalledOnce();
    expect(txWrites.updateMany).toHaveBeenCalledTimes(2);
    expect(txWrites.create).toHaveBeenCalledOnce();
    expectSuccessEffects();
  });

  it("reports a fixed transaction error without committing staged writes or success effects", async () => {
    const { committed, staged, simulateTransactionDuration } = useStore(AZURE_ROW);
    simulateTransactionDuration(31_000);

    await expect(bulk([
      { name: AZURE_LABEL, subscriptionId: "replacement-subscription" },
      { name: NEW_LABEL, subscriptionId: "new-subscription" },
    ])).resolves.toEqual({ error: "The bulk save could not finish. Try again with fewer subscriptions." });

    expect(staged).toHaveLength(2);
    expect(committed).toEqual([AZURE_ROW]);
    expectNoSuccessEffects();
  });
});

it.each(["single", "bulk"])("does not treat an unrelated %s write error as a conflict", async (kind) => {
  const { committed, txWrites } = useStore();
  const error = Object.assign(new Error("Synthetic connection failure"), { code: "P1001" });
  (kind === "single" ? mocks.create : txWrites.create).mockRejectedValueOnce(error);

  const result = kind === "single"
    ? single(NEW_LABEL)
    : bulk([{ name: NEW_LABEL, subscriptionId: "new-subscription" }]);
  await expect(result).rejects.toBe(error);

  expect(committed).toEqual([]);
  expectNoSuccessEffects();
});
