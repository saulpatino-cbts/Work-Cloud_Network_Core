import { existsSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";

import { describe, expect, it } from "vitest";

import {
  AZURE_BGP_CUSTOM_ROLE_NAME,
  AZURE_COST_QUERY_PERMISSION,
  AZURE_DISCOVERY_BROAD_ALTERNATIVE_ROLE,
  AZURE_DISCOVERY_BROAD_ALTERNATIVE_WARNING,
  AZURE_DISCOVERY_OPTIONAL_BGP_ACTIONS,
  AZURE_DISCOVERY_REQUIRED_ROLE,
  AZURE_DISCOVERY_REQUIRED_ROLE_SCOPE,
  AZURE_SUBSCRIPTION_ID_PLACEHOLDER,
  buildBgpCustomRoleDefinition,
  describeMissingWithoutBgpActions,
} from "./azure-discovery-permissions";

// ─────────────────────────────────────────────────────────────────────────────
// Shared vector table. These literals are duplicated verbatim in
// `tests/unit/test_azure_permissions.py`, and the last suite below reads the
// Python module directly so a rename on either side fails a suite rather than
// quietly splitting the product's guidance in two. Change both together.
// ─────────────────────────────────────────────────────────────────────────────
const VECTORS = {
  requiredRole: "Reader",
  requiredRoleScope: "subscription",
  broadAlternativeRole: "Network Contributor",
  broadAlternativeWarning:
    "grants write and delete on every network resource in the subscription",
  costQueryPermission: "Microsoft.CostManagement/query/read",
  customRoleName: "CNA Gateway BGP Reader",
  optionalActions: [
    {
      action: "Microsoft.Network/virtualNetworkGateways/getBgpPeerStatus/action",
      sdkMethod: "begin_get_bgp_peer_status",
      missingWithout: "BGP peer status",
    },
    {
      action: "Microsoft.Network/virtualNetworkGateways/getLearnedRoutes/action",
      sdkMethod: "begin_get_learned_routes",
      missingWithout: "learned routes",
    },
    {
      action: "Microsoft.Network/virtualNetworkGateways/getAdvertisedRoutes/action",
      sdkMethod: "begin_get_advertised_routes",
      missingWithout: "advertised routes",
    },
  ],
} as const;

/** Azure built-in roles that grant write or delete — never a documented minimum. */
const WRITE_ROLES = ["Network Contributor", "Contributor", "Owner"];

describe("required role", () => {
  it("is the read-only Reader built-in role", () => {
    expect(AZURE_DISCOVERY_REQUIRED_ROLE).toBe(VECTORS.requiredRole);
    expect(AZURE_DISCOVERY_REQUIRED_ROLE_SCOPE).toBe(VECTORS.requiredRoleScope);
  });

  it("never presents a write role as the minimum", () => {
    expect(WRITE_ROLES).not.toContain(AZURE_DISCOVERY_REQUIRED_ROLE);
  });

  it("keeps the broad alternative distinct from the minimum", () => {
    expect(AZURE_DISCOVERY_BROAD_ALTERNATIVE_ROLE).toBe(VECTORS.broadAlternativeRole);
    expect(AZURE_DISCOVERY_BROAD_ALTERNATIVE_ROLE).not.toBe(AZURE_DISCOVERY_REQUIRED_ROLE);
    expect(WRITE_ROLES).toContain(AZURE_DISCOVERY_BROAD_ALTERNATIVE_ROLE);
  });

  it("states the cost of the broad alternative", () => {
    expect(AZURE_DISCOVERY_BROAD_ALTERNATIVE_WARNING).toBe(VECTORS.broadAlternativeWarning);
    expect(AZURE_DISCOVERY_BROAD_ALTERNATIVE_WARNING).toMatch(/write and delete/);
  });
});

describe("optional BGP actions", () => {
  it("matches the shared vector table exactly", () => {
    expect(AZURE_DISCOVERY_OPTIONAL_BGP_ACTIONS).toEqual(VECTORS.optionalActions);
  });

  it("names only virtualNetworkGateways, never Virtual WAN vpnGateways", () => {
    for (const { action } of AZURE_DISCOVERY_OPTIONAL_BGP_ACTIONS) {
      expect(action.startsWith("Microsoft.Network/virtualNetworkGateways/")).toBe(true);
      expect(action).not.toContain("vpnGateways");
    }
  });

  it("are POST actions, which Reader's */read cannot match", () => {
    for (const { action } of AZURE_DISCOVERY_OPTIONAL_BGP_ACTIONS) {
      expect(action.endsWith("/action")).toBe(true);
      expect(action.endsWith("/read")).toBe(false);
    }
  });

  it("lists what discovery loses without them", () => {
    expect(describeMissingWithoutBgpActions()).toBe(
      "BGP peer status, learned routes and advertised routes",
    );
  });
});

describe("cost query permission", () => {
  it("is a read action, so Reader covers it", () => {
    expect(AZURE_COST_QUERY_PERMISSION).toBe(VECTORS.costQueryPermission);
    expect(AZURE_COST_QUERY_PERMISSION.endsWith("/read")).toBe(true);
  });
});

describe("buildBgpCustomRoleDefinition", () => {
  it("emits a placeholder scope when no subscription is supplied", () => {
    const def = JSON.parse(buildBgpCustomRoleDefinition());
    expect(def.AssignableScopes).toEqual([`/subscriptions/${AZURE_SUBSCRIPTION_ID_PLACEHOLDER}`]);
  });

  it("grants exactly the three optional actions and nothing else", () => {
    const def = JSON.parse(buildBgpCustomRoleDefinition(["sub-a"]));
    expect(def.Name).toBe(AZURE_BGP_CUSTOM_ROLE_NAME);
    expect(def.IsCustom).toBe(true);
    expect(def.Actions).toEqual(VECTORS.optionalActions.map((a) => a.action));
    expect(def.NotActions).toEqual([]);
    expect(def.DataActions).toEqual([]);
    expect(def.NotDataActions).toEqual([]);
  });

  it("contains no write or delete action", () => {
    const def = JSON.parse(buildBgpCustomRoleDefinition());
    for (const action of def.Actions as string[]) {
      expect(action).not.toMatch(/\/(write|delete)$/);
      expect(action).not.toContain("*");
    }
  });

  it("scopes to every supplied subscription and drops blank entries", () => {
    const def = JSON.parse(buildBgpCustomRoleDefinition(["  sub-a ", "", "   ", "sub-b"]));
    expect(def.AssignableScopes).toEqual(["/subscriptions/sub-a", "/subscriptions/sub-b"]);
  });

  it("is valid, indented JSON a client can paste into a file", () => {
    const json = buildBgpCustomRoleDefinition(["sub-a"]);
    expect(json).toContain("\n  ");
    expect(() => JSON.parse(json)).not.toThrow();
  });
});

describe("cross-language pin", () => {
  // Mirror of `test_typescript_module_carries_the_same_values` in
  // `tests/unit/test_azure_permissions.py`. Reading the other language's source
  // is what makes the pin real: a rename on either side fails a suite.
  const RELATIVE = join("cna", "modules", "network", "discovery", "azure_permissions.py");

  /** Walk up from the working directory until the Python module is found. */
  function findPythonModule(): string {
    let dir = process.cwd();
    for (;;) {
      const candidate = join(dir, RELATIVE);
      if (existsSync(candidate)) return candidate;
      const parent = dirname(dir);
      if (parent === dir) throw new Error(`Python source of truth not found: ${RELATIVE}`);
      dir = parent;
    }
  }

  it("finds every shared value in the Python source of truth", () => {
    const python = readFileSync(findPythonModule(), "utf-8");
    const expected = [
      VECTORS.requiredRole,
      VECTORS.requiredRoleScope,
      VECTORS.broadAlternativeRole,
      VECTORS.broadAlternativeWarning,
      VECTORS.costQueryPermission,
      VECTORS.customRoleName,
      ...VECTORS.optionalActions.flatMap((a) => [a.action, a.sdkMethod, a.missingWithout]),
    ];
    const normalized = python.split(/\s+/).join(" ");
    const missing = expected.filter((value) => !normalized.includes(value));
    expect(missing).toEqual([]);
  });
});
