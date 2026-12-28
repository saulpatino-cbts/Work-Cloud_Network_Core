import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  auth: vi.fn(), member: vi.fn(), deliverable: vi.fn(), document: vi.fn(),
  documents: vi.fn(), deliverables: vi.fn(), removeDeliverable: vi.fn(),
  removeDocument: vi.fn(), removeEngagement: vi.fn(), upload: vi.fn(),
  createDocument: vi.fn(), updateEngagement: vi.fn(),
  deleteBlob: vi.fn(), deleteContainer: vi.fn(), sign: vi.fn(),
  fetch: vi.fn(),
  // CORE #260: publishing now records the portal access token it minted, and
  // revoking withdraws every live one for the engagement.
  createPortalToken: vi.fn(), revokePortalTokens: vi.fn(),
  recordAuditEvent: vi.fn(), recordRefusedAttempt: vi.fn(),
}));
vi.mock("@/lib/auth", () => ({ auth: mocks.auth }));
vi.mock("@/lib/prisma", () => ({ prisma: {
  engagementMember: { findUnique: mocks.member },
  deliverable: {
    findUnique: mocks.deliverable, findFirst: mocks.deliverable,
    findMany: mocks.deliverables, deleteMany: mocks.removeDeliverable,
  },
  ingestedDocument: {
    findFirst: mocks.document, findMany: mocks.documents,
    deleteMany: mocks.removeDocument, create: mocks.createDocument,
  },
  engagement: {
    delete: mocks.removeEngagement, updateMany: mocks.updateEngagement,
    // DATA-009: deleteEngagement reads the label before the cascade so the
    // audit row can still name what was torn down.
    findUnique: vi.fn().mockResolvedValue({ name: "e", clientOrg: "o" }),
  },
  auditEvent: { create: vi.fn() },
  portalAccessToken: {
    create: mocks.createPortalToken, updateMany: mocks.revokePortalTokens,
  },
} }));
vi.mock("@/lib/audit", () => ({
  recordAuditEvent: mocks.recordAuditEvent,
  // Board CORE #261: the engagement gate records a refusal through this.
  recordRefusedAttempt: mocks.recordRefusedAttempt,
}));
vi.mock("@/lib/blob", () => ({
  deleteBlob: mocks.deleteBlob, deleteContainer: mocks.deleteContainer,
  generateSasUrl: mocks.sign, uploadEngagementFile: mocks.upload,
  uploadDeliverable: vi.fn(), generatePortalObjectUrl: vi.fn(),
}));
vi.mock("@/lib/storage", async () => await import("./storage"));
vi.mock("@/lib/openai", () => ({ generateDeliverableContent: vi.fn(), analyzeEngagement: vi.fn() }));
vi.mock("@/lib/report-orchestrator", () => ({ generateComprehensiveReport: vi.fn() }));
vi.mock("@/lib/rate-limit", () => ({ checkRateLimit: vi.fn() }));
vi.mock("@/lib/api-client", () => ({ apiHeaders: vi.fn() }));
vi.mock("@/lib/summarize-error", () => ({ sanitizeBackendDetail: vi.fn() }));
vi.mock("@/lib/sanitize-href", () => ({ escapeHtml: vi.fn(), sanitizeHref: vi.fn() }));
vi.mock("next/cache", () => ({ revalidatePath: vi.fn() }));
vi.mock("next/navigation", () => ({
  redirect: vi.fn(() => { throw new Error("test redirect"); }),
}));

import { GET } from "../app/api/deliverables/[id]/route";
import { deleteEngagement } from "../app/(dashboard)/dashboard/actions";
import { deleteDeliverable } from "../app/(dashboard)/engagements/[id]/deliverables/actions";
import {
  deleteDeliverableFromPortal, deleteDocument, publishClientPortal, revokePortalAccess,
} from "../app/(dashboard)/engagements/[id]/client-deliverables/actions";
import { uploadDocument } from "../app/(dashboard)/engagements/[id]/documents/actions";
import { saveDiagramSource } from "../app/(dashboard)/engagements/[id]/diagram/actions";
import { PORTAL_BASE_URL_UNAVAILABLE, portalSigningKeyId } from "./portal-token";

