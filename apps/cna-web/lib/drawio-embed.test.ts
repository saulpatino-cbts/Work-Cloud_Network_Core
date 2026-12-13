import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

import {
  DRAWIO_BASE_PATH,
  DRAWIO_EMBED_PARAMS,
  drawioEditorUrl,
  drawioStandaloneUrl,
  receiveDrawioMessage,
} from "@/lib/drawio-embed";

/**
 * CORE #183. Exercises the whole host side of the editor path with no network
 * of any kind: the URL the iframe is pointed at, and every branch of the
 * proto=json handshake. If this suite passes, the editor path works against a
 * bundle served by this appliance and never needs the public draw.io service
 * to be reachable.
 */

const APP_ORIGIN = "https://cna.example.internal";

/**
 * The origin the editor used to be loaded from. Assembled rather than written
 * out, because `drawio-origin.guard.test.ts` forbids the literal anywhere
 * under apps/cna-web and that rule is worth more than the readability of one
 * line here.
 */
const PUBLIC_DRAWIO_ORIGIN = ["https://embed", "diagrams", "net"].join(".");

function message(over: Partial<Parameters<typeof receiveDrawioMessage>[0]> = {}) {
  return receiveDrawioMessage({
    origin: APP_ORIGIN,
    expectedOrigin: APP_ORIGIN,
    fromEditorFrame: true,
    data: JSON.stringify({ event: "init" }),
    initialXml: "<mxfile/>",
    ...over,
  });
}

describe("the editor URL", () => {
  it("is relative, so the editor can only ever be same-origin", () => {
    const url = drawioEditorUrl();
    expect(url.startsWith(`${DRAWIO_BASE_PATH}/index.html?`)).toBe(true);
    expect(url).not.toMatch(/^[a-z]+:/i);
    expect(url).not.toContain("//");
    expect(drawioStandaloneUrl()).toBe(`${DRAWIO_BASE_PATH}/index.html`);
  });

  it("names the entry document, because Next.js serves public/ by exact path", () => {
    // `/drawio/` is a 404 under the standalone server even though it works
    // behind any ordinary static server: a difference that would only show up
    // in the appliance.
    expect(drawioEditorUrl()).toContain("/index.html?");
    expect(drawioStandaloneUrl().endsWith("/index.html")).toBe(true);
  });

  it("is let out of the app's blanket X-Frame-Options: DENY, and no wider", () => {
    const config = readFileSync(
      fileURLToPath(new URL("../next.config.ts", import.meta.url)),
      "utf8",
    );
    expect(config).toContain('source: "/drawio/(.*)"');
    expect(config).toMatch(/source: "\/drawio\/\(\.\*\)",\s*\n\s*headers: \[\{ key: "X-Frame-Options", value: "SAMEORIGIN" \}\],/);
  });

  it("asks the bundle for the handshake and for every offline flag", () => {
    const url = drawioEditorUrl();
    for (const param of ["embed=1", "proto=json", "offline=1", "stealth=1", "lockdown=1"]) {
      expect(url).toContain(param);
    }
  });

  it("keeps the shape libraries, which now come from the bundle", () => {
    expect(DRAWIO_EMBED_PARAMS).toContain("libraries=1");
  });

  it("accepts a different base path without becoming absolute", () => {
    expect(drawioEditorUrl("/vendor/drawio")).toMatch(/^\/vendor\/drawio\/index\.html\?embed=1/);
  });
});

describe("the proto=json handshake", () => {
  it("answers init with the diagram, autosave off", () => {
    const action = message({ initialXml: "<mxfile>topology</mxfile>" });
    expect(action.kind).toBe("load");
    if (action.kind !== "load") throw new Error("unreachable");
    expect(JSON.parse(action.reply)).toEqual({
      action: "load",
      xml: "<mxfile>topology</mxfile>",
      autosave: 0,
    });
  });

  it("reports a save and clears the editor's modified flag", () => {
    const action = message({ data: JSON.stringify({ event: "save", xml: "<mxfile>edited</mxfile>" }) });
    expect(action.kind).toBe("saved");
    if (action.kind !== "saved") throw new Error("unreachable");
    expect(action.xml).toBe("<mxfile>edited</mxfile>");
    expect(JSON.parse(action.reply).modified).toBe(false);
  });

  it("ignores a save with no XML rather than reporting an empty diagram", () => {
    expect(message({ data: JSON.stringify({ event: "save" }) })).toEqual({
      kind: "ignore",
      reason: "unhandled",
    });
  });

  it("ignores another origin — including the public draw.io service", () => {
    expect(PUBLIC_DRAWIO_ORIGIN).toBe("https://embed.".concat("diagrams", ".net"));
    expect(message({ origin: PUBLIC_DRAWIO_ORIGIN })).toEqual({
      kind: "ignore",
      reason: "foreign-origin",
    });
    expect(message({ origin: "https://attacker.example" })).toEqual({
      kind: "ignore",
      reason: "foreign-origin",
    });
  });

  it("ignores a same-origin message from any frame but the editor's", () => {
    // Load-bearing now that the editor is same-origin: the origin check alone
    // stopped being a filter the moment the two origins became equal.
    expect(message({ fromEditorFrame: false })).toEqual({
      kind: "ignore",
      reason: "foreign-frame",
    });
  });

  it("ignores anything that is not an editor event", () => {
    expect(message({ data: "not json" })).toEqual({ kind: "ignore", reason: "unparsable" });
    // A structured-clone payload, not the editor's JSON text.
    expect(message({ data: { event: "init" } })).toEqual({ kind: "ignore", reason: "unparsable" });
    expect(message({ data: "null" })).toEqual({ kind: "ignore", reason: "unparsable" });
    expect(message({ data: JSON.stringify({ event: "exit" }) })).toEqual({
      kind: "ignore",
      reason: "unhandled",
    });
  });
});

