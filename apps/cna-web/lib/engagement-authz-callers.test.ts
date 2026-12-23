import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";
import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

/** Every `name` file at or below `dir`. */
function fsGlob(dir: string, name: string): string[] {
  const out: string[] = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name);
    if (entry.isDirectory()) out.push(...fsGlob(full, name));
    else if (entry.name === name) out.push(full);
  }
  return out;
}
import type { UserRole } from "@prisma/client";

// CORE ARCH-04: every server action and route handler that mutates an engagement
// or reads its work in progress, exercised against every role.
//
// `@/lib/authz` and `@/lib/engagement-authz` are deliberately NOT mocked — the
// real policy table and the real gate run here. Only `auth` (who is calling) and
// `prisma` (what their membership says) are faked, so a check removed from a call
// site shows up as a role suddenly being allowed through.

const mocks = vi.hoisted(() => ({
  auth: vi.fn(),
  member: vi.fn(),
  // mutating sinks — if any of these is touched by a denied role, the gate failed
  credentialUpdateMany: vi.fn(),
  credentialCreate: vi.fn(),
  credentialDeleteMany: vi.fn(),
  jobCreate: vi.fn(),
  deliverableCreate: vi.fn(),
  deliverableDeleteMany: vi.fn(),
  deliverableUpdateMany: vi.fn(),
  documentCreate: vi.fn(),
  documentDeleteMany: vi.fn(),
  findingDeleteMany: vi.fn(),
  findingCreateMany: vi.fn(),
  findingGroupBy: vi.fn(),
  transaction: vi.fn(),
  upload: vi.fn(),
  deleteBlob: vi.fn(),
  sign: vi.fn(),
  fetch: vi.fn(),
  // benign reads
  credentialFindMany: vi.fn(),
  credentialFindFirst: vi.fn(),
  credentialFindUnique: vi.fn(),
  deliverableFindUnique: vi.fn(),
  deliverableFindFirst: vi.fn(),
  deliverableFindMany: vi.fn(),
  documentFindMany: vi.fn(),
  documentFindFirst: vi.fn(),
  findingFindMany: vi.fn(),
  jobFindUnique: vi.fn(),
  jobFindFirst: vi.fn(),
  jobFindMany: vi.fn(),
  jobUpdate: vi.fn(),
  jobUpdateMany: vi.fn(),
  engagementFindUnique: vi.fn(),
  engagementCreate: vi.fn(),
  memberFindFirst: vi.fn(),
  engagementUpdate: vi.fn(),
}));

vi.mock("@/lib/auth", () => ({ auth: mocks.auth }));
vi.mock("@/lib/prisma", () => ({
  prisma: {
    engagementMember: { findUnique: mocks.member, findFirst: mocks.memberFindFirst },
    cloudCredential: {
      deleteMany: mocks.credentialDeleteMany,
      updateMany: mocks.credentialUpdateMany, create: mocks.credentialCreate,
      findMany: mocks.credentialFindMany, findFirst: mocks.credentialFindFirst,
      findUnique: mocks.credentialFindUnique,
    },
    discoveryJob: {
      create: mocks.jobCreate, update: mocks.jobUpdate, updateMany: mocks.jobUpdateMany,
      findUnique: mocks.jobFindUnique, findFirst: mocks.jobFindFirst, findMany: mocks.jobFindMany,
    },
    deliverable: {
      create: mocks.deliverableCreate, deleteMany: mocks.deliverableDeleteMany,
      updateMany: mocks.deliverableUpdateMany, update: vi.fn(),
      findUnique: mocks.deliverableFindUnique, findFirst: mocks.deliverableFindFirst,
      findMany: mocks.deliverableFindMany,
    },
    ingestedDocument: {
      create: mocks.documentCreate, deleteMany: mocks.documentDeleteMany,
      findMany: mocks.documentFindMany, findFirst: mocks.documentFindFirst,
    },
    finding: {
      deleteMany: mocks.findingDeleteMany, createMany: mocks.findingCreateMany,
      findMany: mocks.findingFindMany, groupBy: mocks.findingGroupBy,
    },
    engagement: {
      findUnique: mocks.engagementFindUnique, update: mocks.engagementUpdate,
      create: mocks.engagementCreate, delete: vi.fn(), updateMany: vi.fn(),
    },
    portalPublication: { create: vi.fn(), findMany: vi.fn() },
    // DATA-009: the audit trail. Not a "mutating sink" for this suite's
    // purposes — a denied role recording its own refusal is the intent — so
    // it is a bare spy rather than one of the `mocks` the assertions check.
    auditEvent: { create: vi.fn() },
    $transaction: mocks.transaction,
  },
}));
vi.mock("@/lib/blob", () => ({
  uploadEngagementFile: mocks.upload, uploadDeliverable: vi.fn(),
  deleteBlob: mocks.deleteBlob, deleteContainer: vi.fn(), generateSasUrl: mocks.sign,
}));
vi.mock("@/lib/storage", () => ({
  isBlobStorageAvailable: () => true,
  isPortalPublishingAvailable: () => true,
  STORAGE_UNAVAILABLE_MESSAGE: "storage unavailable",
  PORTAL_UNAVAILABLE_MESSAGE: "portal unavailable",
}));
vi.mock("@/lib/crypto", () => ({ encrypt: (v: string) => `enc:${v}`, decrypt: (v: string) => v }));
vi.mock("@/lib/rate-limit", () => ({ checkRateLimit: vi.fn().mockResolvedValue(true) }));
vi.mock("@/lib/api-client", () => ({ apiHeaders: () => ({}) }));
// Partial: the discovery-job route redacts through the real helpers (CORE #319).
vi.mock("@/lib/summarize-error", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/summarize-error")>()),
  sanitizeBackendDetail: (_: unknown, f: string) => f,
}));
vi.mock("@/lib/sanitize-href", () => ({ escapeHtml: (s: string) => s, sanitizeHref: (s: string) => s }));
vi.mock("@/lib/dedupe-findings", () => ({ dedupeDiscoveryFindings: vi.fn() }));
vi.mock("@/lib/openai", () => ({ analyzeEngagement: vi.fn().mockResolvedValue([]), generateDeliverableContent: vi.fn() }));
vi.mock("@/lib/report-orchestrator", () => ({ generateComprehensiveReport: vi.fn() }));
vi.mock("next/cache", () => ({ revalidatePath: vi.fn() }));
vi.mock("next/server", async () => {
  const actual = await vi.importActual<typeof import("next/server")>("next/server");
  return { ...actual, after: (fn: () => void) => void fn };
});
vi.mock("next/navigation", () => ({
  redirect: vi.fn(() => { throw new Error("test redirect"); }),
  notFound: vi.fn(() => { throw new Error("test notFound"); }),
}));

