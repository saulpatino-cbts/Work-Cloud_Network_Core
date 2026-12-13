// Fetch, verify and prune the self-hosted draw.io editor bundle (CORE #183).
//
//   node scripts/fetch-drawio-webapp.mjs <destination-dir>
//
// Used by the `drawio-webapp` stage of apps/cna-web/Dockerfile, and by
// developers who want the editor to work under `npm run dev` (destination
// apps/cna-web/public/drawio, which .gitignore and .dockerignore both exclude —
// the bundle is ~46 MiB of third-party assets and is never committed).
//
// Vendoring a third-party bundle is a supply-chain act, so nothing here floats:
// the archive and the licence text are pinned by exact release tag in
// scripts/drawio-webapp.pin.mjs and by sha256, and a digest mismatch aborts before
// anything is unpacked.
//
// Node only — no curl, unzip or sha256sum. The Alpine build stage has node by
// definition (it is a node image) and so does a developer's checkout, so the
// one script is the one code path, verified in both places.
//
// The version and the digests live in drawio-webapp.pin.mjs; read that file
// before changing anything here.

import { createHash } from "node:crypto";
import { inflateRawSync } from "node:zlib";
import { mkdirSync, rmSync, writeFileSync, readdirSync, statSync } from "node:fs";
import { dirname, join, posix } from "node:path";

import { DRAWIO_WEBAPP_PIN as pin } from "./drawio-webapp.pin.mjs";

const dest = process.argv[2];
if (!dest) {
  console.error("usage: node scripts/fetch-drawio-webapp.mjs <destination-dir>");
  process.exit(2);
}

async function download(url, expectedSha256) {
  const response = await fetch(url, { redirect: "follow" });
  if (!response.ok) throw new Error(`${url} returned HTTP ${response.status}`);
  const bytes = Buffer.from(await response.arrayBuffer());
  const actual = createHash("sha256").update(bytes).digest("hex");
  if (actual !== expectedSha256) {
    throw new Error(`sha256 mismatch for ${url}\n  expected ${expectedSha256}\n  actual   ${actual}`);
  }
  return bytes;
}

/**
 * Minimal ZIP reader: central directory walk, then stored (0) or deflated (8)
 * entries. Enough for a .war, and it keeps the script dependency-free.
 *
 * Entry names are rejected rather than sanitised if they escape the
 * destination — a path-traversal entry in an archive is a reason to stop, not
 * a reason to guess what was meant.
 */
export function unzip(buf) {
  let eocd = -1;
  for (let i = buf.length - 22; i >= 0 && i >= buf.length - 22 - 65535; i--) {
    if (buf.readUInt32LE(i) === 0x06054b50) { eocd = i; break; }
  }
  if (eocd < 0) throw new Error("not a zip archive: no end-of-central-directory record");
  const count = buf.readUInt16LE(eocd + 10);
  let p = buf.readUInt32LE(eocd + 16);
  const out = [];
  for (let n = 0; n < count; n++) {
    if (buf.readUInt32LE(p) !== 0x02014b50) throw new Error("corrupt central directory");
    const method = buf.readUInt16LE(p + 10);
    const compressedSize = buf.readUInt32LE(p + 20);
    const nameLen = buf.readUInt16LE(p + 28);
    const extraLen = buf.readUInt16LE(p + 30);
    const commentLen = buf.readUInt16LE(p + 32);
    const localOffset = buf.readUInt32LE(p + 42);
    const name = buf.toString("utf8", p + 46, p + 46 + nameLen);
    p += 46 + nameLen + extraLen + commentLen;
    if (name.endsWith("/")) continue;
    if (name.startsWith("/") || name.split("/").includes("..")) {
      throw new Error(`refusing archive entry that escapes the destination: ${name}`);
    }
    const lhNameLen = buf.readUInt16LE(localOffset + 26);
    const lhExtraLen = buf.readUInt16LE(localOffset + 28);
    const start = localOffset + 30 + lhNameLen + lhExtraLen;
    const raw = buf.subarray(start, start + compressedSize);
    if (method === 0) out.push([name, Buffer.from(raw)]);
    else if (method === 8) out.push([name, inflateRawSync(raw)]);
    else throw new Error(`unsupported compression method ${method} for ${name}`);
  }
  return out;
}

/** True when `name` survives the prune described in drawio-webapp.pin.mjs. */
export function isKept(name, { dropDirectories, dropFiles, keepResources }) {
  if (name.endsWith(".map")) return false;
  if (dropFiles.includes(name)) return false;
  for (const dir of dropDirectories) {
    if (name === dir || name.startsWith(`${dir}/`)) return false;
  }
  if (name.startsWith("resources/")) {
    return keepResources.includes(name.slice("resources/".length));
  }
  return true;
}

function directorySizeMiB(dir) {
  let total = 0;
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry);
    const info = statSync(full);
    total += info.isDirectory() ? directorySizeMiB(full) * 1048576 : info.size;
  }
  return total / 1048576;
}

async function main() {
  console.log(`draw.io webapp ${pin.version}: downloading ${pin.archiveUrl}`);
  const [archive, license] = await Promise.all([
    download(pin.archiveUrl, pin.archiveSha256),
    download(pin.licenseUrl, pin.licenseSha256),
  ]);

  rmSync(dest, { recursive: true, force: true });
  mkdirSync(dest, { recursive: true });

  let written = 0;
  for (const [name, bytes] of unzip(archive)) {
    if (!isKept(name, pin)) continue;
    const target = join(dest, ...name.split("/"));
    mkdirSync(dirname(target), { recursive: true });
    writeFileSync(target, bytes);
    written += 1;
  }

  writeFileSync(join(dest, pin.licenseFile), license);
  writeFileSync(
    join(dest, "VERSION.txt"),
    `draw.io ${pin.version} (${pin.releaseTag}), https://github.com/jgraph/drawio, ${pin.licenseSpdx}.\n` +
      `Unmodified except for the files removed by apps/cna-web/scripts/fetch-drawio-webapp.mjs.\n`,
  );

  // A bundle missing its entry point or its minified application fails at
  // runtime as a spinner that never resolves — the exact symptom this change
  // exists to remove. Fail the build instead.
  const required = [
    "index.html", "js/bootstrap.js", "js/main.js", "js/PreConfig.js", "js/PostConfig.js",
    "js/app.min.js", "js/stencils.min.js", "js/shapes-14-6-5.min.js", "js/extensions.min.js",
    "styles/grapheditor.css", "mxgraph/css/common.css", "mxgraph/images/maximize.gif",
    "resources/dia.txt", "img/lib/azure2/networking/Firewalls.svg",
  ];
  for (const rel of required) {
    try {
      statSync(join(dest, ...rel.split(posix.sep)));
    } catch {
      throw new Error(`draw.io bundle is missing ${rel}`);
    }
  }

  console.log(
    `draw.io webapp ${pin.version} ready in ${dest} — ${written} files, ` +
      `${directorySizeMiB(dest).toFixed(1)} MiB`,
  );
}

main().catch((error) => {
  console.error(String(error && error.message ? error.message : error));
  process.exit(1);
});
