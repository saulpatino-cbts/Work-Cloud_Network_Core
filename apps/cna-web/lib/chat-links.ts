/**
 * Link policy for copilot answers rendered in the chat panel (CORE #179,
 * F-11). The answer comes from a model that read customer-controlled data, so
 * a prompt-injected answer could carry a link (or an auto-loading image) whose
 * URL smuggles assessment data to an attacker's host. Only same-origin paths
 * and documentation hosts are rendered as links; everything else is shown as
 * plain text, and images are never loaded.
 */

export const CHAT_LINK_ALLOWED_HOSTS: ReadonlySet<string> = new Set([
  "learn.microsoft.com",
  "docs.aws.amazon.com",
]);

/** ASCII control characters and whitespace, which browsers ignore in URLs. */
const URL_IGNORED_CHARS = /[\u0000-\u0020\u007F-\u009F]/g;

export type ChatLink = { href: string; external: boolean };

/**
 * The link to render for a Markdown `href`, or null to render plain text.
 * Allowed: same-origin absolute paths (`/engagements/...`, not `//host`) and
 * `https:` URLs on an allowlisted host with no embedded credentials.
 */
export function safeChatLink(href: unknown): ChatLink | null {
  if (typeof href !== "string") return null;
  const value = href.trim();
  if (!value) return null;
  const normalized = value.replace(URL_IGNORED_CHARS, "");

  if (normalized.startsWith("/")) {
    if (normalized.startsWith("//") || normalized.startsWith("/\\")) return null;
    return { href: normalized, external: false };
  }

  let url: URL;
  try {
    url = new URL(normalized);
  } catch {
    return null;
  }
  if (url.protocol !== "https:") return null;
  if (url.username || url.password) return null;
  if (!CHAT_LINK_ALLOWED_HOSTS.has(url.hostname.toLowerCase())) return null;
  return { href: url.toString(), external: true };
}