import {
  addAwsCredential, addBulkCredentials, addCloudCredential, deleteCloudCredential,
  prepareAwsApplianceCredential, testAwsConnection, testAzureConnection, verifyAwsApplianceCredential,
} from "../app/(dashboard)/engagements/[id]/cloud-credentials/actions";
import { cancelDiscovery, startAllDiscovery, startDiscovery } from "../app/(dashboard)/engagements/[id]/discovery/actions";
import { runAllAnalysis, runAnalysis } from "../app/(dashboard)/engagements/[id]/analysis/actions";
import {
  runAllComplianceChecks, runComplianceCheck, uploadDocument,
} from "../app/(dashboard)/engagements/[id]/documents/actions";
import {
  generateDiagramFromDiscovery, saveDiagramSource, saveDiagramXml, uploadDiagramExport,
} from "../app/(dashboard)/engagements/[id]/diagram/actions";
import {
  deleteDeliverable, generateAllAssessments, generateDeliverable, getDeliverableProgress,
  publishDeliverable,
} from "../app/(dashboard)/engagements/[id]/deliverables/actions";
import {
  createInteractiveAssessment, deleteDeliverableFromPortal, deleteDocument, publishClientPortal,
} from "../app/(dashboard)/engagements/[id]/client-deliverables/actions";
import { createEngagement, deleteEngagement } from "../app/(dashboard)/dashboard/actions";
import { GET as deliverableGET } from "../app/api/deliverables/[id]/route";
import { GET as csvGET } from "../app/api/generate-csv/route";
import { GET as jobGET } from "../app/api/discovery-jobs/[jobId]/route";
import { POST as chatPOST } from "../app/api/engagements/[id]/chat/route";

import { requireEngagement } from "./engagement-authz";
import { checkRateLimit } from "@/lib/rate-limit";
import { analyzeEngagement } from "@/lib/openai";

const ALL_ROLES: UserRole[] = ["CLIENT", "ANALYST", "REVIEWER", "ADMIN"];
const ENGAGEMENT = "eng-a";
// Stand-in for a required-but-unread string argument. Bound to a name rather than written inline
// so that no field whose name ends in Secret sits next to a quoted literal, which is the shape
// detect-secrets flags. These cases assert an authorization denial, so the value is never read.
const PLACEHOLDER = "s";

/** Sign in as a member of ENGAGEMENT holding `role`. Platform role is deliberately
 *  never ADMIN, so the engagement membership role is what decides. */
function signInAs(role: UserRole) {
  mocks.auth.mockResolvedValue({ user: { id: "user-a", role: "ANALYST" } });
  mocks.member.mockResolvedValue({ id: "m1", engagementId: ENGAGEMENT, userId: "user-a", role });
}

