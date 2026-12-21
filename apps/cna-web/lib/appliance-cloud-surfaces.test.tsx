import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ConnectionsPage from "@/app/(dashboard)/engagements/[id]/connections/page";
import DiagramPage from "@/app/(dashboard)/engagements/[id]/diagram/page";
import FindingsPage from "@/app/(dashboard)/engagements/[id]/findings/page";
import FinOpsPage from "@/app/(dashboard)/engagements/[id]/finops/page";
import InventoryPage from "@/app/(dashboard)/engagements/[id]/inventory/page";
import { AZURE_DISCOVERY_REQUIRED_ROLE } from "./azure-discovery-permissions";

const mocks = vi.hoisted(() => ({
  requireEngagement: vi.fn(),
  findEngagement: vi.fn(),
  findJobs: vi.fn(),
  findCredentials: vi.fn(),
  findFindings: vi.fn(),
  findDiagramSource: vi.fn(),
  mergedTopology: vi.fn(),
}));

vi.mock("@/lib/prisma", () => ({
  prisma: {
    engagement: { findUnique: mocks.findEngagement },
    discoveryJob: { findMany: mocks.findJobs },
    cloudCredential: { findMany: mocks.findCredentials },
    finding: { findMany: mocks.findFindings },
    ingestedDocument: { findFirst: mocks.findDiagramSource },
  },
}));
vi.mock("@/lib/engagement-authz", () => ({ requireEngagement: mocks.requireEngagement }));
vi.mock("@/lib/storage", () => ({ isBlobStorageAvailable: () => true }));
vi.mock("@/lib/drawio-embed", () => ({ drawioStandaloneUrl: () => "https://drawio.example" }));
vi.mock("@/app/(dashboard)/engagements/[id]/diagram/diagram-forms", () => ({ DiagramForms: () => null }));
vi.mock("@/app/(dashboard)/engagements/[id]/diagram/diagram-editor", () => ({ DiagramEditor: () => null }));
vi.mock("@/app/(dashboard)/engagements/[id]/diagram/generate-diagram-button", () => ({
  GenerateDiagramButton: () => <button>Generate diagram</button>,
}));
vi.mock("@/app/(dashboard)/engagements/[id]/presentation/_lib/get-merged-topology", () => ({
  getMergedTopology: mocks.mergedTopology,
}));
vi.mock("@/app/(dashboard)/engagements/[id]/cloud-credentials/actions", () => ({
  addAwsCredential: vi.fn(),
  addBulkCredentials: vi.fn(),
  prepareAwsApplianceCredential: vi.fn(),
  testAwsConnection: vi.fn(),
  testAzureConnection: vi.fn(),
  verifyAwsApplianceCredential: vi.fn(),
}));
vi.mock("@/app/(dashboard)/engagements/[id]/connections/connections-panel", () => ({
  ConnectionsPanel: () => null,
}));
vi.mock("@/app/(dashboard)/engagements/[id]/findings/findings-client", () => ({
  FindingsClient: () => null,
}));

const pageProps = { params: Promise.resolve({ id: "eng" }) };

beforeEach(() => {
  vi.resetAllMocks();
  mocks.findEngagement.mockResolvedValue({ id: "eng", documents: [], findings: [] });
  mocks.findJobs.mockResolvedValue([]);
  mocks.findCredentials.mockResolvedValue([]);
  mocks.findDiagramSource.mockResolvedValue(null);
  mocks.mergedTopology.mockResolvedValue({ topology: null, jobDate: null });
});
afterEach(() => vi.unstubAllEnvs());