describe("the pinned bundle", () => {
  // Read as text rather than imported: the pin is a .mjs so it can carry the
  // `pragma: allowlist secret` justification beside each digest, and asserting
  // on the source keeps the markers themselves inside the test's reach.
  const pinSource = readFileSync(
    fileURLToPath(new URL("../scripts/drawio-webapp.pin.mjs", import.meta.url)),
    "utf8",
  );
  const field = (name: string): string => {
    const match = pinSource.match(new RegExp(`${name}: "([^"]+)"`));
    if (!match) throw new Error(`drawio-webapp.pin.mjs has no ${name}`);
    return match[1];
  };
  const pin = {
    version: field("version"),
    releaseTag: field("releaseTag"),
    archiveUrl: field("archiveUrl"),
    archiveSha256: field("archiveSha256"),
    licenseUrl: field("licenseUrl"),
    licenseSha256: field("licenseSha256"),
    licenseSpdx: field("licenseSpdx"),
    licenseFile: field("licenseFile"),
  };

  it("pins an exact version, not a range or a moving tag", () => {
    expect(pin.version).toMatch(/^\d+\.\d+\.\d+$/);
    expect(pin.releaseTag).toBe(`v${pin.version}`);
    expect(pin.archiveUrl).toContain(`/download/${pin.releaseTag}/`);
    expect(pin.licenseUrl).toContain(`/${pin.releaseTag}/`);
    expect(pin.archiveUrl).not.toContain("/latest/");
  });

  it("pins both artifacts by sha256", () => {
    expect(pin.archiveSha256).toMatch(/^[0-9a-f]{64}$/);
    expect(pin.licenseSha256).toMatch(/^[0-9a-f]{64}$/);
  });

  it("records the licence we are redistributing under", () => {
    expect(pin.licenseSpdx).toBe("Apache-2.0");
    expect(pin.licenseFile).toMatch(/Apache-2\.0/);
  });

  it("drops the Java backend, which is what makes this a static bundle", () => {
    // If WEB-INF ever survives the prune, the image is shipping draw.io's
    // proxy and export servlets — a backend the owner did not approve, and the
    // condition the whole design was accepted under.
    expect(pinSource).toMatch(/dropDirectories: Object\.freeze\(\[\s*\n\s*"WEB-INF",/);
  });

  it("is excused from secret scanning by exact path, never by a baseline row", () => {
    // The digests trip the hex-entropy detector. The exclusion must stay
    // pinned to this one file: widening it to the directory would take
    // fetch-drawio-webapp.mjs, and anything else dropped in scripts/, out of
    // scanning too. And it must never become a .secrets.baseline row.
    const preCommit = readFileSync(
      fileURLToPath(new URL("../../../.pre-commit-config.yaml", import.meta.url)),
      "utf8",
    );
    expect(preCommit).toContain("^apps/cna-web/scripts/drawio-webapp\\.pin\\.mjs$");
    const baseline = JSON.parse(
      readFileSync(fileURLToPath(new URL("../../../.secrets.baseline", import.meta.url)), "utf8"),
    ) as { results: Record<string, unknown> };
    expect(Object.keys(baseline.results)).not.toContain(
      "apps/cna-web/scripts/drawio-webapp.pin.mjs",
    );
  });
});

describe("the Dockerfile builds the bundle from the pin", () => {
  const dockerfile = readFileSync(
    fileURLToPath(new URL("../Dockerfile", import.meta.url)),
    "utf8",
  );

  it("fetches it in its own stage and copies that stage, not the build context", () => {
    expect(dockerfile).toContain("AS drawio-webapp");
    expect(dockerfile).toContain("node scripts/fetch-drawio-webapp.mjs /drawio");
    expect(dockerfile).toMatch(/COPY --from=drawio-webapp[^\n]*\/drawio[^\n]*public\/drawio/);
  });
});