function form(extra: Record<string, string> = {}) {
  const data = new FormData();
  data.set("engagementId", ENGAGEMENT);
  data.set("credentialId", "cred-a");
  data.set("deliverableId", "deliv-a");
  data.set("documentId", "doc-a");
  data.set("label", "sub-one");
  data.set("tenantId", "11111111-1111-1111-1111-111111111111");
  data.set("spClientId", "sp-client");
  data.set("spClientSecret", "sp-secret");
  data.set("awsRoleArn", "arn:aws:iam::123456789012:role/CNA-ReadOnly");
  data.set("awsAccessKeyId", "AKIAEXAMPLE");
  data.set("awsSecretAccessKey", "fake-secret");
  data.set("type", "EXECUTIVE_SUMMARY");
  data.set("docType", "POLICY");
  data.set("framework", "nist");
  for (const [k, v] of Object.entries(extra)) data.set(k, v);
  return data;
}

function sourceForm() {
  const data = form();
  data.set("sourceFile", new File(["<mxfile/>"], "topology.drawio", { type: "text/xml" }));
  return data;
}
function exportForm() {
  const data = form();
  data.set("exportFile", new File(["png"], "topology.png", { type: "image/png" }));
  return data;
}
function uploadForm() {
  const data = form();
  data.set("file", new File(["hello"], "policy.txt", { type: "text/plain" }));
  return data;
}

const params = (id: string) => ({ params: Promise.resolve({ id }) });

/**
 * One protected entry point. `capability` is the capability it must require;
 * `mutators` are the sinks that must stay untouched when the role is denied.
 */
type Case = {
  name: string;
  capability: "credential:manage" | "discovery:run" | "analysis:run" | "document:manage"
    | "diagram:edit" | "deliverable:generate" | "deliverable:publish" | "engagement:readInternal";
  run: () => Promise<unknown>;
  mutators: () => ReturnType<typeof vi.fn>[];
  /** Roles holding the capability see this; denied roles must not. */
  denialError?: string;
};

