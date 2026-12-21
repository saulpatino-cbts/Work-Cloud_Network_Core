import { prisma } from "@/lib/prisma";
import { requireEngagement } from "@/lib/engagement-authz";
import { normalizeApplianceCloud, type ApplianceCloud } from "@/lib/ai-engine-rules";
import type { CloudPlatform } from "@prisma/client";
import { notFound } from "next/navigation";
import { displaySafeFindingDescription } from "@/lib/discovery-block";
import { FindingsClient, type FindingItem } from "./findings-client";

interface PageProps {
  params: Promise<{ id: string }>;
}

// ─── MS Learn URL resolution ───────────────────────────────────────────────────

const MSLEARN_KEYWORDS: Array<[RegExp, string]> = [
  [/azure firewall/i,              "https://learn.microsoft.com/en-us/azure/well-architected/service-guides/azure-firewall"],
  [/ddos/i,                        "https://learn.microsoft.com/en-us/azure/ddos-protection/ddos-protection-overview"],
  [/bastion/i,                     "https://learn.microsoft.com/en-us/azure/bastion/bastion-overview"],
  [/private endpoint|private link/i, "https://learn.microsoft.com/en-us/azure/private-link/private-endpoint-overview"],
  [/nat gateway/i,                 "https://learn.microsoft.com/en-us/azure/nat-gateway/nat-overview"],
  [/expressroute/i,                "https://learn.microsoft.com/en-us/azure/expressroute/expressroute-introduction"],
  [/vpn gateway|site.to.site/i,   "https://learn.microsoft.com/en-us/azure/vpn-gateway/vpn-gateway-about-vpngateways"],
  [/peering/i,                     "https://learn.microsoft.com/en-us/azure/virtual-network/virtual-network-peering-overview"],
  [/application gateway|waf/i,    "https://learn.microsoft.com/en-us/azure/application-gateway/overview"],
  [/load balancer/i,               "https://learn.microsoft.com/en-us/azure/load-balancer/load-balancer-overview"],
  [/public ip/i,                   "https://learn.microsoft.com/en-us/azure/virtual-network/ip-services/public-ip-addresses"],
  [/nsg|network security group/i,  "https://learn.microsoft.com/en-us/azure/virtual-network/network-security-groups-overview"],
  [/route table|user.defined route|udr/i, "https://learn.microsoft.com/en-us/azure/virtual-network/virtual-networks-udr-overview"],
  [/subnet/i,                      "https://learn.microsoft.com/en-us/azure/virtual-network/virtual-network-manage-subnet"],
  [/vnet|virtual network/i,        "https://learn.microsoft.com/en-us/azure/virtual-network/virtual-networks-overview"],
  [/flow log|network watcher/i,   "https://learn.microsoft.com/en-us/azure/network-watcher/network-watcher-monitoring-overview"],
  [/encryption|tls|certificate/i, "https://learn.microsoft.com/en-us/azure/security/fundamentals/encryption-overview"],
  [/rbac|role.based|privileged/i, "https://learn.microsoft.com/en-us/azure/role-based-access-control/overview"],
  [/diagnostic|monitor|log analytics/i, "https://learn.microsoft.com/en-us/azure/azure-monitor/overview"],
  [/policy|compliance/i,           "https://learn.microsoft.com/en-us/azure/governance/policy/overview"],
];

const MSLEARN_BY_CATEGORY: Record<string, string> = {
  "Access Control":       "https://learn.microsoft.com/en-us/azure/role-based-access-control/overview",
  "Network Security":     "https://learn.microsoft.com/en-us/azure/security/fundamentals/network-overview",
  "Network Segmentation": "https://learn.microsoft.com/en-us/azure/virtual-network/network-security-groups-overview",
  "Network Protection":   "https://learn.microsoft.com/en-us/azure/ddos-protection/ddos-protection-overview",
  "Application Security": "https://learn.microsoft.com/en-us/azure/application-gateway/overview",
  "Routing & Transit":    "https://learn.microsoft.com/en-us/azure/virtual-network/virtual-networks-udr-overview",
  "Encryption":           "https://learn.microsoft.com/en-us/azure/security/fundamentals/encryption-overview",
  "Compliance":           "https://learn.microsoft.com/en-us/azure/governance/policy/overview",
  "Configuration":        "https://learn.microsoft.com/en-us/azure/governance/policy/overview",
};

