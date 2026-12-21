// Discovery-blocked subscriptions: what reaches the AI prompt and the inventory
// banner (CORE #312). Only the leading category of a stored reason is trusted;
// the text after it, and any free text stored by a run before CORE #312, is
// never forwarded to a model.
import { DISCOVERY_REASON_CATEGORIES, blockReasonCategory, type DiscoveryReasonCategory } from "./summarize-error";

// Must match BLOCKED_FINDING_TITLE_PREFIX in
// cna/modules/network/discovery/provider_errors.py (the finding apps/cna-api records).
export const DISCOVERY_BLOCKED_TITLE_PREFIX = "Discovery blocked for subscription";
export const BLOCKED_FINDING_UNKNOWN_REASON = "see the discovery logs";

const CATEGORY_ALTERNATION = DISCOVERY_REASON_CATEGORIES.join("|");
// "Reason category: <c>." (current runs) or "Reason: <c>: …" (earlier CORE #312 runs).
const BLOCKED_DESCRIPTION_CATEGORY = new RegExp(
  `Reason category: (${CATEGORY_ALTERNATION})\\.|Reason: (${CATEGORY_ALTERNATION}): `,
);

export function blockedFindingPromptDescription(reason: string): string {
  return `Discovery was blocked for this subscription (${reason}). Network topology is unknown for this subscription.`;
}

// A finding description fit for a model prompt: a blocked-subscription finding
// is rebuilt from fixed text and at most its category; others pass unchanged.
export function promptSafeFindingDescription(title: string | null | undefined, description: string | null | undefined): string {
  const text = description ?? "";
  if (!(title ?? "").startsWith(DISCOVERY_BLOCKED_TITLE_PREFIX)) return text;
  const match = BLOCKED_DESCRIPTION_CATEGORY.exec(text);
  const category = match ? (match[1] ?? match[2]) : undefined;
  return blockedFindingPromptDescription(category ?? BLOCKED_FINDING_UNKNOWN_REASON);
}

// The whole description apps/cna-api writes for a blocked subscription since
// CORE #316 (BLOCKED_FINDING_DESCRIPTION there; _CURRENT_BLOCKED_DESCRIPTION_RE
// in provider_errors.py): fixed text keyed by the category, shown as is. A run
// before CORE #312 wrote raw provider text after "Reason:", which never matches.
const CURRENT_BLOCKED_DESCRIPTION = new RegExp(
  `^Discovery could not read subscription [\\w.-]+\\. Reason category: (?:${CATEGORY_ALTERNATION})\\. ` +
    `[^\\r\\n]*Network topology is unknown for this subscription\\.$`,
);

// A finding description fit for a page or export (CORE #319). A blocked-
// subscription finding stored by an earlier run can carry raw provider text, so
// it is rebuilt from fixed text and at most its category; a current one and
// every other finding are shown unchanged.
export function displaySafeFindingDescription(title: string | null | undefined, description: string | null | undefined): string {
  const text = description ?? "";
  if (!(title ?? "").startsWith(DISCOVERY_BLOCKED_TITLE_PREFIX)) return text;
  if (CURRENT_BLOCKED_DESCRIPTION.test(text)) return text;
  return promptSafeFindingDescription(title, text);
}

// Most actionable first; mirrors CATEGORY_PRECEDENCE in provider_errors.py.
const BANNER_PRECEDENCE: readonly DiscoveryReasonCategory[] = DISCOVERY_REASON_CATEGORIES;

// Inventory-banner advice for categories that are not a missing role. The
// banner keeps its Reader-role text for access_denied and for reasons with no
// category (legacy free text), so those are absent here.
export const BLOCKED_BANNER_ADVICE: Partial<Record<DiscoveryReasonCategory, string>> = {
  auth_failed:
    "Azure rejected the discovery credential. For a service principal, check its client secret or certificate is current and belongs to this tenant; for DefaultAzureCredential (managed identity, workload identity or environment credentials), check the identity is enabled for this appliance and can sign in to this tenant. Then re-run discovery.",
  throttled: "Azure Resource Manager throttled discovery. Re-run discovery later.",
  opt_in_required: "An unexpected error blocked discovery. See the discovery logs for details, then re-run discovery.",
  other: "An unexpected Azure API error blocked discovery. See the discovery logs for details, then re-run discovery.",
};

// The most actionable category among blocked subscriptions' reasons, or null
// when none carries a category (the banner then keeps its Reader-role text).
export function blockedBannerCategory(reasons: ReadonlyArray<string | null | undefined>): DiscoveryReasonCategory | null {
  const found = new Set(reasons.map(blockReasonCategory).filter((c): c is DiscoveryReasonCategory => c !== null));
  return BANNER_PRECEDENCE.find((c) => found.has(c)) ?? null;
}

// The banner's advice for blocked subscriptions, or null to keep its
// Reader-role text (access_denied, or no categorised reason at all).
export function blockedBannerAdvice(reasons: ReadonlyArray<string | null | undefined>): string | null {
  const category = blockedBannerCategory(reasons);
  return (category && BLOCKED_BANNER_ADVICE[category]) ?? null;
}