const CASES: Case[] = [
  // ── cloud credentials ──────────────────────────────────────────────────────
  { name: "addCloudCredential", capability: "credential:manage", denialError: "Access denied.",
    run: () => addCloudCredential(null, form()), mutators: () => [mocks.credentialUpdateMany, mocks.credentialCreate] },
  { name: "addAwsCredential", capability: "credential:manage", denialError: "Access denied.",
    run: () => addAwsCredential(null, form()),
    mutators: () => [mocks.credentialUpdateMany, mocks.credentialCreate] },
  { name: "addBulkCredentials", capability: "credential:manage", denialError: "Access denied.",
    run: () => addBulkCredentials({
      engagementId: ENGAGEMENT, tenantId: "t", spClientId: "c", spClientSecret: PLACEHOLDER,
      subscriptions: [{ name: "sub-one", subscriptionId: "sub-1" }],
    }), mutators: () => [mocks.credentialUpdateMany, mocks.credentialCreate, mocks.transaction] },
  { name: "prepareAwsApplianceCredential", capability: "credential:manage", denialError: "Access denied.",
    run: () => {
      vi.stubEnv("CNA_APPLIANCE_CLOUD", "aws");
      mocks.credentialFindFirst.mockResolvedValue(null);
      return prepareAwsApplianceCredential({ engagementId: ENGAGEMENT, label: "synthetic-aws" });
    }, mutators: () => [mocks.credentialCreate, mocks.credentialUpdateMany] },
  { name: "verifyAwsApplianceCredential", capability: "credential:manage", denialError: "Access denied.",
    run: () => {
      vi.stubEnv("CNA_APPLIANCE_CLOUD", "aws");
      vi.mocked(checkRateLimit).mockResolvedValue(true);
      mocks.credentialFindFirst.mockResolvedValue({
        id: "cred-a", awsApplianceExternalId: `cna-${ENGAGEMENT}-${"0".repeat(32)}`,
      });
      return verifyAwsApplianceCredential({
        engagementId: ENGAGEMENT, label: "synthetic-aws",
        roleArn: "arn:aws:iam::000000000000:role/CNA-ReadOnly", regions: [],
      });
    }, mutators: () => [mocks.credentialCreate, mocks.credentialUpdateMany, mocks.fetch] },
  { name: "deleteCloudCredential", capability: "credential:manage", denialError: "Access denied.",
    run: () => deleteCloudCredential(null, form()), mutators: () => [mocks.credentialDeleteMany, mocks.findingDeleteMany] },

  // ── discovery ──────────────────────────────────────────────────────────────
  { name: "startDiscovery", capability: "discovery:run", denialError: "Access denied.",
    run: () => startDiscovery(null, form()), mutators: () => [mocks.jobCreate] },
  { name: "startAllDiscovery", capability: "discovery:run", denialError: "Access denied.",
    run: () => startAllDiscovery(ENGAGEMENT), mutators: () => [mocks.jobCreate, mocks.transaction] },
  { name: "cancelDiscovery", capability: "discovery:run", denialError: "Access denied.",
    run: () => cancelDiscovery("job-1"), mutators: () => [mocks.fetch, mocks.jobUpdateMany] },

  // ── analysis & compliance ──────────────────────────────────────────────────
  { name: "runAnalysis", capability: "analysis:run", denialError: "Access denied.",
    run: () => runAnalysis(null, form()), mutators: () => [mocks.findingCreateMany, mocks.findingDeleteMany] },
  { name: "runAllAnalysis", capability: "analysis:run", denialError: "Access denied.",
    run: () => runAllAnalysis(null, form()), mutators: () => [mocks.findingCreateMany, mocks.findingDeleteMany] },
  { name: "runComplianceCheck", capability: "analysis:run", denialError: "Access denied.",
    run: () => runComplianceCheck(null, form()), mutators: () => [mocks.findingCreateMany, mocks.findingDeleteMany] },
  { name: "runAllComplianceChecks", capability: "analysis:run", denialError: "Access denied.",
    run: () => runAllComplianceChecks(null, form()), mutators: () => [mocks.findingCreateMany, mocks.findingDeleteMany] },

  // ── documents ──────────────────────────────────────────────────────────────
  { name: "uploadDocument", capability: "document:manage", denialError: "Access denied.",
    run: () => uploadDocument(null, uploadForm()), mutators: () => [mocks.upload, mocks.documentCreate] },
  { name: "deleteDocument", capability: "document:manage",
    run: () => deleteDocument(form()), mutators: () => [mocks.documentDeleteMany, mocks.deleteBlob] },

  // ── diagrams ───────────────────────────────────────────────────────────────
  { name: "saveDiagramSource", capability: "diagram:edit", denialError: "Access denied.",
    run: () => saveDiagramSource(null, sourceForm()), mutators: () => [mocks.upload, mocks.documentCreate] },
  { name: "saveDiagramXml", capability: "diagram:edit", denialError: "Access denied.",
    run: () => saveDiagramXml(ENGAGEMENT, "<mxfile/>"), mutators: () => [mocks.upload, mocks.documentCreate] },
  { name: "uploadDiagramExport", capability: "diagram:edit", denialError: "Access denied.",
    run: () => uploadDiagramExport(null, exportForm()), mutators: () => [mocks.upload, mocks.documentCreate] },
  { name: "generateDiagramFromDiscovery", capability: "diagram:edit", denialError: "Access denied.",
    run: () => generateDiagramFromDiscovery(ENGAGEMENT), mutators: () => [mocks.upload, mocks.documentCreate] },

  // ── deliverable authoring ──────────────────────────────────────────────────
  { name: "generateDeliverable", capability: "deliverable:generate", denialError: "Access denied.",
    run: () => generateDeliverable(null, form()), mutators: () => [mocks.deliverableCreate] },
  { name: "generateAllAssessments", capability: "deliverable:generate", denialError: "Access denied.",
    run: () => generateAllAssessments(null, form()), mutators: () => [mocks.deliverableCreate] },
  { name: "deleteDeliverable", capability: "deliverable:generate",
    run: () => deleteDeliverable(form()), mutators: () => [mocks.deliverableDeleteMany, mocks.deleteBlob] },

  // ── publishing ─────────────────────────────────────────────────────────────
  { name: "publishDeliverable", capability: "deliverable:publish",
    run: () => publishDeliverable(form()), mutators: () => [mocks.deliverableUpdateMany, mocks.engagementUpdate] },
  { name: "createInteractiveAssessment", capability: "deliverable:publish", denialError: "Access denied.",
    run: () => createInteractiveAssessment(ENGAGEMENT), mutators: () => [mocks.deliverableCreate, mocks.deliverableDeleteMany] },
  { name: "deleteDeliverableFromPortal", capability: "deliverable:publish",
    run: () => deleteDeliverableFromPortal(form()), mutators: () => [mocks.deliverableDeleteMany, mocks.deleteBlob] },
  { name: "publishClientPortal", capability: "deliverable:publish", denialError: "Access denied.",
    run: () => publishClientPortal(ENGAGEMENT), mutators: () => [mocks.fetch] },

  // ── reading work in progress ───────────────────────────────────────────────
  { name: "getDeliverableProgress", capability: "engagement:readInternal",
    run: () => getDeliverableProgress("deliv-a"), mutators: () => [] },
];