function form() {
  const data = new FormData();
  data.set("engagementId", "eng-a");
  data.set("deliverableId", "report-a");
  data.set("documentId", "document-a");
  return data;
}

beforeEach(() => {
  vi.resetAllMocks();
  vi.stubGlobal("fetch", mocks.fetch);
  vi.stubEnv("CNA_APPLIANCE_CLOUD", "aws");
  vi.stubEnv("CNA_STORAGE_BUCKET", "cna-test-artifacts");
  vi.stubEnv("AZURE_STORAGE_ACCOUNT_NAME", "cnateststorage");
  // CORE #260: an appliance-mediated portal link is signed with a key derived
  // from CREDENTIAL_ENCRYPTION_KEY and addressed at the appliance's own public
  // origin, so publishing needs both configured. Not a credential: 32 zero
  // bytes, base64, present only so the signing path runs under test.
  vi.stubEnv("CREDENTIAL_ENCRYPTION_KEY", Buffer.alloc(32).toString("base64"));
  vi.stubEnv("NEXTAUTH_URL", "https://appliance.invalid");
  mocks.auth.mockResolvedValue({ user: { id: "user-a", role: "ANALYST" } });
  mocks.member.mockResolvedValue({ role: "ADMIN" });
  mocks.deliverable.mockResolvedValue({
    engagementId: "eng-a", status: "COMPLETED", content: null,
    blobPath: "deliverables/eng-a/report.md",
    engagement: { members: [{ userId: "user-a" }] },
  });
  mocks.document.mockResolvedValue({ blobPath: "raw-artifacts/eng-a/file.txt" });
  mocks.documents.mockResolvedValue([{ blobPath: "raw-artifacts/eng-a/file.txt" }]);
  mocks.deliverables.mockResolvedValue([{ blobPath: "deliverables/eng-a/report.md" }]);
  mocks.sign.mockResolvedValue("https://signed.invalid/download");
  mocks.upload.mockResolvedValue("raw-artifacts/eng-a/file.txt");
});
afterEach(() => { vi.unstubAllEnvs(); vi.unstubAllGlobals(); });