function getMsLearnUrl(title: string, category: string): string {
  for (const [pattern, url] of MSLEARN_KEYWORDS) {
    if (pattern.test(title)) return url;
  }
  if (Object.hasOwn(MSLEARN_BY_CATEGORY, category)) return MSLEARN_BY_CATEGORY[category];
  return "https://learn.microsoft.com/en-us/azure/security/fundamentals/network-overview";
}

const AWS_DOCS_KEYWORDS: ReadonlyArray<readonly [RegExp, string]> = [
  [/\btransit gateway\b/i, "https://docs.aws.amazon.com/vpc/latest/tgw/what-is-transit-gateway.html"],
  [/\bsecurity groups?\b/i, "https://docs.aws.amazon.com/vpc/latest/userguide/vpc-security-groups.html"],
  [/\bnetwork ACLs?\b/i, "https://docs.aws.amazon.com/vpc/latest/userguide/vpc-network-acls.html"],
  [/\bflow logs?\b/i, "https://docs.aws.amazon.com/vpc/latest/userguide/flow-logs.html"],
  [/\b(?:route tables?|subnets?|VPCs?)\b/i, "https://docs.aws.amazon.com/vpc/latest/userguide/what-is-amazon-vpc.html"],
];
const AWS_IAM_DOCS = "https://docs.aws.amazon.com/IAM/latest/UserGuide/best-practices.html";
const AWS_SECURITY_DOCS = "https://docs.aws.amazon.com/wellarchitected/latest/security-pillar/welcome.html";
const FINDING_CLOUD_BY_PLATFORM = {
  AWS: "aws",
  AZURE: "azure",
} satisfies Record<CloudPlatform, ApplianceCloud>;

function getAwsDocsUrl(title: string, category: string): string {
  return AWS_DOCS_KEYWORDS.find(([pattern]) => pattern.test(title))?.[1] ??
    (category === "Access Control" ? AWS_IAM_DOCS : AWS_SECURITY_DOCS);
}

export default async function FindingsPage({ params }: PageProps) {
  const { id } = await params;

  const engagement = await prisma.engagement.findUnique({
    where: { id },
    select: { id: true, members: true },
  });
  if (!engagement) notFound();

  await requireEngagement(id, "engagement:readInternal");
  const cloud = normalizeApplianceCloud(process.env.CNA_APPLIANCE_CLOUD);

  const rawFindings = await prisma.finding.findMany({
    where: { engagementId: id },
    orderBy: [{ severity: "asc" }, { category: "asc" }],
    include: { credential: { select: { platform: true, engagementId: true } } },
  });

  // ── Non-destructive display dedupe ────────────────────────────────────────────
  // Legacy duplicate rows (from pre-dedup-fix syncs) are deleted by
  // dedupeDiscoveryFindings() when a discovery run starts — never here: a GET
  // must not delete rows. Until that runs, hide older copies per
  // (credentialId, title) group for display only.
  const seen = new Set<string>();
  const keep = new Set<string>();
  const newestFirst = [...rawFindings].sort(
    (a, b) => b.createdAt.getTime() - a.createdAt.getTime(),
  );
  for (const f of newestFirst) {
    if (f.aiGenerated) {
      keep.add(f.id);
      continue;
    }
    const key = `${f.credentialId ?? "__none__"}::${f.title.toLowerCase().trim()}`;
    if (!seen.has(key)) {
      seen.add(key);
      keep.add(f.id);
    }
  }

  // Attach provider references server-side so the client doesn't need the lookup tables.
  const findings: FindingItem[] = rawFindings.filter((f) => keep.has(f.id)).map((f) => {
    // Only discovery findings with a linked credential in this engagement have provider provenance.
    const findingCloud = !f.aiGenerated && f.credential?.engagementId === id
      ? FINDING_CLOUD_BY_PLATFORM[f.credential.platform]
      : cloud;
    return {
      id: f.id,
      title: f.title,
      category: f.category,
      severity: f.severity,
      description: displaySafeFindingDescription(f.title, f.description),
      recommendation: f.recommendation,
      aiGenerated: f.aiGenerated,
      remediationDocs: findingCloud === "aws"
        ? { href: getAwsDocsUrl(f.title, f.category), label: "AWS docs" }
        : { href: getMsLearnUrl(f.title, f.category), label: "MS Learn docs" },
    };
  });

  return <FindingsClient findings={findings} />;
}