// Which roles hold which capability — mirrors lib/authz.ts and is asserted
// against the real table in authz.test.ts.
const HOLDERS: Record<Case["capability"], UserRole[]> = {
  "credential:manage": ["ANALYST", "REVIEWER", "ADMIN"],
  "discovery:run": ["ANALYST", "REVIEWER", "ADMIN"],
  "analysis:run": ["ANALYST", "REVIEWER", "ADMIN"],
  "document:manage": ["ANALYST", "REVIEWER", "ADMIN"],
  "diagram:edit": ["ANALYST", "REVIEWER", "ADMIN"],
  "deliverable:generate": ["ANALYST", "REVIEWER", "ADMIN"],
  "deliverable:publish": ["REVIEWER", "ADMIN"],
  "engagement:readInternal": ["ANALYST", "REVIEWER", "ADMIN"],
};

beforeEach(() => {
  vi.resetAllMocks();
  vi.stubGlobal("fetch", mocks.fetch);
  vi.stubEnv("CNA_API_INTERNAL_URL", "http://cna-api.invalid");
  vi.stubEnv("CNA_APPLIANCE_CLOUD", "azure");
  vi.stubEnv("AZURE_STORAGE_ACCOUNT_NAME", "cnateststorage");

  mocks.fetch.mockResolvedValue({ ok: true, status: 200, json: async () => ({}), text: async () => "" });
  mocks.transaction.mockImplementation(async (work: unknown) => {
    if (typeof work === "function") {
      return work({ cloudCredential: { create: mocks.credentialCreate, updateMany: mocks.credentialUpdateMany } });
    }
    return [{ id: "job-1" }];
  });
  mocks.credentialUpdateMany.mockResolvedValue({ count: 1 });
  mocks.credentialCreate.mockResolvedValue({ id: "cred-a" });
  mocks.credentialFindMany.mockResolvedValue([{ id: "cred-a", engagementId: ENGAGEMENT, platform: "AZURE", subscriptionIds: [] }]);
  mocks.credentialFindFirst.mockResolvedValue({ id: "cred-a" });
  mocks.credentialFindUnique.mockResolvedValue({ id: "cred-a", engagementId: ENGAGEMENT, platform: "AZURE", subscriptionIds: [] });
  mocks.jobCreate.mockResolvedValue({ id: "job-1" });
  mocks.jobFindFirst.mockResolvedValue(null);
  mocks.jobFindMany.mockResolvedValue([]);
  mocks.jobFindUnique.mockResolvedValue({ id: "job-1", engagementId: ENGAGEMENT, status: "COMPLETED", engagement: { members: [] } });
  mocks.deliverableCreate.mockResolvedValue({ id: "deliv-a" });
  mocks.deliverableFindFirst.mockResolvedValue({ id: "deliv-a", blobPath: "deliverables/eng-a/r.md" });
  mocks.deliverableFindMany.mockResolvedValue([]);
  mocks.deliverableUpdateMany.mockResolvedValue({ count: 1 });
  mocks.deliverableFindUnique.mockResolvedValue({
    title: "Report", status: "COMPLETED", content: "# hi", blobPath: null,
    publishedAt: new Date(), engagementId: ENGAGEMENT, progressLog: "[]",
  });
  mocks.documentFindMany.mockResolvedValue([]);
  mocks.documentFindFirst.mockResolvedValue({ id: "doc-a", blobPath: "raw/eng-a/f.txt" });
  mocks.findingFindMany.mockResolvedValue([]);
  mocks.findingGroupBy.mockResolvedValue([]);
  mocks.engagementFindUnique.mockResolvedValue({ id: ENGAGEMENT, name: "E", clientOrg: "O", status: "ANALYSIS", members: [] });
  mocks.upload.mockResolvedValue("raw/eng-a/f.txt");
  mocks.sign.mockResolvedValue("https://signed.invalid/d");
});
afterEach(() => { vi.unstubAllEnvs(); vi.unstubAllGlobals(); });

describe.each(CASES)("$name requires $capability", ({ name, capability, run, mutators, denialError }) => {
  const allowed = HOLDERS[capability];

  for (const role of ALL_ROLES) {
    const isAllowed = allowed.includes(role);

    if (!isAllowed) {
      it(`refuses ${role} and performs no write`, async () => {
        signInAs(role);
        const result = await run().catch((e) => ({ threw: e }));
        for (const sink of mutators()) {
          expect(sink, `${name} wrote to a sink as ${role}`).not.toHaveBeenCalled();
        }
        if (denialError) {
          expect(result).toMatchObject({ error: denialError });
        }
      });
    } else {
      it(`lets ${role} past authorization`, async () => {
        signInAs(role);
        const result = await run().catch(() => null);
        // The gate is not what stopped it. Later-stage failures are fine here —
        // this asserts only that authorization did not reject the role.
        if (denialError && result && typeof result === "object" && "error" in result) {
          expect((result as { error?: string }).error).not.toBe(denialError);
        }
      });
    }
  }
});

