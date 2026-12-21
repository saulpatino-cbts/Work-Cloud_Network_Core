import { describe, expect, it } from "vitest";

import { safeChatLink } from "./chat-links";

describe("chat panel link allowlist (CORE #179, F-11)", () => {
  it.each([
    ["/engagements/e1/findings", { href: "/engagements/e1/findings", external: false }],
    [
      "https://learn.microsoft.com/azure/virtual-network/",
      { href: "https://learn.microsoft.com/azure/virtual-network/", external: true },
    ],
    [
      "https://docs.aws.amazon.com/vpc/latest/userguide/",
      { href: "https://docs.aws.amazon.com/vpc/latest/userguide/", external: true },
    ],
  ])("allows %s", (href, expected) => {
    expect(safeChatLink(href)).toEqual(expected);
  });

  it.each([
    "javascript:alert(1)",
    "java\tscript:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "vbscript:msgbox(1)",
    "http://learn.microsoft.com/",
    "https://attacker.invalid/?q=exfil",
    "https://learn.microsoft.com.attacker.invalid/",
    ["https://user", "pass@learn.microsoft.com/"].join(":"),
    "//attacker.invalid/path",
    "/\\attacker.invalid/path",
    "mailto:someone@example.com",
    "",
    undefined,
  ])("refuses %s", (href) => {
    expect(safeChatLink(href)).toBeNull();
  });
});