describe.each(["aws", "azure"])("%s authorized storage callers", (cloud) => {
  beforeEach(() => vi.stubEnv("CNA_APPLIANCE_CLOUD", cloud));

  it("passes the record's engagement to signing only after download membership authorization", async () => {
    const response = await GET(new Request("https://app.invalid/api/deliverables/report-a"), {
      params: Promise.resolve({ id: "report-a" }),
    });
    expect(response.status).toBe(302);
    expect(mocks.sign).toHaveBeenCalledWith("deliverables/eng-a/report.md", "eng-a");
    expect(response.headers.get("location")).toBe("https://signed.invalid/download");
    expect(response.headers.get("cache-control")).toBe("private, no-store");
  });

  it("rejects unauthenticated and cross-engagement downloads without signing", async () => {
    mocks.auth.mockResolvedValueOnce(null);
    const params = () => ({ params: Promise.resolve({ id: "report-a" }) });
    expect((await GET(new Request("https://app.invalid"), params())).status).toBe(401);
    // Authorization now resolves the caller's membership row for the engagement
    // the deliverable belongs to (CORE ARCH-04); no membership means 403.
    mocks.member.mockResolvedValueOnce(null);
    expect((await GET(new Request("https://app.invalid"), params())).status).toBe(403);
    expect(mocks.sign).not.toHaveBeenCalled();
  });

  it("returns a clean unavailable response for a misconfigured download backend", async () => {
    vi.stubEnv("CNA_STORAGE_BUCKET", undefined);
    vi.stubEnv("AZURE_STORAGE_ACCOUNT_NAME", undefined);
    const response = await GET(new Request("https://app.invalid"), { params: Promise.resolve({ id: "report-a" }) });
    expect(response.status).toBe(501);
    expect(mocks.sign).not.toHaveBeenCalled();
  });

  it.each([
    ["assessment", deleteDeliverable], ["portal deliverable", deleteDeliverableFromPortal],
    ["document", deleteDocument],
  ] as const)("scopes %s deletion lookup and storage cleanup to the authorized engagement", async (kind, action) => {
    await action(form());
    expect(mocks.member).toHaveBeenCalledWith({
      where: { engagementId_userId: { engagementId: "eng-a", userId: "user-a" } },
    });
    const document = kind === "document";
    expect(document ? mocks.document : mocks.deliverable).toHaveBeenCalledWith({
      where: { id: document ? "document-a" : "report-a", engagementId: "eng-a" },
      // CORE #164: deliverable deletes also read the lease, to refuse a live generation.
      select: document ? { blobPath: true } : { blobPath: true, status: true, heartbeatAt: true, updatedAt: true },
    });
    expect(mocks.deleteBlob).toHaveBeenCalledWith(
      document ? "raw-artifacts/eng-a/file.txt" : "deliverables/eng-a/report.md", "eng-a",
    );
  });

  it.each([deleteDeliverable, deleteDeliverableFromPortal, deleteDocument])(
    "never calls storage when membership or the engagement-scoped row is absent", async (action) => {
      mocks.member.mockResolvedValueOnce(null);
      await action(form());
      mocks.deliverable.mockResolvedValue(null);
      mocks.document.mockResolvedValue(null);
      await action(form());
      expect(mocks.deleteBlob).not.toHaveBeenCalled();
      expect(mocks.removeDocument).not.toHaveBeenCalled();
      expect(mocks.removeDeliverable).not.toHaveBeenCalled();
    },
  );

  it("keeps engagement teardown admin-only and passes exact scope to both storage deletion operations", async () => {
    mocks.member.mockResolvedValueOnce({ role: "ANALYST" });
    await deleteEngagement(form());
    expect(mocks.deleteBlob).not.toHaveBeenCalled();
    expect(mocks.removeEngagement).not.toHaveBeenCalled();
    await expect(deleteEngagement(form())).rejects.toThrow("test redirect");
    expect(mocks.deleteBlob).toHaveBeenCalledWith("raw-artifacts/eng-a/file.txt", "eng-a");
    expect(mocks.deleteBlob).toHaveBeenCalledWith("deliverables/eng-a/report.md", "eng-a");
    expect(mocks.deleteContainer).toHaveBeenCalledWith("portal-eng-a", "eng-a");
    expect(mocks.removeEngagement).toHaveBeenCalledWith({ where: { id: "eng-a" } });
  });

  it("enables document and nested diagram uploads only after membership authorization", async () => {
    const documentForm = form();
    documentForm.set("docType", "NETWORK_DIAGRAM");
    documentForm.set("file", new File(["text"], "notes.txt", { type: "text/plain" }));
    mocks.member.mockResolvedValueOnce(null);
    expect(await uploadDocument(null, documentForm)).toEqual({ error: "Access denied." });
    expect(mocks.upload).not.toHaveBeenCalled();
    expect(await uploadDocument(null, documentForm)).toEqual({ success: true });
    expect(mocks.upload).toHaveBeenCalledWith("eng-a", "notes.txt", Buffer.from("text"), "text/plain");
    const diagramForm = form();
    diagramForm.set("sourceFile", new File(["<mxfile/>"], "map.drawio", { type: "application/xml" }));
    expect(await saveDiagramSource(null, diagramForm)).toEqual({ success: true });
    expect(mocks.upload).toHaveBeenLastCalledWith(
      "eng-a", expect.stringMatching(/^diagrams\/\d+-map.drawio$/), Buffer.from("<mxfile/>"), "application/xml",
    );
  });
});

it("disables external portal publishing only when storage is unconfigured", async () => {
  // CORE #70: the API now selects its portal deployer from CNA_APPLIANCE_CLOUD,
  // so the remaining guard is an appliance with no storage configured at all.
  vi.stubEnv("CNA_STORAGE_BUCKET", undefined);
  expect(await publishClientPortal("eng-a")).toEqual({
    error: "External client portal publishing is not available on this appliance.",
  });
  expect(mocks.fetch).not.toHaveBeenCalled();
});