describe("unauthenticated callers are refused before any write", () => {
  for (const { name, run, mutators, denialError } of CASES) {
    it(`refuses ${name}`, async () => {
      mocks.auth.mockResolvedValue(null);
      mocks.member.mockResolvedValue(null);
      const result = await run().catch((e) => ({ threw: e }));
      for (const sink of mutators()) {
        expect(sink, `${name} wrote to a sink while signed out`).not.toHaveBeenCalled();
      }
      if (denialError) {
        expect(result).toMatchObject({ error: "Not authenticated." });
      }
    });
  }
});

describe("a signed-in non-member is refused before any write", () => {
  for (const { name, run, mutators, denialError } of CASES) {
    it(`refuses ${name}`, async () => {
      mocks.auth.mockResolvedValue({ user: { id: "outsider", role: "ADMIN" } });
      mocks.member.mockResolvedValue(null);
      const result = await run().catch((e) => ({ threw: e }));
      for (const sink of mutators()) {
        expect(sink, `${name} wrote to a sink for a non-member`).not.toHaveBeenCalled();
      }
      if (denialError) {
        expect(result).toMatchObject({ error: "Access denied." });
      }
    });
  }
});

// ── route handlers ───────────────────────────────────────────────────────────

describe("GET /api/deliverables/[id]", () => {
  it.each(ALL_ROLES)("serves a published deliverable to %s", async (role) => {
    signInAs(role);
    const res = await deliverableGET(new Request("https://app.invalid"), params("deliv-a"));
    expect(res.status).toBe(200);
  });

  it("refuses an unpublished deliverable to CLIENT", async () => {
    signInAs("CLIENT");
    mocks.deliverableFindUnique.mockResolvedValue({
      title: "Draft", status: "COMPLETED", content: "# draft", blobPath: null,
      publishedAt: null, engagementId: ENGAGEMENT,
    });
    const res = await deliverableGET(new Request("https://app.invalid"), params("deliv-a"));
    expect(res.status).toBe(403);
    expect(mocks.sign).not.toHaveBeenCalled();
  });

  it.each(["ANALYST", "REVIEWER", "ADMIN"] as UserRole[])(
    "serves an unpublished deliverable to %s", async (role) => {
      signInAs(role);
      mocks.deliverableFindUnique.mockResolvedValue({
        title: "Draft", status: "COMPLETED", content: "# draft", blobPath: null,
        publishedAt: null, engagementId: ENGAGEMENT,
      });
      const res = await deliverableGET(new Request("https://app.invalid"), params("deliv-a"));
      expect(res.status).toBe(200);
    });

  it("refuses a non-member with 403 and signs nothing", async () => {
    mocks.auth.mockResolvedValue({ user: { id: "outsider", role: "ANALYST" } });
    mocks.member.mockResolvedValue(null);
    const res = await deliverableGET(new Request("https://app.invalid"), params("deliv-a"));
    expect(res.status).toBe(403);
    expect(mocks.sign).not.toHaveBeenCalled();
  });

  it("refuses a signed-out caller with 401", async () => {
    mocks.auth.mockResolvedValue(null);
    const res = await deliverableGET(new Request("https://app.invalid"), params("deliv-a"));
    expect(res.status).toBe(401);
  });
});

describe("GET /api/generate-csv", () => {
  const req = () =>
    new NextRequest(`https://app.invalid/api/generate-csv?engagementId=${ENGAGEMENT}&template=inventory`);

  it("refuses CLIENT with 403 — a raw export is not published output", async () => {
    signInAs("CLIENT");
    const res = await csvGET(req());
    expect(res.status).toBe(403);
  });

  it.each(["ANALYST", "REVIEWER", "ADMIN"] as UserRole[])("does not reject %s at the gate", async (role) => {
    signInAs(role);
    const res = await csvGET(req());
    expect(res.status).not.toBe(403);
    expect(res.status).not.toBe(401);
  });

  it("refuses a signed-out caller with 401", async () => {
    mocks.auth.mockResolvedValue(null);
    expect((await csvGET(req())).status).toBe(401);
  });
});

describe("GET /api/discovery-jobs/[jobId]", () => {
  const call = () => jobGET(new Request("https://app.invalid"), { params: Promise.resolve({ jobId: "job-1" }) });

  it("refuses CLIENT with 403", async () => {
    signInAs("CLIENT");
    expect((await call()).status).toBe(403);
  });

  it.each(["ANALYST", "REVIEWER", "ADMIN"] as UserRole[])("allows %s", async (role) => {
    signInAs(role);
    expect((await call()).status).toBe(200);
  });

  it("refuses a signed-out caller with 401", async () => {
    mocks.auth.mockResolvedValue(null);
    expect((await call()).status).toBe(401);
  });
});