describe("appliance cloud presentation", () => {
  it("shows AWS availability instead of invoking the Azure inventory or pricing readers", async () => {
    vi.stubEnv("CNA_APPLIANCE_CLOUD", "  aws ");
    // Even if an engagement has Azure data, the AWS placeholder must not relabel it.
    mocks.findJobs.mockResolvedValue([{ topologyJson: '{"subscriptions":[{"subscription_id":"azure-sub"}]}' }]);
    mocks.mergedTopology.mockResolvedValue({ topology: { subscriptions: [{ subscription_id: "azure-sub" }] } });

    const inventory = renderToStaticMarkup(await InventoryPage(pageProps));
    const inventoryMetadataReads = mocks.findEngagement.mock.calls.length;
    expect(inventoryMetadataReads).toBe(1);
    expect(mocks.findEngagement).toHaveBeenCalledWith({
      where: { id: "eng" },
      select: { id: true, name: true, clientOrg: true, members: true },
    });
    const finops = renderToStaticMarkup(await FinOpsPage(pageProps));
    expect(inventory).toContain("AWS network inventory is not available here");
    expect(inventory).toContain('href="/engagements/eng/diagram"');
    expect(finops).toContain("AWS network costs are not available here");
    expect(finops).toContain("AWS Cost Explorer");
    expect(finops).not.toContain("Azure Cost Management");
    expect(mocks.requireEngagement).toHaveBeenCalledTimes(2);
    expect(mocks.requireEngagement).toHaveBeenCalledWith("eng", "engagement:readInternal");
    expect(mocks.findEngagement).toHaveBeenCalledTimes(inventoryMetadataReads);
    expect(mocks.findJobs).not.toHaveBeenCalled();
    expect(mocks.mergedTopology).not.toHaveBeenCalled();
  });

  it("keeps the Azure inventory and FinOps paths and copy with an unset cloud", async () => {
    vi.stubEnv("CNA_APPLIANCE_CLOUD", undefined);
    mocks.findJobs.mockResolvedValue([{
      topologyJson: JSON.stringify({
        tenant_id: "tenant",
        subscriptions: [{ subscription_id: "sub", subscription_name: "Azure fixture subscription" }],
      }),
      completedAt: null,
      credentialId: "cred",
    }]);
    const inventory = renderToStaticMarkup(await InventoryPage(pageProps));
    const finops = renderToStaticMarkup(await FinOpsPage(pageProps));
    expect(inventory).toContain("Azure fixture subscription");
    expect(inventory).toContain("VNets");
    expect(finops).toContain("Azure Cost Management");
    expect(finops).toContain(AZURE_DISCOVERY_REQUIRED_ROLE);
    expect(mocks.mergedTopology).toHaveBeenCalledWith("eng");
  });

  it("does not load FinOps data when authorization rejects the request", async () => {
    vi.stubEnv("CNA_APPLIANCE_CLOUD", "azure");
    mocks.requireEngagement.mockRejectedValue(new Error("denied"));

    await expect(FinOpsPage(pageProps)).rejects.toThrow("denied");
    expect(mocks.findEngagement).not.toHaveBeenCalled();
    expect(mocks.mergedTopology).not.toHaveBeenCalled();
  });

  it.each([
    [" aws ", "AWS regions, Azure subscriptions, or both"],
    ["azure", "Azure subscriptions, AWS regions, or both"],
  ])("selects diagram guidance for %s without changing the generation control", async (rawCloud, guidance) => {
    vi.stubEnv("CNA_APPLIANCE_CLOUD", rawCloud);
    const html = renderToStaticMarkup(await DiagramPage(pageProps));
    expect(html).toContain(guidance);
    expect(html).toContain("<button>Generate diagram</button>");
  });

  it.each(["constructor", "toString", "__proto__"])(
    "returns a plain fallback URL for inherited Azure category %s",
    async (category) => {
      vi.stubEnv("CNA_APPLIANCE_CLOUD", "azure");
      mocks.findFindings.mockResolvedValue([
        { id: "inherited", title: "Review finding", category, createdAt: new Date(0), credential: null },
      ]);

      const { props } = await FindingsPage(pageProps);
      expect(props.findings[0].remediationDocs).toEqual({
        label: "MS Learn docs",
        href: "https://learn.microsoft.com/en-us/azure/security/fundamentals/network-overview",
      });
    },
  );

  it("uses linked discovery credentials for mixed findings and the appliance for unknown provenance", async () => {
    vi.stubEnv("CNA_APPLIANCE_CLOUD", "aws");
    const base = { category: "Network Segmentation", createdAt: new Date(0), aiGenerated: false };
    const azureCredential = { platform: "AZURE", engagementId: "eng" };
    mocks.findFindings.mockResolvedValue([
      { ...base, id: "azure", title: "Azure finding", credential: azureCredential, credentialId: "azure-cred" },
      { ...base, id: "aws", title: "AWS finding", credential: { platform: "AWS", engagementId: "eng" }, credentialId: "aws-cred" },
      { ...base, id: "unknown", title: "No provenance", credential: null },
      { ...base, id: "ai", title: "AI finding", aiGenerated: true, credential: azureCredential },
      { ...base, id: "unrelated", title: "Unrelated credential", credential: { ...azureCredential, engagementId: "other" } },
    ]);

    const { props } = await FindingsPage(pageProps);
    expect(props.findings).toEqual([
      expect.objectContaining({
        id: "azure",
        remediationDocs: {
          label: "MS Learn docs",
          href: "https://learn.microsoft.com/en-us/azure/virtual-network/network-security-groups-overview",
        },
      }),
      ...["aws", "unknown", "ai", "unrelated"].map((id) => expect.objectContaining({
        id,
        remediationDocs: expect.objectContaining({ label: "AWS docs" }),
      })),
    ]);
    expect(mocks.findFindings).toHaveBeenCalledWith(expect.objectContaining({
      include: { credential: { select: { platform: true, engagementId: true } } },
    }));
  });

  it.each([
    ["aws", "Security group allows broad ingress", "AWS docs", "https://docs.aws.amazon.com/vpc/latest/userguide/vpc-security-groups.html", "https://docs.aws.amazon.com/wellarchitected/latest/security-pillar/welcome.html"],
    ["azure", "NSG allows broad ingress", "MS Learn docs", "https://learn.microsoft.com/en-us/azure/virtual-network/network-security-groups-overview", "https://learn.microsoft.com/en-us/azure/security/fundamentals/network-overview"],
  ])("attaches matching remediation reference and fallback for %s", async (cloud, title, label, href, fallback) => {
    vi.stubEnv("CNA_APPLIANCE_CLOUD", cloud);
    const fixture = { category: "Other", createdAt: new Date(0), recommendation: "Existing recommendation." };
    mocks.findFindings.mockResolvedValue([
      { ...fixture, id: "specific", title },
      { ...fixture, id: "fallback", title: "Review finding" },
    ]);
    const { props } = await FindingsPage(pageProps);
    expect(props).toEqual({
      findings: [
        expect.objectContaining({ title, recommendation: fixture.recommendation, remediationDocs: { label, href } }),
        expect.objectContaining({ remediationDocs: { label, href: fallback } }),
      ],
    });
  });

  it.each([
    [" aws ", "aws", "Setting up AWS Discovery Access", "Creating an Azure Service Principal", "sts:AssumeRole"],
    ["unknown", "azure", "Creating an Azure Service Principal", "Setting up AWS Discovery Access", AZURE_DISCOVERY_REQUIRED_ROLE],
  ])("passes only the normalized cloud to client components for %s and renders matching help", async (
    rawCloud, cloud, title, otherTitle, guidance,
  ) => {
    vi.stubEnv("CNA_APPLIANCE_CLOUD", rawCloud);
    vi.stubEnv("CNA_PRIVATE_ENV_FIXTURE", "server-only fixture");
    const page = await ConnectionsPage(pageProps);
    const [addSection, connectionsSection] = page.props.children;
    expect(addSection.props.children[2].props).toEqual({ engagementId: "eng", cloud });
    expect(connectionsSection.props.children[2].props).toEqual({
      engagementId: "eng", cloud, credentials: [], jobs: [],
    });
    const html = renderToStaticMarkup(page);
    expect(html).toContain(title);
    expect(html).toContain(guidance);
    expect(html).not.toContain(otherTitle);
    expect(html).not.toContain("server-only fixture");
  });
});