/**
 * CORE #260: an appliance-mediated publication answers with the scope it wrote
 * into and the name it gave the portal page. Without both, `publishClientPortal`
 * writes no token row.
 */
function publishResponse(extra: Record<string, unknown> = {}) {
  return {
    ok: true,
    json: async () => ({
      portal_url: "https://appliance.invalid/api/portal/tok",
      expires_at: "later", deliverable_count: 1,
      storage_scope: "portal-eng-a", index_object: "index.html",
      ...extra,
    }),
  };
}

/** The parsed JSON body of the single `/publish` call that was made. */
function publishBody(): Record<string, unknown> {
  expect(mocks.fetch).toHaveBeenCalledTimes(1);
  const init = mocks.fetch.mock.calls[0][1] as { body: string };
  return JSON.parse(init.body) as Record<string, unknown>;
}

describe.each(["aws", "azure"])("%s API portal publishing", (cloud) => {
  beforeEach(() => {
    vi.stubEnv("CNA_APPLIANCE_CLOUD", cloud);
    vi.stubEnv("CNA_API_INTERNAL_URL", "https://api.invalid");
  });

  it("gates publishing on membership before any API call", async () => {
    mocks.member.mockResolvedValueOnce(null);
    expect(await publishClientPortal("eng-a")).toEqual({ error: "Access denied." });
    expect(mocks.fetch).not.toHaveBeenCalled();
    expect(mocks.createPortalToken).not.toHaveBeenCalled();
  });

  it("sends the engagement, the bounded TTL and an appliance link base", async () => {
    mocks.fetch.mockResolvedValue(publishResponse());
    await publishClientPortal("eng-a");
    expect(mocks.fetch).toHaveBeenCalledWith(
      "https://api.invalid/publish", expect.objectContaining({ method: "POST" }),
    );
    const body = publishBody();
    expect(body.engagement_id).toBe("eng-a");
    expect(body.ttl_hours).toBe(168);
    // The link points at THIS appliance, over https, under the portal route —
    // never at cloud storage. The token itself is not asserted here; its
    // contents are `portal-token.test.ts`'s subject.
    expect(body.portal_link_base).toMatch(
      /^https:\/\/appliance\.invalid\/api\/portal\/v1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/,
    );
  });

  it("caps a caller's requested TTL at the 30-day token ceiling", async () => {
    mocks.fetch.mockResolvedValue(publishResponse());
    await publishClientPortal("eng-a", 24 * 365);
    expect(publishBody().ttl_hours).toBe(30 * 24);
  });

  it("records the minted token only after the API confirms the publication", async () => {
    mocks.fetch.mockResolvedValue(publishResponse());
    await publishClientPortal("eng-a");
    expect(mocks.createPortalToken).toHaveBeenCalledWith({
      data: expect.objectContaining({
        engagementId: "eng-a", scope: "portal-eng-a",
        cloud, indexObject: "index.html",
      }),
    });
    // The id written is the `jti` inside the link that was sent, so a
    // presented token joins to this row and to nothing else.
    const data = mocks.createPortalToken.mock.calls[0][0].data as { id: string };
    const sent = publishBody().portal_link_base as string;
    const payload = sent.split("/api/portal/")[1].split(".")[1];
    expect(JSON.parse(Buffer.from(payload, "base64url").toString("utf8")).jti).toBe(data.id);
  });

  it("records which key signed the token, so a key switch can be flagged (CORE #308)", async () => {
    mocks.fetch.mockResolvedValue(publishResponse());
    await publishClientPortal("eng-a");
    const data = mocks.createPortalToken.mock.calls[0][0].data as { signingKeyId: string };
    expect(data.signingKeyId).toBe(portalSigningKeyId());
  });

  it("SUPERSEDES every older live link for the engagement when it republishes", async () => {
    // The publish overwrote the objects the older links address, so they now
    // resolve to content nobody published for their holders — and the
    // "Withdraw" control only shows the newest link, so an older one would
    // survive a withdrawal the operator believed was complete.
    mocks.revokePortalTokens.mockResolvedValue({ count: 2 });
    mocks.fetch.mockResolvedValue(publishResponse());
    await publishClientPortal("eng-a");
    expect(mocks.revokePortalTokens).toHaveBeenCalledWith({
      where: { engagementId: "eng-a", revokedAt: null, expiresAt: { gt: expect.any(Date) } },
      data: { revokedAt: expect.any(Date), revokedById: "user-a" },
    });
    expect(mocks.recordAuditEvent).toHaveBeenCalledWith(
      expect.objectContaining({
        action: "portal.access.revoke",
        metadata: expect.objectContaining({ revokedCount: 2, reason: "superseded-by-republish" }),
      }),
    );
  });

  it("supersedes nothing, and records nothing, on a first publication", async () => {
    mocks.revokePortalTokens.mockResolvedValue({ count: 0 });
    mocks.fetch.mockResolvedValue(publishResponse());
    await publishClientPortal("eng-a");
    expect(mocks.recordAuditEvent).not.toHaveBeenCalledWith(
      expect.objectContaining({ action: "portal.access.revoke" }),
    );
  });

  it("writes no token row when the API answers without an appliance portal", async () => {
    // An older API image: it published, but with direct signed URLs. The link
    // already handed out must authenticate to nothing.
    mocks.fetch.mockResolvedValue(
      publishResponse({ storage_scope: null, index_object: null }),
    );
    const result = await publishClientPortal("eng-a");
    expect(result.error).toContain("did not return an appliance-mediated portal");
    expect(mocks.createPortalToken).not.toHaveBeenCalled();
  });

  it("refuses to publish when the appliance has no https public origin", async () => {
    vi.stubEnv("NEXTAUTH_URL", "http://localhost:3000");
    expect(await publishClientPortal("eng-a")).toEqual({
      error: PORTAL_BASE_URL_UNAVAILABLE,
    });
    expect(mocks.fetch).not.toHaveBeenCalled();
  });
});