describe("POST /api/engagements/[id]/chat", () => {
  const call = () =>
    chatPOST(
      new Request("https://app.invalid", {
        method: "POST",
        body: JSON.stringify({ messages: [{ role: "user", content: "hi" }] }),
      }),
      params(ENGAGEMENT),
    );

  it("refuses CLIENT with 403 — the copilot reads unpublished findings", async () => {
    signInAs("CLIENT");
    expect((await call()).status).toBe(403);
    expect(mocks.fetch).not.toHaveBeenCalled();
  });

  it.each(["ANALYST", "REVIEWER", "ADMIN"] as UserRole[])("does not reject %s at the gate", async (role) => {
    signInAs(role);
    const res = await call();
    expect(res.status).not.toBe(403);
    expect(res.status).not.toBe(401);
  });

  it("refuses a signed-out caller with 401", async () => {
    mocks.auth.mockResolvedValue(null);
    expect((await call()).status).toBe(401);
  });
});

// ── engagement teardown keeps its own rule ───────────────────────────────────

describe("deleteEngagement", () => {
  it.each(["CLIENT", "ANALYST", "REVIEWER"] as UserRole[])(
    "refuses engagement %s and deletes nothing", async (role) => {
      mocks.auth.mockResolvedValue({ user: { id: "user-a", role: "ANALYST" } });
      mocks.member.mockResolvedValue({ role });
      await deleteEngagement(form()).catch(() => null);
      expect(mocks.deleteBlob).not.toHaveBeenCalled();
    });

  it("allows an engagement ADMIN", async () => {
    mocks.auth.mockResolvedValue({ user: { id: "user-a", role: "ANALYST" } });
    mocks.member.mockResolvedValue({ role: "ADMIN" });
    await deleteEngagement(form()).catch(() => null);
    expect(mocks.deliverableFindMany).toHaveBeenCalled();
  });

  it("allows a platform ADMIN who is not a member", async () => {
    mocks.auth.mockResolvedValue({ user: { id: "user-a", role: "ADMIN" } });
    mocks.member.mockResolvedValue(null);
    await deleteEngagement(form()).catch(() => null);
    expect(mocks.deliverableFindMany).toHaveBeenCalled();
  });
});

// ── the page-level gate ──────────────────────────────────────────────────────

describe("requireEngagement", () => {
  it("returns the effective role to a page the caller may see", async () => {
    signInAs("ANALYST");
    await expect(requireEngagement(ENGAGEMENT, "engagement:readInternal")).resolves.toBe("ANALYST");
  });

  it("sends CLIENT to notFound for a page showing work in progress", async () => {
    signInAs("CLIENT");
    await expect(requireEngagement(ENGAGEMENT, "engagement:readInternal")).rejects.toThrow("test notFound");
  });

  it("lets CLIENT reach a page that needs only engagement:read", async () => {
    signInAs("CLIENT");
    await expect(requireEngagement(ENGAGEMENT, "engagement:read")).resolves.toBe("CLIENT");
  });

  it("sends a non-member to notFound", async () => {
    mocks.auth.mockResolvedValue({ user: { id: "outsider", role: "ADMIN" } });
    mocks.member.mockResolvedValue(null);
    await expect(requireEngagement(ENGAGEMENT, "engagement:read")).rejects.toThrow("test notFound");
  });

  it("sends a signed-out caller to notFound", async () => {
    mocks.auth.mockResolvedValue(null);
    await expect(requireEngagement(ENGAGEMENT, "engagement:read")).rejects.toThrow("test notFound");
  });

  it("elevates a platform ADMIN who is a CLIENT on the engagement", async () => {
    mocks.auth.mockResolvedValue({ user: { id: "user-a", role: "ADMIN" } });
    mocks.member.mockResolvedValue({ role: "CLIENT" });
    await expect(requireEngagement(ENGAGEMENT, "engagement:readInternal")).resolves.toBe("ADMIN");
  });
});

