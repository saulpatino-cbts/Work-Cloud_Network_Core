import { readFileSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

/**
 * CORE #183, the half that makes the regression impossible to land quietly.
 *
 * The diagram editor is self-hosted so that no customer network topology, and
 * no request of any kind, reaches a host draw.io operates. That property is
 * one careless line from being lost: an iframe src, a CSP `frame-src`, a
 * "launch it in the real thing" link, an embed URL returned by the MCP tool —
 * any of them restores the dependency, and nothing else in the suite would
 * notice, because the feature keeps working on a developer machine with
 * public internet.
 *
 * So: no shipped file under `apps/cna-web` may name a draw.io-operated origin
 * at all. Not in code, not in a comment, not in a string. The rule is
 * deliberately absolute rather than clever — an exemption list is how this
 * kind of guard dies — and the cost is that prose has to say "the public
 * draw.io service" instead of spelling the hostname. That cost is the feature.
 *
 * WHAT THIS DOES NOT PROVE. It is a source scan. It cannot prove the vendored
 * bundle makes no outbound request (the bundle is fetched at image build and
 * is not in the repository at all); that was established by running draw.io
 * 32.8.3 in a browser with external DNS blocked, as `lib/drawio-embed.ts`
 * records, and is re-established by repeating that run on a version bump.
 * `middleware.ts`'s same-origin CSP for `/drawio` is the enforcement at
 * runtime; this file is the enforcement at review time.
 */

const WEB_ROOT = fileURLToPath(new URL("..", import.meta.url));

/** Directories that are not shipped first-party source. */
const SKIPPED_DIRECTORIES = new Set([
  ".next",
  ".turbo",
  "node_modules",
  "coverage",
  // The vendored bundle itself, if a developer fetched it locally. It is
  // third-party code that legitimately names its own hosts, it is gitignored,
  // and the Dockerfile builds it from a pinned release rather than from here.
  "drawio",
  // CLAUDE.md: vendored agent configuration is not project source.
  ".agents",
  ".claude",
  ".codex",
  ".kiro",
]);

/**
 * File types worth scanning. Wider than the TypeScript sources, because a
 * reintroduction is just as likely to arrive in a Dockerfile, a JSON config or
 * a CSS `url()` as in a component.
 */
const SCANNED_SUFFIXES = [
  ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs",
  ".json", ".css", ".html", ".svg", ".sh", ".yml", ".yaml",
];
const SCANNED_FILENAMES = new Set(["Dockerfile", ".dockerignore"]);

/**
 * Hosts draw.io operates, and the domains they live under. Matches a bare
 * hostname as readily as a URL: `embed.diagrams.net`, `//viewer.diagrams.net`,
 * `https://app.diagrams.net/`, `log.draw.io`, `www.drawio.com` all fail.
 *
 * `draw.io` as a word is matched only when it carries a label in front of it
 * (`get.draw.io`) or a scheme, so the product's name in prose and the file
 * extension `.drawio` stay writable. A bare `app.diagrams.net` needs no scheme
 * to be a working iframe src, which is why hostnames are matched directly.
 */
const DRAWIO_ORIGIN_RE =
  /(?:\bhttps?:)?\/\/(?:[a-z0-9-]+\.)*(?:diagrams\.net|draw\.io|drawio\.com)\b|\b(?:[a-z0-9-]+\.)+(?:diagrams\.net|draw\.io|drawio\.com)\b/gi;

function listFiles(dir: string, acc: string[] = []): string[] {
  for (const entry of readdirSync(dir)) {
    if (SKIPPED_DIRECTORIES.has(entry)) continue;
    const full = join(dir, entry);
    if (statSync(full).isDirectory()) {
      listFiles(full, acc);
      continue;
    }
    if (SCANNED_FILENAMES.has(entry) || SCANNED_SUFFIXES.some((s) => entry.endsWith(s))) {
      acc.push(full);
    }
  }
  return acc;
}

function relative(path: string): string {
  return path.slice(WEB_ROOT.length).replace(/\\/g, "/");
}

/** Every draw.io-operated origin in `source`, with its 1-based line number. */
export function drawioOrigins(source: string): { line: number; match: string }[] {
  const found: { line: number; match: string }[] = [];
  source.split("\n").forEach((text, index) => {
    DRAWIO_ORIGIN_RE.lastIndex = 0;
    for (const m of text.matchAll(DRAWIO_ORIGIN_RE)) {
      found.push({ line: index + 1, match: m[0] });
    }
  });
  return found;
}

describe("no shipped cna-web file names a draw.io-operated origin", () => {
  const files = listFiles(WEB_ROOT);

  it("finds files to scan — a scanner that scans nothing passes vacuously", () => {
    expect(files.length).toBeGreaterThan(50);
    expect(files.map(relative)).toContain("components/diagrams/DrawioEmbed.tsx");
    expect(files.map(relative)).toContain("middleware.ts");
    expect(files.map(relative)).toContain("lib/drawio-mcp/server.ts");
    expect(files.map(relative)).toContain("Dockerfile");
  });

  it("finds none", () => {
    const offences: string[] = [];
    for (const file of files) {
      // This guard's own source quotes the hostnames it forbids.
      if (relative(file) === "lib/drawio-origin.guard.test.ts") continue;
      for (const hit of drawioOrigins(readFileSync(file, "utf8"))) {
        offences.push(`${relative(file)}:${hit.line}: ${hit.match}`);
      }
    }
    expect(offences).toEqual([]);
  });
});

describe("the scanner itself", () => {
  it("fires on every form the dependency could come back in", () => {
    const planted = [
      `const DRAWIO_ORIGIN = "https://embed.diagrams.net";`,
      `src="//viewer.diagrams.net/?embed=1"`,
      `frame-src 'self' https://embed.diagrams.net;`,
      `<a href="https://app.diagrams.net/">Launch</a>`,
      `window.DRAWIO_LOG_URL = "https://log.draw.io";`,
      `fetch("https://icons.diagrams.net/iconfinder/data/icons/x.svg")`,
      `// see www.drawio.com/doc/faq/supported-url-parameters`,
      `host: "preprod.diagrams.net",`,
    ];
    for (const line of planted) {
      expect(drawioOrigins(line), line).not.toEqual([]);
    }
  });

  it("reports the line, so a failure says where to look", () => {
    expect(drawioOrigins("ok\nok\nconst u = 'https://embed.diagrams.net';")).toEqual([
      { line: 3, match: "https://embed.diagrams.net" },
    ]);
  });

  it("does not fire on the product's name, its file extension, or our own path", () => {
    for (const line of [
      `// Embedded draw.io editor, served from this appliance.`,
      `accept=".drawio,.xml"`,
      `const fileName = "editor.drawio";`,
      `export const DRAWIO_BASE_PATH = "/drawio";`,
      `import { drawioEditorUrl } from "@/lib/drawio-embed";`,
      `RUN node scripts/fetch-drawio-webapp.mjs /drawio`,
      `shape=mxgraph.azure2.firewall`,
    ]) {
      expect(drawioOrigins(line), line).toEqual([]);
    }
  });
});
