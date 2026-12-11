/**
 * Azure discovery permissions — the single source of truth for every Azure role
 * name, RBAC action string and role definition the web tier puts in front of a
 * client. No call site types a role name or an action string of its own.
 *
 * Discovery only reads. Azure's `Reader` built-in role is exactly
 * `"actions": ["*\/read"]` with no NotActions, so it covers every ARM call the
 * discovery engine makes, including NSG rules, route tables, virtual network
 * gateways and the subscription-scope Cost Management query
 * (`Microsoft.CostManagement/query/read`).
 *
 * The three exceptions are the virtual-network-gateway BGP lookups. Azure's
 * role-definition grammar makes `read` (GET) and `action` (POST) distinct verb
 * classes, so `*\/read` cannot match an `.../action` operation. Each of the three
 * is optional in the engine (`cna/modules/network/discovery/azure_discovery.py`
 * wraps each call in its own try block) and discovery succeeds without them —
 * the corresponding fields are simply left empty.
 *
 * `Network Contributor` is `Microsoft.Network/*` with no NotActions: full write
 * **and delete** on every network resource. It is never the minimum, and it is
 * only ever offered as a built-in alternative to the custom role below, with the
 * cost of that choice stated.
 *
 * The same values are pinned in Python at
 * `cna/modules/network/discovery/azure_permissions.py`, and the two are held
 * together by `azure-discovery-permissions.test.ts` and
 * `tests/unit/test_azure_permissions.py`. Change all four together.
 */

/** Built-in role that is the documented minimum for Azure discovery. */
export const AZURE_DISCOVERY_REQUIRED_ROLE = "Reader";

/** Scope at which the required role is assigned (a management group propagates down). */
export const AZURE_DISCOVERY_REQUIRED_ROLE_SCOPE = "subscription";

/**
 * Permission behind the month-to-date network cost query. A `read` action at an
 * RBAC scope, so `Reader` covers it — neither "Billing Reader" nor
 * "Cost Management Reader" is required at subscription scope.
 */
export const AZURE_COST_QUERY_PERMISSION = "Microsoft.CostManagement/query/read";

/**
 * Built-in role that also carries the optional BGP actions. Offered only as an
 * alternative to the custom role, never as the minimum, and never without
 * `AZURE_DISCOVERY_BROAD_ALTERNATIVE_WARNING`.
 */
export const AZURE_DISCOVERY_BROAD_ALTERNATIVE_ROLE = "Network Contributor";

/** The cost of choosing the built-in alternative, stated wherever it is offered. */
export const AZURE_DISCOVERY_BROAD_ALTERNATIVE_WARNING =
  "grants write and delete on every network resource in the subscription";

/** One optional BGP lookup: its RBAC action, the SDK call, and what is lost without it. */
export interface AzureOptionalBgpAction {
  /** Fully qualified RBAC action string, as it must appear in a role definition. */
  readonly action: string;
  /** The azure-mgmt-network operation the discovery engine calls. */
  readonly sdkMethod: string;
  /** The topology field that stays empty when the action is not granted. */
  readonly missingWithout: string;
}

/**
 * The only operations Azure discovery performs that `Reader` does not cover.
 * All three are POST actions on `Microsoft.Network/virtualNetworkGateways`.
 * Virtual WAN's `vpnGateways` has a parallel set — those are NOT used here.
 */
export const AZURE_DISCOVERY_OPTIONAL_BGP_ACTIONS: readonly AzureOptionalBgpAction[] = [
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
] as const;

/** Name of the least-privilege custom role that carries only the optional actions. */
export const AZURE_BGP_CUSTOM_ROLE_NAME = "CNA Gateway BGP Reader";

/** Description written into the custom role definition. */
export const AZURE_BGP_CUSTOM_ROLE_DESCRIPTION =
  "Read-only BGP status on virtual network gateways. Optional companion to the " +
  "Reader role for Cloud Network Assessment discovery. Grants no write or delete.";

/** Placeholder a client replaces with a real subscription GUID. */
export const AZURE_SUBSCRIPTION_ID_PLACEHOLDER = "<subscription-id>";

/**
 * Human-readable list of what discovery cannot collect without the optional
 * actions, e.g. "BGP peer status, learned routes and advertised routes".
 */
export function describeMissingWithoutBgpActions(): string {
  const parts = AZURE_DISCOVERY_OPTIONAL_BGP_ACTIONS.map((a) => a.missingWithout);
  if (parts.length < 2) return parts.join("");
  return `${parts.slice(0, -1).join(", ")} and ${parts[parts.length - 1]}`;
}

/**
 * Render the optional custom-role definition a client can paste into
 * `az role definition create --role-definition <file>`.
 *
 * @param subscriptionIds Subscription GUIDs to scope the role to. Empty or
 *   whitespace-only entries are dropped; if nothing is left, a single
 *   placeholder scope is emitted for the client to fill in.
 */
export function buildBgpCustomRoleDefinition(subscriptionIds: readonly string[] = []): string {
  const ids = subscriptionIds.map((id) => id.trim()).filter((id) => id.length > 0);
  const scopes = (ids.length > 0 ? ids : [AZURE_SUBSCRIPTION_ID_PLACEHOLDER]).map(
    (id) => `/subscriptions/${id}`,
  );

  return JSON.stringify(
    {
      Name: AZURE_BGP_CUSTOM_ROLE_NAME,
      IsCustom: true,
      Description: AZURE_BGP_CUSTOM_ROLE_DESCRIPTION,
      Actions: AZURE_DISCOVERY_OPTIONAL_BGP_ACTIONS.map((a) => a.action),
      NotActions: [],
      DataActions: [],
      NotDataActions: [],
      AssignableScopes: scopes,
    },
    null,
    2,
  );
}