// Structural guard: the defect this change fixes was a whole surface — the
// engagement pages — authorizing on membership alone. A page added later with
// no gate would reopen it silently, so assert the gate is present in the source
// of every engagement page and of the engagement layout.
describe("every engagement page carries a role gate", () => {
  const dir = fileURLToPath(new URL("../app/(dashboard)/engagements/[id]", import.meta.url));
  const files = [
    ...fsGlob(dir, "page.tsx"),
    ...fsGlob(dir, "layout.tsx"),
  ];

  it("finds the pages at all, so a bad path cannot vacuously pass", () => {
    expect(files.length).toBeGreaterThanOrEqual(20);
  });

  it.each(files)("%s calls requireEngagement", (file) => {
    const source = readFileSync(file, "utf8");
    expect(source).toMatch(/requireEngagement\(/);
  });

  it("leaves no page authorizing on bare membership", () => {
    for (const file of files) {
      const source = readFileSync(file, "utf8");
      expect(source, `${file} still checks membership by hand`).not.toMatch(
        /members\.some\(\s*\(m\)\s*=>\s*m\.userId/,
      );
    }
  });
});

// ── platform-level: creating an engagement ───────────────────────────────────

describe("createEngagement", () => {
  it.each(["ANALYST", "REVIEWER", "ADMIN"] as UserRole[])("allows platform %s", async (role) => {
    mocks.auth.mockResolvedValue({ user: { id: "user-a", role } });
    mocks.engagementCreate.mockResolvedValue({ id: "eng-new" });
    await createEngagement(form({ name: "E", clientOrg: "O" })).catch(() => null);
    expect(mocks.engagementCreate).toHaveBeenCalled();
  });

  it("refuses a platform CLIENT, so a read-only user cannot self-grant ADMIN", async () => {
    mocks.auth.mockResolvedValue({ user: { id: "user-a", role: "CLIENT" } });
    await expect(createEngagement(form({ name: "E", clientOrg: "O" }))).rejects.toThrow(
      "Your role cannot create engagements.",
    );
    expect(mocks.engagementCreate).not.toHaveBeenCalled();
  });
});

// ── credential test probes ───────────────────────────────────────────────────
// The Azure probe takes no engagement id and is gated on the capability
// anywhere. The AWS probe is engagement-scoped (board CORE #193, security
// review F3): it is gated on credential:manage for THAT engagement.

describe("credential test probes", () => {
  const azure = () => testAzureConnection({ tenantId: "t", spClientId: "c", spClientSecret: PLACEHOLDER });
  const aws = () => testAwsConnection({
    engagementId: "eng-1", roleArn: "arn:aws:iam::123456789012:role/R", accessKeyId: "k", secretAccessKey: PLACEHOLDER,
  });

  it("refuses the azure probe to a user who manages credentials nowhere", async () => {
    mocks.auth.mockResolvedValue({ user: { id: "user-a", role: "CLIENT" } });
    mocks.memberFindFirst.mockResolvedValue(null);
    await expect(azure()).resolves.toMatchObject({ ok: false, error: "Access denied." });
    expect(mocks.fetch).not.toHaveBeenCalled();
  });

  it("refuses the aws probe to a non-member of the engagement", async () => {
    mocks.auth.mockResolvedValue({ user: { id: "user-a", role: "ANALYST" } });
    // A credential manager elsewhere is not enough: the probe is engagement-scoped.
    mocks.memberFindFirst.mockResolvedValue({ role: "ANALYST" });
    mocks.member.mockResolvedValue(null);
    await expect(aws()).resolves.toMatchObject({ ok: false, error: "Access denied." });
    expect(mocks.fetch).not.toHaveBeenCalled();
  });

  it.each([["azure", azure], ["aws", aws]] as const)(
    "refuses the %s probe to a signed-out caller", async (_n, call) => {
      mocks.auth.mockResolvedValue(null);
      await expect(call()).resolves.toMatchObject({ ok: false, error: "Not authenticated." });
      expect(mocks.fetch).not.toHaveBeenCalled();
    });

  it("allows the aws probe for a credential manager of the engagement", async () => {
    mocks.auth.mockResolvedValue({ user: { id: "user-a", role: "ANALYST" } });
    mocks.member.mockResolvedValue({ role: "ANALYST" });
    const result = await aws();
    expect(result).not.toMatchObject({ error: "Access denied." });
  });
});

// CORE #179 (M-3): the AI-calling compliance and interactive-assessment
// actions are throttled per user after the gate and before any AI call,
// read of assessment data, or write.
describe("AI-calling actions refuse an over-limit caller before any work", () => {
  const throttled = [
    { name: "runComplianceCheck", run: () => runComplianceCheck(null, form()), message: /Too many compliance checks/,
      sinks: () => [mocks.findingCreateMany, mocks.findingDeleteMany, mocks.documentFindMany] },
    { name: "runAllComplianceChecks", run: () => runAllComplianceChecks(null, form()), message: /Too many compliance checks/,
      sinks: () => [mocks.findingCreateMany, mocks.findingDeleteMany, mocks.documentFindMany] },
    { name: "createInteractiveAssessment", run: () => createInteractiveAssessment(ENGAGEMENT), message: /Too many assessment requests/,
      sinks: () => [mocks.deliverableCreate, mocks.deliverableDeleteMany, mocks.findingFindMany] },
  ];

  for (const { name, run, message, sinks } of throttled) {
    it(`${name} is rate limited per user`, async () => {
      signInAs("ADMIN");
      vi.mocked(checkRateLimit).mockResolvedValue(false);

      const result = await run();

      expect(result).toMatchObject({ error: expect.stringMatching(message) });
      expect(checkRateLimit).toHaveBeenCalledWith("user-a", name);
      expect(analyzeEngagement).not.toHaveBeenCalled();
      expect(mocks.fetch).not.toHaveBeenCalled();
      for (const sink of sinks()) expect(sink, `${name} touched a sink`).not.toHaveBeenCalled();
    });
  }
});