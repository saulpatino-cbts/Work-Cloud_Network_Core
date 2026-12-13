/**
 * Pin for the self-hosted draw.io editor the web tier serves at /drawio
 * (CORE #183).
 *
 * The appliance must never send customer topology XML to a draw.io-operated
 * host, so the editor is a static asset bundle of this image rather than an
 * iframe of a public service. Vendoring a third-party bundle is a
 * supply-chain act, so nothing here floats: both artifacts are pinned by
 * exact release tag AND sha256, and `fetch-drawio-webapp.mjs` refuses to
 * unpack anything whose digest does not match.
 *
 * Bumping it is a deliberate act: read the release notes, re-run the offline
 * verification `lib/drawio-embed.ts` describes (the editor must still boot,
 * load and export with external DNS blocked and with the `/drawio` CSP
 * applied), then move version and digests together.
 *
 * WHY THIS FILE IS NAMED IN THE detect-secrets EXCLUSION. The two digests
 * below are published SHA-256 hashes of a public GitHub release artifact and
 * of the Apache-2.0 licence text. Being published is the entire purpose of a
 * digest; it is the opposite of a credential. Both trip the hex-entropy
 * detector all the same, exactly as `uv.lock`'s wheel hashes and the build
 * manifests' image digests do, and `.pre-commit-config.yaml` excludes this
 * one exact path on the same stated grounds — not a directory, and not a row
 * in `.secrets.baseline`. An inline `pragma: allowlist secret` was tried
 * first and does nothing: this repository's baseline does not enable
 * detect-secrets' line-allowlist filter, so the pragma is inert tree-wide.
 * The reasoning is written out in full beside the exclusion.
 *
 * The consequence to keep in mind when editing: this file is not secret
 * scanned. Keep it to version strings, URLs, digests and prune lists.
 */
export const DRAWIO_WEBAPP_PIN = Object.freeze({
  version: "32.8.3",
  releaseTag: "v32.8.3",
  archiveUrl: "https://github.com/jgraph/drawio/releases/download/v32.8.3/draw.war",
  archiveSha256: "2aaaa5f736f2db4ab25c24ded49869d00a631856bc7f54bb23a22478fbf65470",
  licenseUrl: "https://raw.githubusercontent.com/jgraph/drawio/v32.8.3/LICENSE",
  licenseSha256: "43070e2d4e532684de521b885f385d0841030efa2b1a20bafb76133a5e1379c1",
  licenseSpdx: "Apache-2.0",
  licenseFile: "LICENSE-drawio-Apache-2.0.txt",

  /**
   * What is dropped, and why it is safe to drop. Every path below was absent
   * from the request log of a headless browser that booted the editor with
   * external DNS blocked, loaded a topology and exported SVG. Anything that
   * run DID request is kept — including `mxgraph/css` and `mxgraph/images`,
   * which a first prune attempt wrongly removed and the request log caught.
   *
   * `WEB-INF` is draw.io's Java servlet layer (its proxy, export and embed
   * servlets). Dropping it is the point rather than an optimisation: a static
   * bundle has no backend, which is the condition this design had to meet.
   */
  dropDirectories: Object.freeze([
    "WEB-INF",
    "META-INF",
    "connect",
    "templates",
    "js/diagramly",
    "js/grapheditor",
    "mxgraph/src",
  ]),
  dropFiles: Object.freeze([
    "js/viewer.min.js",
    "js/viewer-static.min.js",
    "js/integrate.min.js",
    "js/embed.dev.js",
    "mxgraph/mxClient.js",
    "service-worker.js",
    "workbox-05b6c01b.js",
    "monday-app-association.json",
    "teams.html",
    "onedrive3.html",
    "vsdxImporter.html",
    "open.html",
    "clear.html",
  ]),
  /** English only: `resources/` carries ~60 localisations at ~14 MiB. */
  keepResources: Object.freeze([
    "dia.txt",
    "dia_en.txt",
    "atlas.txt",
    "atlas_en.txt",
    "grapheditor.txt",
    "grapheditor_en.txt",
  ]),
});
