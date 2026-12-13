/**
 * The self-hosted draw.io editor: where it is served from, how it is asked to
 * behave, and the host side of its `proto=json` handshake (CORE #183).
 *
 * WHY THIS EXISTS
 *
 * The editor used to be an iframe of the public draw.io embed service. The
 * topology never travelled over HTTP to that service — it was passed by
 * `postMessage` — but the code holding the complete customer network topology
 * in the operator's browser was third-party JavaScript that cannot be pinned,
 * cannot carry Subresource Integrity (SRI does not apply to iframe documents),
 * is served with its own Content-Security-Policy rather than ours, and had
 * unrestricted network access from its own origin. The feature also needed
 * public egress, so an appliance in a private subnet or behind an egress
 * filter got a spinner that never resolved.
 *
 * The editor is now a static asset bundle of this web tier's own image, built
 * by `scripts/fetch-drawio-webapp.mjs` from a release pinned by tag and
 * sha256. No new service, no new container, no appliance infrastructure: the
 * tier that already serves `public/` serves this too.
 *
 * WHAT WAS VERIFIED, AND HOW
 *
 * draw.io 32.8.3, pruned as `scripts/drawio-webapp.pin.mjs` describes, served
 * from a local static server, loaded in headless Chromium with **all external
 * DNS blocked** (`--host-resolver-rules="MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"`)
 * and a full netlog capture. The editor booted, answered `init`, accepted a
 * topology containing an `image=img/lib/azure2/...` Azure icon, rendered it
 * from the bundle, and produced a client-side SVG export. Every request in the
 * log was to the bundle; the netlog contained no diagrams.net, draw.io, Google
 * Fonts or icon-service entry. Repeated with the strict same-origin CSP that
 * `middleware.ts` now sends for this path, with no violation and no change in
 * behaviour.
 *
 * Three properties of the upstream code make that hold rather than being luck,
 * and each is a reason a bundle bump must be re-verified, not assumed:
 *
 *  - `js/PreConfig.js` / `js/PostConfig.js` are loaded only on a host that is
 *    NOT a draw.io-operated domain, and they null the export server and the
 *    icon-search services.
 *  - the error-logging endpoint is set only when the page's hostname ends in
 *    `diagrams.net` or `draw.io`, so on this origin it stays empty.
 *  - `lockdown=1` and `stealth=1` null the remaining remote icon caches and
 *    make the app report itself offline, which disables remote export, the
 *    realtime cache and the peer-to-peer collaboration script.
 */

/**
 * Where the bundle is served. A module-level constant resolved at runtime, not
 * a literal at the call site, and deliberately NOT an environment variable:
 * making it configurable would put it in the appliance runtime contract and
 * would let an operator point the editor back at a third party.
 */
export const DRAWIO_BASE_PATH = "/drawio";

/**
 * `embed=1&proto=json` is the handshake below. `offline=1`, `stealth=1` and
 * `lockdown=1` are the belt to the bundle's braces: even on a draw.io release
 * that grew a new outbound call, these are the flags its own code checks
 * before reaching the network. `libraries=1` keeps the shape libraries, which
 * now come from the bundle.
 */
export const DRAWIO_EMBED_PARAMS = Object.freeze([
  "embed=1",
  "proto=json",
  "ui=min",
  "spin=1",
  "libraries=1",
  "noExitBtn=1",
  "offline=1",
  "stealth=1",
  "lockdown=1",
]);

/**
 * The bundle's entry document, named explicitly rather than relying on a
 * directory index. Next.js serves `public/` by exact path and does not
 * resolve `/drawio/` to `/drawio/index.html`, so the directory form would be
 * a 404 in the image while working behind any ordinary static server — the
 * worst kind of difference between development and the appliance.
 */
const DRAWIO_ENTRY = "index.html";

/** Relative URL of the embedded editor. Relative, so it is same-origin by construction. */
export function drawioEditorUrl(basePath: string = DRAWIO_BASE_PATH): string {
  return `${basePath}/${DRAWIO_ENTRY}?${DRAWIO_EMBED_PARAMS.join("&")}`;
}

/** Relative URL of the editor opened as a full page in a new tab. */
export function drawioStandaloneUrl(basePath: string = DRAWIO_BASE_PATH): string {
  return `${basePath}/${DRAWIO_ENTRY}`;
}

/** What the host should do with one message from the editor frame. */
export type DrawioHostAction =
  | { kind: "ignore"; reason: "foreign-origin" | "foreign-frame" | "unparsable" | "unhandled" }
  | { kind: "load"; reply: string }
  | { kind: "saved"; xml: string; reply: string };

/**
 * The host half of the `proto=json` handshake, as a pure function so it can be
 * tested without a browser and without the bundle.
 *
 * Both guards are load-bearing and neither may be dropped: `origin` alone is
 * not enough once the editor is same-origin, because every other same-origin
 * frame and every `window.opener` then passes it, and `source` alone is not
 * enough because a frame can navigate.
 */
export function receiveDrawioMessage(message: {
  origin: string;
  expectedOrigin: string;
  fromEditorFrame: boolean;
  data: unknown;
  initialXml: string;
}): DrawioHostAction {
  if (message.origin !== message.expectedOrigin) return { kind: "ignore", reason: "foreign-origin" };
  if (!message.fromEditorFrame) return { kind: "ignore", reason: "foreign-frame" };
  if (typeof message.data !== "string") return { kind: "ignore", reason: "unparsable" };

  let parsed: { event?: unknown; xml?: unknown };
  try {
    parsed = JSON.parse(message.data) as { event?: unknown; xml?: unknown };
  } catch {
    return { kind: "ignore", reason: "unparsable" };
  }
  if (parsed === null || typeof parsed !== "object") return { kind: "ignore", reason: "unparsable" };

  if (parsed.event === "init") {
    return {
      kind: "load",
      reply: JSON.stringify({ action: "load", xml: message.initialXml, autosave: 0 }),
    };
  }
  if (parsed.event === "save" && typeof parsed.xml === "string") {
    return {
      kind: "saved",
      xml: parsed.xml,
      reply: JSON.stringify({
        action: "status",
        message: "Saved to engagement",
        modified: false,
      }),
    };
  }
  return { kind: "ignore", reason: "unhandled" };
}