/**
 * Board CORE #260. Revocation is the capability the indirection design was
 * chosen for: no SAS, pre-signed URL or CloudFront signed URL can be withdrawn
 * before it expires, and a 30-day bearer link that outlives a client
 * relationship is a materially different risk from a 7-day one.
 */
describe("withdrawing a client portal link", () => {
  beforeEach(() => mocks.revokePortalTokens.mockResolvedValue({ count: 2 }));

  it("withdraws every live link for the engagement, and only that engagement", async () => {
    expect(await revokePortalAccess("eng-a")).toEqual({ revokedCount: 2 });
    expect(mocks.revokePortalTokens).toHaveBeenCalledWith({
      where: { engagementId: "eng-a", revokedAt: null, expiresAt: { gt: expect.any(Date) } },
      data: { revokedAt: expect.any(Date), revokedById: "user-a" },
    });
  });

  it("needs the same authority that issues a link", async () => {
    mocks.member.mockResolvedValueOnce(null);
    expect(await revokePortalAccess("eng-a")).toEqual({ error: "Access denied." });
    expect(mocks.revokePortalTokens).not.toHaveBeenCalled();
  });

  it("records who withdrew it", async () => {
    await revokePortalAccess("eng-a");
    expect(mocks.recordAuditEvent).toHaveBeenCalledWith(expect.objectContaining({
      action: "portal.access.revoke", actorId: "user-a", engagementId: "eng-a",
      metadata: { revokedCount: 2 },
    }));
  });

  it("reports a failure rather than claiming a link was withdrawn", async () => {
    // `…Once`, not a persistent implementation: a failing implementation left
    // in place outlives this test and the next call to it rejects with nobody
    // waiting, which surfaces as an unhandled rejection charged to whichever
    // test happens to be running.
    mocks.revokePortalTokens.mockImplementationOnce(async () => {
      throw new Error("db down");
    });
    vi.spyOn(console, "error").mockImplementation(() => {});
    const result = await revokePortalAccess("eng-a");
    expect(result.error).toBeTruthy();
    expect(result.revokedCount).toBeUndefined();
    expect(mocks.recordAuditEvent).not.toHaveBeenCalled();
  });
});
